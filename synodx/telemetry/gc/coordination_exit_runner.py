"""Layer 5: 规范双锁受控 ``coordination/`` 生命周期退出计划与执行。"""
from __future__ import annotations
import contextlib, datetime, hashlib, json, os, subprocess, time
from synodx.runtime.execution.context_propagation import ContextPropagatingPool
from collections.abc import Mapping, Sequence
from pathlib import Path
from synodx.runtime.execution.process_env_policy import runtime_timeout
from synodx.telemetry.gc import coordination_exit_orchestrator as exit_orch, request_archive_compressor as compressor
from synodx.runtime import paths
from synodx.policy.lifecycle import runtime_gc_policy
from synodx.storage.ledgers import store_locked_json

PLAN_SCHEMA = "coordination-exit-plan/1"
RECEIPT_SCHEMA = "coordination-exit-receipt/1"
_MIN_ACTIVE_HOURS = 24.0

class CoordinationExitError(RuntimeError):
    def __init__(self, code: str, message: str | None = None):
        self.code = code
        super().__init__(message if message is not None else code)

def _elapsed_ms(started: float) -> float:
    return round((time.perf_counter() - started) * 1000, 3)

def _utc_iso(now_ts: float) -> str:
    return datetime.datetime.fromtimestamp(now_ts, datetime.timezone.utc).isoformat()

def _resolve_now(now_ts) -> float:
    if now_ts is None:
        return time.time()
    if isinstance(now_ts, bool) or not isinstance(now_ts, (int, float)):
        raise CoordinationExitError("invalid_now_ts")
    return float(now_ts)

def _validate_hours(min_age_hours, allow_short_active_window: bool) -> None:
    if (isinstance(min_age_hours, bool) or not isinstance(min_age_hours, (int, float))
            or min_age_hours < 0):
        raise CoordinationExitError("invalid_min_age_hours")
    if min_age_hours < _MIN_ACTIVE_HOURS and not allow_short_active_window:
        raise CoordinationExitError("active_window_below_minimum")

def _non_lock_file_snapshot(req_dir: Path) -> dict[str, tuple[int, int]]:
    snapshot: dict[str, tuple[int, int]] = {}
    for dirpath, dirnames, filenames in os.walk(req_dir, topdown=True, followlinks=False):
        current = Path(dirpath)
        dirnames[:] = [name for name in dirnames
                       if not paths.is_reparse_point(current / name)]
        for name in filenames:
            if name.endswith(".lock"):
                continue
            child = current / name
            if paths.is_reparse_point(child) or not child.is_file():
                continue
            stat = child.stat()
            snapshot[child.relative_to(req_dir).as_posix()] = (stat.st_size, stat.st_mtime_ns)
    return snapshot

def _active_window_reasons(req_dir: Path, now_ts: float,
                           min_age_hours: float,
                           ignore_names=frozenset()) -> list[str]:
    """活跃窗口基于非锁文件最新 ``mtime``；未来时间或不足窗口保护。"""
    snap = _non_lock_file_snapshot(req_dir)
    if ignore_names:
        snap = {rel: meta for rel, meta in snap.items() if rel not in ignore_names}
    try:
        latest_ns = max(snap.values(), key=lambda item: item[1])[1]
    except (OSError, ValueError, IndexError):
        return ["recent_active_window"]
    now_ns = int(now_ts * 1_000_000_000)
    if latest_ns > now_ns or now_ns - latest_ns < int(min_age_hours * 3600 * 1_000_000_000):
        return ["recent_active_window"]
    return []

def _recheck_request(req_dir: Path, hold_set: set[str], root: Path,
                     now_ts: float, min_age_hours: float,
                     ignore_names=frozenset()) -> list[str]:
    try:
        reasons = exit_orch._request_exit_reasons(req_dir, hold_set, root)
    except (OSError, UnicodeError, ValueError, json.JSONDecodeError):
        return ["unverifiable_blocker_state"]
    return reasons + _active_window_reasons(
        req_dir, now_ts, min_age_hours, ignore_names=ignore_names)

def _git_stdout(cwd: Path, args: Sequence[str]) -> tuple[str | None, str | None]:
    try:
        proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True,
                              text=True, timeout=runtime_timeout("GIT_DIFF"), check=False,
                              encoding="utf-8", errors="replace")
    except (OSError, subprocess.SubprocessError) as error:
        return None, str(error)
    if proc.returncode != 0:
        return None, proc.stderr.strip() or f"git_exit_{proc.returncode}"
    return proc.stdout, None

def _git_exit_code(cwd: Path, args: Sequence[str]) -> int | None:
    try:
        proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True,
                              timeout=runtime_timeout("GIT_DIFF"), check=False)
        return proc.returncode
    except (OSError, subprocess.SubprocessError):
        return None

def _worktree_entry(location: str, branch: str, is_main: bool, root: Path) -> dict:
    """只读检查单个 worktree（主树跳过 status；目录缺失或状态不可判定一律保护）。"""
    path = Path(location)
    if is_main:
        dirty = False
    elif not path.is_dir():
        dirty = True
    else:
        status_out, _ = _git_stdout(
            path, ("status", "--porcelain", "--untracked-files=normal"))
        dirty = status_out is None or bool(status_out.strip())
    merged = (None if is_main or not branch else
              _git_exit_code(root, ("merge-base", "--is-ancestor", branch, "HEAD")) == 0)
    return {"path": location, "branch": branch, "is_main": is_main,
            "dirty": dirty, "merged_into_main": merged, "request_id": path.name}

def _collect_worktrees(root: Path) -> dict:
    """只读采集 worktree 与状态，绝不删除分支或 worktree。"""
    if not (root / ".git").exists():
        return {"ok": False, "error": "not_a_git_repo", "entries": []}
    out, error = _git_stdout(root, ("worktree", "list", "--porcelain"))
    if out is None:
        return {"ok": False, "error": error, "entries": []}
    specs = []
    for block in out.strip().split("\n\n"):
        fields = dict(line.split(" ", 1) for line in block.splitlines() if " " in line)
        if location := fields.get("worktree"):
            specs.append((location, fields.get("branch", "").removeprefix("refs/heads/"),
                          not specs))
    with ContextPropagatingPool(max_workers=4) as pool:
        entries = list(pool.map(lambda spec: _worktree_entry(*spec, root), specs))
    return {"ok": True, "error": None, "entries": entries}

def _filter_compression_plan(plan: Mapping, eligible_ids: Sequence[str]) -> dict:
    allowed = set(eligible_ids)
    entries = [entry for entry in plan.get("entries", [])
               if entry.get("request_id") in allowed]
    actionable = [entry for entry in entries
                  if entry.get("skipped_reason") is None
                  and entry.get("candidate_count", 0) > 0]
    body = {key: value for key, value in plan.items() if key != "plan_digest"}
    body["entries"] = entries
    body["summary"] = {
        "request_dirs": len(entries),
        "compressible_requests": len(actionable),
        "compressible_files": sum(entry.get("candidate_count", 0) for entry in actionable),
        "compressible_bytes": sum(entry.get("candidate_bytes", 0) for entry in actionable),
        "protected_files": sum(entry.get("protected_count", 0) for entry in entries),
        "protected_bytes": sum(entry.get("protected_bytes", 0) for entry in entries),
        "reparse_skipped": sum(entry.get("reparse_skipped", 0) for entry in entries),
    }
    body["plan_digest"] = store_locked_json.canonical_digest(body)
    return body

def run_coordination_exit_plan(
    root, *, keep_recent: int = 10, min_age_hours: float = 24.0,
    allow_short_active_window: bool = False, hold_ids: Sequence[str] = (),
    include_worktrees: bool = True, now_ts=None,
) -> dict:
    """生成规范退出计划；只做只读采集与纯规划，绝不写删原件或 worktree。"""
    _validate_hours(min_age_hours, allow_short_active_window)
    if isinstance(keep_recent, bool) or not isinstance(keep_recent, int) or keep_recent < 0:
        raise CoordinationExitError("invalid_keep_recent")
    root = Path(root).absolute()
    now = _resolve_now(now_ts)
    timings: dict[str, float] = {}
    worktree_report = None
    started = time.perf_counter()
    if include_worktrees:
        worktree_report = _collect_worktrees(root)
    timings["worktrees_ms"] = _elapsed_ms(started)
    started = time.perf_counter()
    base = exit_orch.plan_coordination_lifecycle_exit(
        root, keep_recent=keep_recent, hold_ids=hold_ids,
        worktree_entries=(worktree_report or {}).get("entries", []), timings=timings)
    total_ms = _elapsed_ms(started)
    timings["compression_plan_ms"] = max(
        0.0, round(total_ms - timings.get("terminal_checks_ms", 0.0), 3))
    active_started = time.perf_counter()
    requests_dir = root / "coordination" / "requests"
    eligible, extra = [], []
    for rid in base["eligible_request_ids"]:
        if _active_window_reasons(requests_dir / rid, now, min_age_hours):
            extra.append({"request_id": rid, "reasons": ["recent_active_window"]})
        else:
            eligible.append(rid)
    protected = base["protected_requests"] + extra
    timings["active_window_ms"] = _elapsed_ms(active_started)
    compression = _filter_compression_plan(base["compression_plan"], eligible)
    plan = {
        "schema": PLAN_SCHEMA, "root": str(root), "keep_recent": keep_recent,
        "min_age_hours": min_age_hours,
        "allow_short_active_window": allow_short_active_window,
        "hold_ids": list(hold_ids), "now_ts": now, "generated_at": _utc_iso(now),
        "eligible_request_ids": eligible, "protected_requests": protected,
        "compression_plan": compression,
        "reclaimable_bytes": compression["summary"]["compressible_bytes"],
        "stage_timings_ms": timings, "worktrees": worktree_report,
    }
    plan["plan_digest"] = store_locked_json.canonical_digest(plan)
    return plan

def _tx_output_reasons(req_dir: Path, current: dict,
                       expected_tx_outputs) -> tuple[list[str], set[str]]:
    """核验本次事务真实归档输出存在且 SHA-256 未漂移，返回已核验键集合。"""
    if not isinstance(expected_tx_outputs, Mapping) or not expected_tx_outputs:
        return ["archive_output_missing"], set()
    verified: set[str] = set()
    for rel, digest in expected_tx_outputs.items():
        if rel not in current:
            return [f"archive_output_missing:{rel}"], set()
        try:
            target = req_dir / rel
            paths.reject_reparse_chain(target)
            if hashlib.sha256(target.read_bytes()).hexdigest() == digest:
                verified.add(rel)
                continue
        except (OSError, ValueError):
            pass
        return [f"archive_output_drifted:{rel}"], set()
    return [], verified

def _make_pre_unlink_check(root: Path, snapshots: dict[str, dict],
                           hold_set: set[str], now_ts: float,
                           min_age_hours: float):
    def hook(req_dir: Path, expected_tx_outputs, unlinked_so_far) -> list[str]:
        rid = req_dir.name
        baseline = snapshots.get(rid)
        if baseline is None:
            return [f"unknown_transaction_request:{rid}"]
        current = _non_lock_file_snapshot(req_dir)
        tx_reasons, verified_outputs = _tx_output_reasons(req_dir, current, expected_tx_outputs)
        if tx_reasons:
            return tx_reasons
        reasons = _recheck_request(
            req_dir, hold_set, root, now_ts, min_age_hours,
            ignore_names=verified_outputs)
        if reasons:
            return reasons
        removed = set(unlinked_so_far)
        expected_present = set(baseline) - removed
        allowed = expected_present | verified_outputs
        reasons = [f"external_file_added:{rel}" for rel in sorted(set(current) - allowed)]
        reasons.extend(f"external_file_removed:{rel}"
                       for rel in sorted(expected_present - set(current)))
        changed = (set(current) & set(baseline)) - verified_outputs
        reasons.extend(f"external_file_modified:{rel}" for rel in sorted(changed)
                       if current[rel] != baseline[rel])
        return reasons
    return hook

def _apply_verified_locked(root: Path, verified_ids: Sequence[str],
                           snapshots: dict[str, dict], hold_set: set[str],
                           now_ts: float, min_age_hours: float) -> dict:
    if not verified_ids:
        return {"status": "no_verified_requests", "applied_request_ids": [],
                "skipped_toctou": []}
    skipped: list[dict] = []
    with contextlib.ExitStack() as stack:
        locked_ids: list[str] = []
        for rid in verified_ids:
            req_dir = root / "coordination" / "requests" / rid
            try:
                stack.enter_context(store_locked_json.locked_file(
                    req_dir / "plan-review-ledger.json",
                    lock_error_factory=lambda: CoordinationExitError("lock_failed")))
            except (CoordinationExitError, OSError, ValueError) as error:
                skipped.append({"request_id": rid, "reasons": [str(error)]})
            else:
                locked_ids.append(rid)
        result = {"applied_request_ids": [], "results": []}
        if locked_ids:
            compression = compressor.plan_request_archive_compression(
                root, keep_recent=0, request_ids=locked_ids)
            hook = _make_pre_unlink_check(root, snapshots, hold_set, now_ts, min_age_hours)
            result = compressor.apply_request_archive_compression_locked(
                root, compression, keep_recent=0, pre_unlink_check=hook)
    for item in skipped:
        result["results"].append({"request_id": item["request_id"],
                                  "status": "skipped_toctou", "reasons": item["reasons"]})
    return result

def _write_receipt(root: Path, plan: Mapping, digest: str,
                   verified_ids: Sequence[str], apply_result: Mapping,
                   skipped_toctou: Sequence[dict], now_ts: float) -> dict:
    receipts_dir = paths.resolve_project_runtime_dir(root) / "gc-receipts"
    receipts_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.datetime.fromtimestamp(now_ts, datetime.timezone.utc).strftime(
        "%Y%m%dT%H%M%S%fZ")
    receipt_path = receipts_dir / f"coordination-exit-{stamp}-{time.time_ns() % 1000000}.json"
    receipt = {
        "schema": RECEIPT_SCHEMA, "created_at": _utc_iso(now_ts),
        "plan_digest": digest, "verified_ids": list(verified_ids),
        "archived_request_ids": list(apply_result.get("applied_request_ids", [])),
        "skipped_toctou": list(skipped_toctou), "apply_result": dict(apply_result),
    }
    store_locked_json.atomic_write_json(receipt_path, receipt)
    receipt["receipt_path"] = str(receipt_path)
    return receipt

def apply_coordination_exit_plan(
    root, *, plan_path, expected_digest: str, confirm: bool = False,
    min_age_hours: float = 24.0, allow_short_active_window: bool = False,
    now_ts=None,
) -> dict:
    """双锁受控执行：锁 1 → 逐请求锁 2 → 五重/引用/活跃窗口复核 → 防 TOCTOU 归档。"""
    _validate_hours(min_age_hours, allow_short_active_window)
    if confirm is not True:
        raise CoordinationExitError("confirm_required")
    root = Path(root).absolute()
    now = _resolve_now(now_ts)
    try:
        plan = json.loads(Path(plan_path).read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise CoordinationExitError("invalid_plan", str(error)) from error
    if not isinstance(plan, Mapping) or plan.get("schema") != PLAN_SCHEMA:
        raise CoordinationExitError("invalid_plan_schema")
    digest = store_locked_json.canonical_digest(
        {key: value for key, value in plan.items() if key != "plan_digest"})
    if plan.get("plan_digest") != digest or expected_digest != digest:
        raise CoordinationExitError("plan_digest_mismatch")
    hold_set = set(runtime_gc_policy.normalize_runtime_gc_policy(
        {"hold_ids": list(plan.get("hold_ids") or ())})["hold_ids"])
    verified_ids: list[str] = []
    snapshots: dict[str, dict] = {}
    skipped: list[dict] = []
    with compressor.request_archive_compression_lock(root):
        for rid in plan.get("eligible_request_ids", []):
            req_dir = root / "coordination" / "requests" / rid
            if not isinstance(rid, str) or not req_dir.is_dir() or paths.is_reparse_point(req_dir):
                skipped.append({"request_id": rid, "reasons": ["request_dir_drifted"]})
                continue
            try:
                with store_locked_json.locked_file(
                        req_dir / "plan-review-ledger.json",
                        lock_error_factory=lambda: CoordinationExitError("lock_failed")):
                    reasons = _recheck_request(req_dir, hold_set, root, now, min_age_hours)
                    if reasons:
                        skipped.append({"request_id": rid, "reasons": reasons})
                    else:
                        snapshots[rid] = _non_lock_file_snapshot(req_dir)
                        verified_ids.append(rid)
            except (OSError, ValueError, CoordinationExitError) as error:
                skipped.append({"request_id": rid, "reasons": [str(error)]})
        apply_result = _apply_verified_locked(
            root, verified_ids, snapshots, hold_set, now, min_age_hours)
    results = apply_result.get("results", [])
    for item in results:
        if item.get("status") == "skipped_toctou":
            skipped.append({"request_id": item["request_id"],
                            "reasons": list(item.get("reasons") or ["toctou_aborted"])})
    if not any(item.get("status") == "skipped_toctou" for item in results):
        for entry in apply_result.get("skipped_toctou", []):
            rid, reasons = (entry[0], list(entry[1])) if isinstance(entry, (tuple, list)) \
                and len(entry) > 1 else (entry, ["toctou_aborted"])
            skipped.append({"request_id": rid, "reasons": reasons})
    return _write_receipt(root, plan, digest, verified_ids, apply_result, skipped, now)
