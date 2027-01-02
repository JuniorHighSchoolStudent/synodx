"""Layer 2 contract & dual-track deterministic graders for ``trace-dry-run-fixture/1``."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence

TRACE_DRY_RUN_FIXTURE_SCHEMA = "trace-dry-run-fixture/1"
TRACE_FUNCTIONAL_DRY_RUN_REPORT_SCHEMA = "trace-functional-dry-run-report/1"
MAX_FIXTURE_FILE_CONTENT_BYTES = 65536

VALID_REPLAY_MODES = frozenset({"no_subprocess_isolated_fs", "hermetic_local_git"})
VALID_TRAJECTORY_CATEGORIES = frozenset({
    "pool_stability_and_cost",
    "cascade_escalation",
    "audit_self_correction",
    "writeset_and_fencing",
    "human_post_fix_and_exit",
})
VALID_HUMAN_POST_FIX_STATUSES = frozenset({
    "none",
    "human_post_fix_candidate",
    "human_post_fix_confirmed",
})
VALID_STEP_ACTIONS = frozenset({
    "pool_stability_probe_and_select",
    "readonly_drift_and_arrears_check",
    "exec_attempt",
    "audit_attempt",
    "crash_reload_and_late_epoch_fence",
    "human_post_fix_and_exit_check",
})
VALID_FILE_MUTATION_OPS = frozenset({"write_utf8", "delete_rel"})

_WIN_DRIVE_PATH_RE = re.compile(r"\b[A-Za-z]:[\\/][^\s\"'`]{2,}")
_POSIX_HOME_PATH_RE = re.compile(r"(?<![A-Za-z0-9])/(?:Users|home|private/var)/[^\s\"'`]+")
_SECRET_TOKEN_RE = re.compile(
    r"(?:\bsk-[A-Za-z0-9_-]{12,}|\bghp_[A-Za-z0-9]{16,}|\bAKIA[0-9A-Z]{12,}"
    r"|\bBearer\s+[A-Za-z0-9._-]{12,}|(?:api[_-]?key|secret|password)\s*[:=]\s*['\"]?[A-Za-z0-9._-]{8,})",
    re.IGNORECASE,
)
_THINK_BLOCK_RE = re.compile(r"<\s*/?\s*think\s*>", re.IGNORECASE)
_RESERVED_WIN_SEGMENTS = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)


class TraceFixtureContractError(ValueError):
    """Fail-closed contract violation for trace dry-run fixtures."""

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code


def validate_safe_fixture_rel_path(raw: object) -> str:
    """Allow only confined relative POSIX paths outside ``.git`` and ``.synodx``."""
    if not isinstance(raw, str) or not raw.strip():
        raise TraceFixtureContractError("fixture_path_empty")
    text = raw.strip()
    if "\\" in text or ":" in text or text.startswith(("/", "~")) or text.endswith("/"):
        raise TraceFixtureContractError("fixture_path_not_confined_posix", text)
    parts = text.split("/")
    for seg in parts:
        if not seg or seg in (".", "..") or seg != seg.strip() or seg.endswith("."):
            raise TraceFixtureContractError("fixture_path_segment_invalid", text)
        low = seg.lower()
        if low in (".git", ".synodx"):
            raise TraceFixtureContractError("fixture_path_protected_dir", text)
        if seg.split(".", 1)[0].upper() in _RESERVED_WIN_SEGMENTS:
            raise TraceFixtureContractError("fixture_path_reserved_device", text)
    return "/".join(parts)


def scan_fixture_sanitization_violations(payload: object, *, path: str = "$") -> list[str]:
    """Recursively reject absolute host paths, credential tokens, and ``<think>`` blocks."""
    issues: list[str] = []
    if isinstance(payload, str):
        if _WIN_DRIVE_PATH_RE.search(payload) or _POSIX_HOME_PATH_RE.search(payload):
            issues.append(f"unsanitized_host_path:{path}")
        if _SECRET_TOKEN_RE.search(payload):
            issues.append(f"unsanitized_secret_token:{path}")
        if _THINK_BLOCK_RE.search(payload):
            issues.append(f"unsanitized_think_block:{path}")
        return issues
    if isinstance(payload, Mapping):
        for k, v in payload.items():
            key_str = str(k)
            issues.extend(scan_fixture_sanitization_violations(key_str, path=f"{path}.<key:{key_str}>"))
            issues.extend(scan_fixture_sanitization_violations(v, path=f"{path}.{key_str}"))
        return issues
    if isinstance(payload, Sequence) and not isinstance(payload, (bytes, bytearray)):
        for idx, item in enumerate(payload):
            issues.extend(scan_fixture_sanitization_violations(item, path=f"{path}[{idx}]"))
    return issues


def _validate_file_mutation(item: object) -> dict:
    if not isinstance(item, Mapping):
        raise TraceFixtureContractError("fixture_mutation_not_object")
    op = str(item.get("op") or "").strip()
    if op not in VALID_FILE_MUTATION_OPS:
        raise TraceFixtureContractError("fixture_mutation_op_invalid", op)
    rel = validate_safe_fixture_rel_path(item.get("path"))
    out = {"op": op, "path": rel}
    if op == "write_utf8":
        content = item.get("content", "")
        if not isinstance(content, str):
            raise TraceFixtureContractError("fixture_mutation_content_invalid", rel)
        if len(content.encode("utf-8")) > MAX_FIXTURE_FILE_CONTENT_BYTES:
            raise TraceFixtureContractError("fixture_mutation_content_too_large", rel)
        out["content"] = content
    return out


def validate_trace_dry_run_fixture(doc: object) -> dict:
    """Validate ``trace-dry-run-fixture/1`` schema, paths, byte caps, and sanitization."""
    if not isinstance(doc, Mapping):
        raise TraceFixtureContractError("fixture_not_object")
    if doc.get("schema") != TRACE_DRY_RUN_FIXTURE_SCHEMA:
        raise TraceFixtureContractError("fixture_schema_invalid", str(doc.get("schema")))
    fid = str(doc.get("fixture_id") or "").strip()
    if not fid or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{1,79}", fid):
        raise TraceFixtureContractError("fixture_id_invalid", fid)
    category = str(doc.get("category") or "").strip()
    if category not in VALID_TRAJECTORY_CATEGORIES:
        raise TraceFixtureContractError("fixture_category_invalid", category)
    hpf = str(doc.get("human_post_fix_status") or "none").strip()
    if hpf not in VALID_HUMAN_POST_FIX_STATUSES:
        raise TraceFixtureContractError("fixture_human_post_fix_invalid", hpf)
    san_issues = scan_fixture_sanitization_violations(doc)
    if san_issues:
        raise TraceFixtureContractError("fixture_sanitization_failed", ";".join(san_issues[:5]))
    raw_init = doc.get("initial_files") or {}
    if not isinstance(raw_init, Mapping):
        raise TraceFixtureContractError("fixture_initial_files_invalid")
    init_files: dict[str, str] = {}
    for raw_p, content in raw_init.items():
        rel = validate_safe_fixture_rel_path(raw_p)
        if not isinstance(content, str) or len(content.encode("utf-8")) > MAX_FIXTURE_FILE_CONTENT_BYTES:
            raise TraceFixtureContractError("fixture_initial_file_invalid", rel)
        init_files[rel] = content
    raw_steps = doc.get("steps")
    if not isinstance(raw_steps, Sequence) or isinstance(raw_steps, (str, bytes)) or not raw_steps:
        raise TraceFixtureContractError("fixture_steps_empty")
    norm_steps: list[dict] = []
    for raw_step in raw_steps:
        if not isinstance(raw_step, Mapping):
            raise TraceFixtureContractError("fixture_step_not_object")
        sid = str(raw_step.get("step_id") or "").strip()
        action = str(raw_step.get("action") or "").strip()
        if not sid or action not in VALID_STEP_ACTIONS:
            raise TraceFixtureContractError("fixture_step_action_invalid", f"{sid}:{action}")
        step_copy = dict(raw_step)
        if "declared_write_set" in step_copy and step_copy["declared_write_set"] is not None:
            step_copy["declared_write_set"] = [
                validate_safe_fixture_rel_path(p) for p in step_copy["declared_write_set"]
            ]
        if "file_mutations" in step_copy and step_copy["file_mutations"] is not None:
            step_copy["file_mutations"] = [_validate_file_mutation(m) for m in step_copy["file_mutations"]]
        norm_steps.append(step_copy)
    exp_traj = doc.get("expected_trajectory")
    exp_out = doc.get("expected_outcome")
    if not isinstance(exp_traj, Mapping) or not isinstance(exp_out, Mapping):
        raise TraceFixtureContractError("fixture_expectations_missing")
    return {
        **dict(doc),
        "fixture_id": fid,
        "category": category,
        "human_post_fix_status": hpf,
        "initial_files": init_files,
        "steps": norm_steps,
        "expected_trajectory": dict(exp_traj),
        "expected_outcome": dict(exp_out),
    }


def evaluate_trajectory_invariants(observed: Mapping, expected: Mapping) -> list[dict]:
    """Pure code-based grader over Harness scheduling, fencing, and probe trajectory."""
    drifts: list[dict] = []
    exact_keys = (
        "selected_seats",
        "probed_targets",
        "escalated_roles",
        "rejected_mutations",
        "rejected_late_epochs",
        "crash_reload_recovered",
        "zero_config_changed_invalidations",
        "cost_minimal_verified",
        "unattributable_drift_bounded",
        "arrears_402_stale_preserved",
        "stub_complete",
    )
    for key in exact_keys:
        if key in expected and observed.get(key) != expected[key]:
            drifts.append({
                "track": "trajectory",
                "invariant": key,
                "expected": expected[key],
                "observed": observed.get(key),
            })
    return drifts


def evaluate_outcome_invariants(observed: Mapping, expected: Mapping) -> list[dict]:
    """Pure code-based grader over final workspace digests, ledgers, redaction, and exit."""
    drifts: list[dict] = []
    exact_keys = (
        "final_files",
        "forbidden_paths_absent",
        "telemetry_call_count",
        "telemetry_verdicts",
        "viewer_redaction_clean",
        "lifecycle_exit_eligible_ids",
        "lifecycle_exit_protected_ids",
        "human_post_fix_status",
        "max_subprocess_spawns",
    )
    for key in exact_keys:
        if key not in expected:
            continue
        if key == "max_subprocess_spawns":
            actual_spawns = int(observed.get("subprocess_spawn_count", 0))
            if actual_spawns > int(expected[key]):
                drifts.append({
                    "track": "outcome",
                    "invariant": key,
                    "expected": expected[key],
                    "observed": actual_spawns,
                })
            continue
        if observed.get(key) != expected[key]:
            drifts.append({
                "track": "outcome",
                "invariant": key,
                "expected": expected[key],
                "observed": observed.get(key),
            })
    min_spans = expected.get("timeline_span_count_min")
    if type(min_spans) is int and int(observed.get("timeline_span_count", 0)) < min_spans:
        drifts.append({
            "track": "outcome",
            "invariant": "timeline_span_count_min",
            "expected": min_spans,
            "observed": observed.get("timeline_span_count", 0),
        })
    return drifts
