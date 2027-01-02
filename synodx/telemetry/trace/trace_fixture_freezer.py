"""Layer 5 read-only fault-to-fixture freezer (``trace-dry-run-fixture/1``).

Extracts task telemetry from ``.git/synodx/`` without mutating runtime ledgers,
classifies ``human_post_fix_candidate`` vs ``human_post_fix_confirmed``, applies
viewer-grade path/secret/chain-of-thought scrubbing, refuses output inside
``.git/`` or symlink/reparse chains, and publishes atomically.
"""

from __future__ import annotations

import re
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path

from synodx.policy.trace.trace_dry_run_fixture_contract import (
    TRACE_DRY_RUN_FIXTURE_SCHEMA,
    validate_safe_fixture_rel_path,
    validate_trace_dry_run_fixture,
)
from synodx.runtime.io_primitives import atomic_write_json
from synodx.runtime.paths import (
    is_reparse_point,
    reject_reparse_chain,
    resolve_project_runtime_dir,
)
from synodx.storage.analytics.dispatch_analytics import load_dispatch_telemetry
from synodx.storage.ledgers.store_replay_bundles import (
    ReplayBundleStoreError,
    load_replay_bundle,
    sanitize_bundle_to_public_fixture,
)

_THINK_SPAN_RE = re.compile(r"<\s*think\s*>.*?<\s*/\s*think\s*>", re.IGNORECASE | re.DOTALL)
_STRAY_THINK_TAG_RE = re.compile(r"<\s*/?\s*think\s*>", re.IGNORECASE)
_WIN_PATH_SCRUB_RE = re.compile(r"\b[A-Za-z]:[\\/][^\s\"'`]{2,}")
_POSIX_HOME_SCRUB_RE = re.compile(r"(?<![A-Za-z0-9])/(?:Users|home|private/var)/[^\s\"'`]+")
_SECRET_SCRUB_RE = re.compile(
    r"(?:\bsk-[A-Za-z0-9_-]{12,}|\bghp_[A-Za-z0-9]{16,}|\bAKIA[0-9A-Z]{12,}"
    r"|\bBearer\s+[A-Za-z0-9._-]{12,}|(?:api[_-]?key|secret|password)\s*[:=]\s*['\"]?[A-Za-z0-9._-]{8,})",
    re.IGNORECASE,
)


class TraceFixtureFreezeError(ValueError):
    """Fail-closed error during read-only trace fixture extraction or export."""

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code


def scrub_trace_text(value: object) -> str:
    """Strip ``<think>`` blocks, host paths, and credentials from trace strings."""
    text = str(value or "")
    text = _THINK_SPAN_RE.sub("[REDACTED_THINK]", text)
    text = _STRAY_THINK_TAG_RE.sub("", text)
    text = _WIN_PATH_SCRUB_RE.sub("[REDACTED_PATH]", text)
    text = _POSIX_HOME_SCRUB_RE.sub("[REDACTED_PATH]", text)
    text = _SECRET_SCRUB_RE.sub("[REDACTED_SECRET]", text)
    return text


def _validate_freeze_output_target(project_root: Path, fixture_out: Path) -> Path:
    root = project_root.resolve()
    rt_dir = resolve_project_runtime_dir(root).resolve()
    git_dir = (root / ".git").resolve()
    raw_target = fixture_out if fixture_out.is_absolute() else (root / fixture_out)
    for part in raw_target.parts:
        if part.lower() == ".git":
            raise TraceFixtureFreezeError("freeze_output_inside_git_forbidden", str(fixture_out))
    reject_reparse_chain(raw_target)
    if is_reparse_point(raw_target):
        raise TraceFixtureFreezeError("freeze_output_reparse_forbidden", str(fixture_out))
    resolved = raw_target.resolve(strict=False)
    if resolved == git_dir or resolved.is_relative_to(git_dir) or resolved == rt_dir or resolved.is_relative_to(rt_dir):
        raise TraceFixtureFreezeError("freeze_output_inside_git_forbidden", str(fixture_out))
    return raw_target


def classify_human_post_fix_from_commits(
    commits: Sequence[Mapping],
    *,
    task_id: str,
    declared_write_set: Sequence[str],
    last_agent_ts: int,
    max_commits: int = 3,
    window_sec: int = 86400,
) -> str:
    """Classify post-dispatch human edits into ``none`` / ``candidate`` / ``confirmed``."""
    ws_set = {validate_safe_fixture_rel_path(p) for p in declared_write_set if isinstance(p, str) and p.strip()}
    if not ws_set or not commits:
        return "none"
    matched_candidate = False
    task_lower = task_id.strip().lower()
    for commit in list(commits)[:max_commits]:
        c_ts = commit.get("timestamp")
        if type(c_ts) is int and last_agent_ts > 0 and (c_ts < last_agent_ts or c_ts - last_agent_ts > window_sec):
            continue
        files = {str(f).strip().replace("\\", "/") for f in (commit.get("files") or ())}
        if not (files & ws_set):
            continue
        msg = str(commit.get("message") or "").lower()
        if ("human-post-fix" in msg or "human_post_fix" in msg
                or (task_lower and task_lower in msg) or "finding-" in msg):
            return "human_post_fix_confirmed"
        matched_candidate = True
    return "human_post_fix_candidate" if matched_candidate else "none"


def _inspect_recent_git_commits(root: Path, max_commits: int = 3) -> list[dict]:
    if not (root / ".git").exists():
        return []
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "--no-optional-locks", "log", f"-n{max_commits}",
             "--format=%x1e%ct%x1f%s", "--name-only"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0 or not proc.stdout.strip():
        return []
    commits: list[dict] = []
    for raw_block in proc.stdout.split("\x1e"):
        block = raw_block.strip()
        if not block:
            continue
        lines = block.splitlines()
        head = lines[0]
        ts_part, _, subject = head.partition("\x1f")
        try:
            ts_val = int(ts_part.strip())
        except ValueError:
            ts_val = 0
        files = [ln.strip() for ln in lines[1:] if ln.strip()]
        commits.append({"timestamp": ts_val, "message": subject.strip(), "files": files})
    return commits


def _infer_category(rows: Sequence[Mapping], hpf_status: str) -> str:
    if hpf_status != "none":
        return "human_post_fix_and_exit"
    if any(bool(r.get("escalated")) for r in rows):
        return "cascade_escalation"
    verdicts = [str(r.get("audit_verdict") or "") for r in rows if r.get("audit_verdict")]
    if "CHANGES_REQUESTED" in verdicts:
        return "audit_self_correction"
    return "pool_stability_and_cost"


def _build_frozen_steps(
    rows: Sequence[Mapping],
    safe_ws: Sequence[str],
) -> tuple[list[dict], list[list[str]], list[str], list[str]]:
    steps: list[dict] = []
    expected_seats: list[list[str]] = []
    expected_verdicts: list[str] = []
    escalated_roles: list[str] = []
    prev_exec_role: str | None = None
    for idx, row in enumerate(rows, start=1):
        role = scrub_trace_text(row.get("role") or "EXEC-E2").strip() or "EXEC-E2"
        pool = scrub_trace_text(row.get("pool") or "frozen-pool").strip() or "frozen-pool"
        model = scrub_trace_text(row.get("model") or "frozen-model").strip() or "frozen-model"
        is_audit = role.startswith(("REVIEW", "SUP", "ADVISORY"))
        verdict = str(row.get("audit_verdict") or ("PASS" if is_audit and row.get("ok") else "")).strip() or None
        if verdict:
            expected_verdicts.append(verdict)
        step: dict = {
            "step_id": f"frozen-s{idx}",
            "action": "audit_attempt" if is_audit else "exec_attempt",
            "role_slot": role,
            "pool": pool,
            "model": model,
            "origin_family": scrub_trace_text(row.get("origin_family") or "deepseek").strip() or "deepseek",
            "credit_multiplier": float(row.get("credit_multiplier") or 0.0),
            "attempt_epoch": max(1, int(row.get("attempt_index") or 1)),
            "expected_input_sha256": "*",
            "outcome": {
                "ok": bool(row.get("ok", True)),
                "exit_code": 0 if row.get("ok", True) else 1,
                "reply_text": scrub_trace_text(row.get("error_code") or verdict or "frozen_ok"),
                "token_usage": {
                    k: int((row.get("token_usage") or {}).get(k) or 0)
                    for k in ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_tokens", "total_tokens")
                },
            },
        }
        if not is_audit:
            step["declared_write_set"] = list(safe_ws)
            if row.get("escalated") and prev_exec_role and prev_exec_role != role:
                step["escalated_from"] = prev_exec_role
                escalated_roles.append(f"{prev_exec_role}->{role}")
            prev_exec_role = role
        elif verdict:
            step["verdict"] = verdict
        steps.append(step)
        expected_seats.append([role, pool, model])
    return steps, expected_seats, expected_verdicts, escalated_roles


def freeze_task_trace_to_fixture(
    project_root: Path | str,
    *,
    task_id: str,
    fixture_out: Path | str,
    declared_write_set: Sequence[str] = ("src/frozen_target.py",),
    recent_commits: Sequence[Mapping] | None = None,
) -> dict:
    """Read task telemetry from ``.git/synodx/`` and export a sanitized fixture JSON."""
    root = Path(project_root).resolve()
    clean_task = str(task_id or "").strip()
    if not clean_task:
        raise TraceFixtureFreezeError("freeze_task_id_required")
    out_path = _validate_freeze_output_target(root, Path(fixture_out))
    rows, _corrupt = load_dispatch_telemetry(root, task_id=clean_task)
    if not rows:
        raise TraceFixtureFreezeError("freeze_task_telemetry_not_found", clean_task)
    safe_ws = [validate_safe_fixture_rel_path(p) for p in declared_write_set] or ["src/frozen_target.py"]
    last_ts = max(
        (int(r.get("ts") or r.get("recorded_at") or 0) for r in rows if isinstance(r, Mapping)),
        default=0,
    )
    commits = list(recent_commits) if recent_commits is not None else _inspect_recent_git_commits(root)
    hpf_status = classify_human_post_fix_from_commits(
        commits, task_id=clean_task, declared_write_set=safe_ws, last_agent_ts=last_ts,
    )
    steps, expected_seats, expected_verdicts, escalated_roles = _build_frozen_steps(rows, safe_ws)
    safe_fid = re.sub(r"[^A-Za-z0-9._-]+", "-", f"frozen-{clean_task}").strip("-")[:78] or "frozen-trace"
    init_files = {p: "# frozen baseline\n" for p in safe_ws}
    fixture_doc = {
        "schema": TRACE_DRY_RUN_FIXTURE_SCHEMA,
        "fixture_id": safe_fid,
        "category": _infer_category(rows, hpf_status),
        "task_id": scrub_trace_text(clean_task).strip(),
        "human_post_fix_status": hpf_status,
        "initial_files": init_files,
        "steps": steps,
        "expected_trajectory": {
            "selected_seats": expected_seats,
            **({"escalated_roles": escalated_roles} if escalated_roles else {}),
            "stub_complete": True,
        },
        "expected_outcome": {
            "final_files": init_files,
            "telemetry_call_count": len(steps),
            "telemetry_verdicts": expected_verdicts,
            "viewer_redaction_clean": True,
            "human_post_fix_status": hpf_status,
        },
    }
    validated = validate_trace_dry_run_fixture(fixture_doc)
    atomic_write_json(out_path, validated, prefix=".trace-fixture-", indent=2, sort_keys=True)
    return {
        "ok": True,
        "fixture_id": validated["fixture_id"],
        "category": validated["category"],
        "human_post_fix_status": validated["human_post_fix_status"],
        "steps_frozen": len(steps),
        "fixture_path": str(out_path),
    }


def freeze_replay_bundle_to_public_fixture(
    project_root: Path | str,
    *,
    bundle_path: Path | str,
    fixture_out: Path | str,
    extra_redaction_tokens: Sequence[str] = (),
) -> dict:
    """Sanitize a sealed `replay-bundle/1` into a `public_sanitized_fixture` with dual digests."""
    root = Path(project_root).resolve()
    out_path = _validate_freeze_output_target(root, Path(fixture_out))
    try:
        loaded = load_replay_bundle(Path(bundle_path))
        result = sanitize_bundle_to_public_fixture(
            loaded, out_path, extra_redaction_tokens=extra_redaction_tokens,
        )
    except ReplayBundleStoreError as exc:
        raise TraceFixtureFreezeError(exc.code, str(exc)) from exc
    return {
        "ok": True,
        "run_id": result["bundle"]["run_id"],
        "replay_fidelity": result["replay_fidelity"],
        "raw_input_sha256": result["bundle"]["raw_input_sha256"],
        "sanitized_input_sha256": result["bundle"]["sanitized_input_sha256"],
        "bundle_sha256": result["bundle"]["bundle_sha256"],
        "fixture_path": result["path"],
    }
