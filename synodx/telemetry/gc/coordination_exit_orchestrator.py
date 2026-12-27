"""Layer 5: 调度诊断分流与 ``coordination/`` 生命周期退出编排（纯规划）。"""

from __future__ import annotations

import json
import os
import re
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from synodx.runtime import paths
from synodx.telemetry.gc import request_archive_compressor
from synodx.policy.lifecycle import runtime_gc_policy
from synodx.storage.ledgers import store_plan_cross_review

from synodx.telemetry.gc.coordination_exit_helpers import (
    AUTHORITY_FILES,
    AUTHORITY_PATH_KEYS,
    BLOCK_VERDICTS,
    EFFECTIVE_PLAN_STATES,
    HOLD_FILES,
    KNOWN_NON_AUDIT_SCHEMAS,
    PASS_VERDICTS,
    SNIFF_EXCLUDED,
    _approved_plan_ids,
    _blocker_count,
    _identity_tokens,
    _ledger_reasons,
    _open_blocker_ids,
    _read_json_mapping,
    _record_tokens,
    _result_md_reasons,
    _valid_successor,
    DECISION_ID_RE,
    DIAGNOSTIC_KEYS,
    TERMINAL_PLAN_STATES,
    NON_EFFECTIVE_STATUSES,
    TERMINAL_RESULT_STATUSES,
    RESULT_STATUS_RE,
    TERMINAL_EXIT_RE,
    offload_scheduling_diagnostics,
)

from synodx.telemetry.gc import (
    coordination_exit_helpers as _coordination_exit_helpers,
)
from synodx.runtime.facade_bridge import install_facade_bridge


def _audit_superseded(receipt: Mapping, path: Path,
                      req_dir: Path, ledger: Mapping | None) -> bool:
    own, claimed = _record_tokens(receipt, path), _identity_tokens(receipt.get("superseded_by"))
    old_plans, approved = _identity_tokens(receipt.get("plan_id")), _approved_plan_ids(req_dir, ledger)
    ledger_path, approval_path = req_dir / "plan-review-ledger.json", req_dir / "plan-approval-receipt.json"
    candidates = [(rec, kind, ledger_path)
                  for key, kind in (("plans", "plan"), ("receipts", "receipt"))
                  for rec in ((ledger or {}).get(key) or {}).values() if isinstance(rec, Mapping)]
    files = ([(approval_path, "plan")] if approval_path.is_file() else []) + [
        (p, "receipt") for p in sorted(set(req_dir.glob("*-wp-audit.json"))
                                       | set((req_dir / "evidence").glob("*-wp-audit.json")))]
    candidates.extend((rec, kind, src) for src, kind in files
                      if (rec := _read_json_mapping(src)) is not None)
    for successor, kind, src in candidates:
        if (src == path or not _valid_successor(successor, kind, req_dir)
                or not (_identity_tokens(successor.get("supersedes")) & own)
                or (claimed and not (claimed & _record_tokens(successor, src)))):
            continue
        succ_plans = _identity_tokens(successor.get("plan_id"))
        if succ_plans and succ_plans & (old_plans | approved):
            return True
    return False


def _is_advisory_receipt(receipt: Mapping) -> bool:
    weight = receipt.get("voting_weight")
    if receipt.get("advisory_only") is True or (
            isinstance(weight, (int, float)) and not isinstance(weight, bool) and weight == 0):
        return True
    seats = [(receipt.get(key).get("role", "") if isinstance(receipt.get(key), Mapping)
              else receipt.get(key)) for key in ("seat", "role", "seat_role")]
    return any(isinstance(text, str) and "advisory" in text.casefold() for text in seats)


def _formal_receipt_reasons(receipt: Mapping, path: Path,
                            req_dir: Path, ledger: Mapping | None) -> list[str]:
    if _is_advisory_receipt(receipt):
        return []
    try:
        blockers, open_ids = _blocker_count(receipt), _open_blocker_ids(receipt)
    except ValueError:
        return [f"unverifiable_blocker_state:{path.name}"]
    verdict = receipt.get("verdict")
    if blockers is None or not isinstance(verdict, str) or verdict not in (PASS_VERDICTS | BLOCK_VERDICTS):
        return [f"unverifiable_blocker_state:{path.name}"]
    if ((blockers > 0 or bool(open_ids) or verdict in BLOCK_VERDICTS)
            and not _audit_superseded(receipt, path, req_dir, ledger)):
        return [f"unclosed_audit_receipt:{path.name}:{verdict}:{blockers or len(open_ids)}"]
    return []


def _inspect_json_receipt(receipt: Mapping, path: Path, req_dir: Path,
                          ledger: Mapping | None, rel: str) -> list[str]:
    """统一 fail-closed 校验：未知 schema、缺必要字段或含阻断一律保护。"""
    schema = receipt.get("schema")
    if schema not in (None, "wp-audit-receipt/1", "plan-approval-receipt/1", *KNOWN_NON_AUDIT_SCHEMAS):
        return [f"unknown_json_schema:{rel}:{schema}"]
    if schema not in KNOWN_NON_AUDIT_SCHEMAS and schema != "plan-approval-receipt/1":
        return _formal_receipt_reasons(receipt, path, req_dir, ledger)
    if schema == "plan-approval-receipt/1":
        anchor = receipt.get("anchor")
        sha = receipt.get("plan_sha256") or (anchor.get("plan_sha256") if isinstance(anchor, Mapping) else None)
        states = [receipt[key] for key in ("status", "state") if key in receipt]
        ids, pid, verdict = receipt.get("open_blocker_ids"), receipt.get("plan_id"), receipt.get("verdict")
        valid = (_blocker_count(receipt) == 0 and "open_blocker_ids" in receipt and isinstance(ids, list)
                 and ids == [] and not (isinstance(verdict, str) and verdict in BLOCK_VERDICTS)
                 and isinstance(pid, str) and pid.strip() and isinstance(sha, str) and sha.strip()
                 and states and all(isinstance(s, str) and s in EFFECTIVE_PLAN_STATES for s in states))
        return [] if valid else [f"invalid_plan_approval_receipt:{rel}"]
    try:
        blockers, open_ids = _blocker_count(receipt), _open_blocker_ids(receipt)
    except ValueError:
        return [f"unverifiable_blocker_state:{rel}"]
    return ([] if blockers == 0 and not open_ids and receipt.get("verdict") not in BLOCK_VERDICTS
            else [f"unverifiable_blocker_state:{rel}"])


def _audit_receipt_reasons(req_dir: Path, ledger: Mapping | None) -> list[str]:
    """全量嗅探所有 ``*.json``（零文件名跳过），逐目录/文件防重解析逃逸。"""
    reasons: list[str] = []
    paths.reject_reparse_chain(req_dir)
    for dirpath, dirnames, filenames in os.walk(req_dir, topdown=True, followlinks=False):
        current = Path(dirpath)
        for name in dirnames:
            paths.reject_reparse_chain(current / name)
        for name in sorted(filenames):
            if not name.lower().endswith(".json"):
                continue
            path = current / name
            paths.reject_reparse_chain(path)
            rel = path.relative_to(req_dir).as_posix()
            if rel in SNIFF_EXCLUDED or not path.is_file():
                continue
            receipt = _read_json_mapping(path)
            reasons.extend([f"unreadable_audit_receipt:{rel}"] if receipt is None
                           else _inspect_json_receipt(receipt, path, req_dir, ledger, rel))
    return reasons


def _walk_authority_refs(value):
    if isinstance(value, Mapping):
        for key, item in value.items():
            if key in AUTHORITY_PATH_KEYS:
                yield from item if isinstance(item, (list, tuple)) else [item]
            else:
                yield from _walk_authority_refs(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _walk_authority_refs(item)


def _within_root(base: Path, root_resolved: Path) -> bool:
    try:
        paths.reject_reparse_chain(base)
        return base.resolve(strict=False).is_relative_to(root_resolved)
    except (OSError, ValueError):
        return False


def _authority_reasons(req_dir: Path, root: Path, ledger: Mapping | None) -> list[str]:
    """扫描权威台账中的全部回执路径键，缺失/逃逸/不可判定一律保护该请求。"""
    reasons: list[str] = []
    root_resolved = root.resolve(strict=False)
    refs: list = []
    for name in AUTHORITY_FILES:
        path = req_dir / name
        if not path.is_file():
            continue
        paths.reject_reparse_chain(path)
        data = ledger if name == "plan-review-ledger.json" else _read_json_mapping(path)
        if data is None:
            raise ValueError("invalid_authority_json")
        refs.extend(_walk_authority_refs(data))
    for raw in refs:
        text = raw.replace("\\", "/").strip() if isinstance(raw, str) else ""
        bases = (([Path(text)] if Path(text).is_absolute() else [req_dir / text, root / text])
                 if text and "\x00" not in text else [])
        target = next((base for base in bases if _within_root(base, root_resolved)), None)
        rel = target.relative_to(root).as_posix() if target is not None else raw
        if target is None or not target.is_file():
            reasons.append(f"missing_referenced_receipt:{rel}")
        elif target.suffix.lower() == ".json":
            data = _read_json_mapping(target)
            reasons.extend([f"unverifiable_blocker_state:{rel}"] if data is None
                           else _inspect_json_receipt(data, target, req_dir, ledger, rel))
    return reasons


def _request_exit_reasons(req_dir: Path, hold_ids: set[str], root: Path) -> list[str]:
    ledger_path = req_dir / "plan-review-ledger.json"
    ledger = None
    if ledger_path.is_file():
        paths.reject_reparse_chain(ledger_path)
        ledger = store_plan_cross_review.load_plan_review_ledger(ledger_path)
    reasons = (["archive_hold"] if req_dir.name in hold_ids else []) + [
        f"hold_marker:{name}" for name in HOLD_FILES if (req_dir / name).exists()]
    applies = (req_dir / "plan-approval-receipt.json").exists() or any(req_dir.glob("plan-frozen-*.md"))
    reasons.extend(_ledger_reasons(ledger, applies) + _result_md_reasons(req_dir))
    if reasons:  # fail-closed 短路：仅提前确认保护，绝不提前放行
        return reasons
    reasons.extend(_audit_receipt_reasons(req_dir, ledger))
    return reasons + _authority_reasons(req_dir, root, ledger)


def _ordered_request_dirs(requests_dir: Path) -> list[tuple[str, Path]]:
    if not requests_dir.is_dir():
        return []
    result = []
    for entry in requests_dir.iterdir():
        if (not entry.is_dir() or paths.is_reparse_point(entry)
                or entry.name in (".", "..") or "\\" in entry.name):
            continue
        paths.reject_reparse_chain(entry)
        match = re.search(r"(\d{8})(?:-(\d+))?$", entry.name)
        key = (int(match.group(1)) if match else 0,
               int(match.group(2) or 0) if match else 0, entry.name)
        result.append((entry.name, entry, key))
    return [(name, path) for name, path, _ in sorted(result, key=lambda item: item[2])]


def _prunable_worktrees(worktree_entries: Sequence[Mapping], protected_ids: set[str]) -> list[dict]:
    return [dict(entry) for entry in worktree_entries
            if isinstance(entry, Mapping) and not entry.get("is_main")
            and entry.get("merged_into_main") is True and not entry.get("dirty")
            and not (isinstance(eid := entry.get("request_id"), str) and eid in protected_ids)
            and not (isinstance(branch := entry.get("branch"), str)
                     and any(pid in branch for pid in protected_ids))]


def _safe_compression_plan(root: Path, eligible_ids: list[str], protected: list[dict]) -> dict:
    empty = {"schema": request_archive_compressor.PLAN_SCHEMA, "keep_recent": 0, "min_bytes": 0, "entries": []}
    if not eligible_ids:
        return {**empty, "skipped_reason": "no_eligible_requests"}
    try:
        return request_archive_compressor.plan_request_archive_compression(
            root, keep_recent=0, request_ids=eligible_ids)
    except request_archive_compressor.RequestArchiveCompressionError as error:
        match = re.search(r"coordination[\\/]+requests[\\/]+([^\\/]+)[\\/]+", str(error))
        if ((offender := match.group(1) if match else None)
                and offender not in {item["request_id"] for item in protected}):
            protected.append({"request_id": offender, "reasons": ["unverifiable_blocker_state"]})
        return {**empty, "skipped_reason": "unverifiable_blocker_state", "error": str(error)}


def plan_coordination_lifecycle_exit(root: Path, *, keep_recent: int = 10,
                                     hold_ids: Sequence[str] = (), worktree_entries=None,
                                     timings: dict | None = None) -> dict:
    """对 ``coordination/requests`` 执行五重正向终态证明，产出纯规划退出清单。"""
    root = Path(root).absolute()
    if isinstance(keep_recent, bool) or not isinstance(keep_recent, int) or keep_recent < 0:
        raise ValueError("invalid_keep_recent")
    hold_set = set(runtime_gc_policy.normalize_runtime_gc_policy({"hold_ids": list(hold_ids)})["hold_ids"])
    started = time.perf_counter()
    outcomes = []
    for rid, req_dir in _ordered_request_dirs(root / "coordination" / "requests"):
        try:
            outcomes.append((rid, _request_exit_reasons(req_dir, hold_set, root)))
        except (OSError, UnicodeError, ValueError, json.JSONDecodeError):
            outcomes.append((rid, ["unverifiable_blocker_state"]))
    protected = [{"request_id": rid, "reasons": r} for rid, r in outcomes if r]
    terminal_ids = [rid for rid, r in outcomes if not r]
    if timings is not None:
        timings["terminal_checks_ms"] = round((time.perf_counter() - started) * 1000, 3)
    eligible_ids = terminal_ids[:-keep_recent] if keep_recent else terminal_ids
    compression_plan = _safe_compression_plan(root, eligible_ids, protected)
    return {"schema": "coordination-lifecycle-exit-plan/1", "keep_recent": keep_recent,
            "protected_requests": protected, "eligible_request_ids": eligible_ids,
            "compression_plan": compression_plan, "prunable_worktrees": _prunable_worktrees(
                worktree_entries or (), {item["request_id"] for item in protected})}


install_facade_bridge(__name__, (_coordination_exit_helpers,))
