"""Extracted submodule ``coordination_exit_helpers`` from ``coordination_exit_orchestrator.py``."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from pathlib import Path
from synodx.orchestration.dispatch import dispatch_prompt
from synodx.runtime import paths
from synodx.storage.ledgers import store_locked_json


DECISION_ID_RE = re.compile(r"[A-Za-z0-9._-]{1,128}\Z")


DIAGNOSTIC_KEYS = ("selection_diagnostics", "allocation", "retests", "gate_summary", "skipped",
                   "uncovered_enabled_pools", "scheduling_decision", "package_routing")


TERMINAL_PLAN_STATES = frozenset({"approved", "superseded", "withdrawn", "rejected"})


EFFECTIVE_PLAN_STATES = frozenset({"approved", "accepted", "merged", "completed"})


NON_EFFECTIVE_STATUSES = frozenset({"withdrawn", "rejected", "invalidated", "superseded",
                                    "cancelled", "canceled", "draft", "pending", "blocked", "failed"})


PASS_VERDICTS = frozenset({"PASS", "SUPPORT", "APPROVED"})


TERMINAL_RESULT_STATUSES = frozenset({"merged", "accepted_archived", "superseded", "withdrawn"})


RESULT_STATUS_RE = re.compile(r"^\s*(?:status|exit_status)\s*:\s*['\"]?([A-Za-z0-9_-]+)['\"]?", re.M)


TERMINAL_EXIT_RE = re.compile(r"^\s*terminal_exit\s*:\s*true\b", re.M)


BLOCK_VERDICTS = frozenset({"BLOCK", "CHANGES_REQUESTED", "FAIL"})


HOLD_FILES = ("archive-hold.json", ".archive-hold")


KNOWN_NON_AUDIT_SCHEMAS = frozenset({
    "dispatch-receipt/1", "audit-wave-spec/1", "audit-wave-result/1", "slice-dispatch-manifest/1",
    "plan-freeze-spec/1", "docs-audit", "coordination-lifecycle-exit-plan/1",
    "request-archive-compression-plan/1", "request-archive-manifest/1", "coordination-exit-plan/1",
    "coordination-exit-receipt/1", "dispatch-diagnostics-dump/1"})


AUTHORITY_FILES = ("plan-review-ledger.json", "plan-approval-receipt.json", "dispatch-manifest.json")


AUTHORITY_PATH_KEYS = frozenset({
    "audit_receipt_path", "wp_audit_receipt_path", "receipt_path", "raw_output_path",
    "wp_audit_receipt", "result_file", "raw", "superseded_audit_receipt_paths"})


SNIFF_EXCLUDED = frozenset({"plan-review-ledger.json", "archive-hold.json"})


def _validate_decision_id(decision_id: str) -> str:
    if (not isinstance(decision_id, str) or not decision_id or ".." in decision_id or "/" in decision_id
            or "\\" in decision_id or any(ord(char) < 32 or ord(char) == 127 for char in decision_id)
            or DECISION_ID_RE.fullmatch(decision_id) is None):
        raise ValueError("invalid_decision_id")
    return decision_id


def _resolve_dump_target(runtime_root: Path, decision_id: str) -> Path:
    base = Path(runtime_root).absolute()
    paths.reject_reparse_chain(base)
    dump_dir = base / "dispatch-dumps"
    paths.reject_reparse_chain(dump_dir)
    dump_dir.mkdir(parents=True, exist_ok=True)
    target = dump_dir / f"{decision_id}.json"
    paths.reject_reparse_chain(target)
    if (dump_dir.resolve(strict=False).parent != base.resolve(strict=False)
            or target.resolve(strict=False).parent != dump_dir.resolve(strict=False)):
        raise ValueError("dispatch_dumps_path_escape")
    return target


def offload_scheduling_diagnostics(dispatch_payload: Mapping, *, runtime_root: Path,
                                   decision_id: str) -> dict:
    """将全量调度诊断原子转存至 ``<runtime_root>/dispatch-dumps/`` 并返回摘要。"""
    if not isinstance(dispatch_payload, Mapping):
        raise ValueError("invalid_dispatch_payload")
    _validate_decision_id(decision_id)
    target = _resolve_dump_target(Path(runtime_root), decision_id)
    raw = dispatch_prompt.dump_json_bytes({k: v for k, v in dispatch_payload.items() if k in DIAGNOSTIC_KEYS})
    store_locked_json.atomic_write_bytes(target, raw)
    data = target.read_bytes()
    return {"runtime_rel_path": f".runtime/dispatch-dumps/{decision_id}.json",
            "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}


def _open_blocker_ids(container: Mapping) -> list:
    value = container.get("open_blocker_ids")
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError("invalid_open_blocker_ids")
    return [str(item) for item in value if item]


def _ledger_reasons(ledger: Mapping | None, applies: bool) -> list[str]:
    if ledger is None:
        return ["missing_plan_review_ledger"] if applies else []
    plans, receipts = ledger.get("plans") or {}, ledger.get("receipts") or {}
    if not isinstance(plans, Mapping) or not isinstance(receipts, Mapping):
        raise ValueError("invalid_plan_review_ledger")
    reasons: list[str] = []
    for plan_id, plan in plans.items():
        if not isinstance(plan, Mapping):
            raise ValueError("invalid_plan_entry")
        if not plan.get("superseded_by") and plan.get("state") not in TERMINAL_PLAN_STATES:
            reasons.append(f"non_terminal_plan:{plan_id}:{plan.get('state')}")
        if _open_blocker_ids(plan):
            reasons.append(f"unclosed_plan_blockers:{plan_id}")
        subs = [sub for field in ("r1_submissions", "r2_submissions")
                for sub in plan.get(field) or []]
        for sub in subs:
            if not isinstance(sub, Mapping):
                raise ValueError("invalid_submission")
            seat = str(sub.get("seat", ""))
            if ("advisory" not in seat.lower() and sub.get("verdict") in BLOCK_VERDICTS
                    and not sub.get("resolved")):
                reasons.append(f"unclosed_formal_verdict:{plan_id}:{seat}:{sub['verdict']}")
    if _open_blocker_ids(ledger):
        reasons.append("unclosed_plan_blockers")
    for receipt_id, receipt in receipts.items():
        if not isinstance(receipt, Mapping):
            raise ValueError("invalid_receipt")
        if _open_blocker_ids(receipt):
            reasons.append("unclosed_receipt_blockers")
        if receipt.get("verdict") in BLOCK_VERDICTS and not receipt.get("superseded_by"):
            reasons.append(f"unclosed_formal_verdict:{receipt_id}:{receipt['verdict']}")
    return reasons


def _result_md_reasons(req_dir: Path) -> list[str]:
    try:
        lines = (req_dir / "result.md").read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError) as error:
        return ["missing_result_md" if isinstance(error, FileNotFoundError) else "unreadable_result_md"]
    head = "\n".join(lines[:30])
    if lines and lines[0].strip() == "---":
        end = next((i for i, line in enumerate(lines[1:], 1) if line.strip() == "---"), len(lines))
        head = "\n".join(lines[1:end]) + "\n\n" + head
    statuses, terminal = RESULT_STATUS_RE.findall(head), TERMINAL_EXIT_RE.search(head) is not None
    if statuses and statuses[0] not in TERMINAL_RESULT_STATUSES and not terminal:
        return [f"non_terminal_result_status:{statuses[0]}"]
    return [] if statuses or terminal else ["missing_machine_readable_exit_declaration"]


def _read_json_mapping(path: Path) -> Mapping | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, Mapping) else None
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None


def _identity_tokens(value: object) -> set[str]:
    """规范化身份字段为精确比对 token（禁止子串匹配）。"""
    if isinstance(value, str):
        stem = value.strip().removesuffix(".json").removesuffix("-wp-audit")
        return {stem.casefold()} if stem else set()
    if isinstance(value, (list, tuple, set, frozenset)):
        return set().union(*(_identity_tokens(item) for item in value))
    return set()


def _record_tokens(record: Mapping, path: Path | None) -> set[str]:
    tokens = set().union(*(_identity_tokens(record.get(key)) for key in ("plan_id", "receipt_id")))
    return tokens | _identity_tokens(path.name) if path is not None else tokens


def _valid_successor(record: Mapping, kind: str, req_dir: Path) -> bool:
    if any(isinstance(record.get(f), str) and record[f].strip().casefold() in NON_EFFECTIVE_STATUSES
           for f in ("status", "state")):
        return False
    try:
        blockers = _blocker_count(record)
        if blockers is None or blockers or _open_blocker_ids(record):
            return False
    except ValueError:
        return False
    verdict = record.get("verdict")
    if (isinstance(verdict, str) and verdict in BLOCK_VERDICTS or any(
            isinstance(record.get(k), str) and record[k].strip()
            and record[k].strip().casefold() != req_dir.name.casefold()
            for k in ("slice_id", "request_id"))):
        return False
    if kind == "receipt":
        return isinstance(verdict, str) and verdict in PASS_VERDICTS
    state = record.get("state") or record.get("status")
    anchor = record.get("anchor") if isinstance(record.get("anchor"), Mapping) else record
    sha = anchor.get("plan_sha256")
    return (isinstance(state, str) and state in EFFECTIVE_PLAN_STATES
            and isinstance(sha, str) and bool(sha.strip()))


def _approved_plan_ids(req_dir: Path, ledger: Mapping | None) -> set[str]:
    plans = (ledger or {}).get("plans") or {}
    approved = {pid for pid, plan in plans.items()
                if isinstance(plan, Mapping) and plan.get("state") in EFFECTIVE_PLAN_STATES}
    receipt = _read_json_mapping(req_dir / "plan-approval-receipt.json") or {}
    status = receipt.get("status") or receipt.get("state")
    if isinstance(status, str) and status.strip().casefold() in NON_EFFECTIVE_STATUSES:
        approved -= _identity_tokens(receipt.get("plan_id"))
    return approved


def _blocker_count(receipt: Mapping) -> int | None:
    value = receipt.get("open_blockers", 0)
    if value is None:
        return 0
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return len(value) if isinstance(value, (list, tuple, set, frozenset)) else None
