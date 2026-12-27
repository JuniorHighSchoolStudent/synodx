"""Layer 4: multi-project fan-out two-phase confirmation store.

暂存提案（零 turn 创建）→ owner 确认后按实时 HEAD 委托确定性入队；
漂移中止时按统一补偿结果持久化状态与已补偿回合清单。
"""

from __future__ import annotations

import copy
import json
import time
from pathlib import Path

from synodx.orchestration.mobile import mobile_task_turn_store
from synodx.orchestration.scheduler import project_fanout_service
from synodx.orchestration.scheduler.project_fanout_coordinator import FanoutCoordinatorError
from synodx.storage.ledgers.store_fanout_ledger import FanoutLedgerCorruptError, FanoutLedgerLockError, compute_proposal_digest
from synodx.storage.ledgers.store_locked_json import atomic_write_compact_json, locked_file

_SCHEMA = "coordinator-fanout-confirmations/1"


def _stamp(now_ts: float | None) -> float:
    return round(time.time() if now_ts is None else float(now_ts), 3)


def _state_path(ledger_dir: Path) -> Path:
    return Path(ledger_dir) / "confirmations" / "state.json"


def _state_lock(ledger_dir: Path):
    return locked_file(_state_path(ledger_dir), lock_error_factory=FanoutLedgerLockError)


def _load_state(ledger_dir: Path) -> dict:
    path = _state_path(ledger_dir)
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {"schema": _SCHEMA, "staged": {}}
    except (OSError, UnicodeError) as error:
        raise FanoutLedgerCorruptError("fanout_confirmation_unreadable") from error
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as error:
        raise FanoutLedgerCorruptError("fanout_confirmation_invalid_json") from error
    if (not isinstance(payload, dict) or payload.get("schema") != _SCHEMA
            or not isinstance(payload.get("staged"), dict)):
        raise FanoutLedgerCorruptError("fanout_confirmation_invalid_state")
    return {"schema": _SCHEMA, "staged": dict(payload["staged"])}


def _save_state(ledger_dir: Path, state: dict) -> None:
    atomic_write_compact_json(_state_path(ledger_dir), state)


def _require_owner(actor_role: str) -> None:
    if actor_role != "owner":
        raise FanoutCoordinatorError("owner_required", "only owner may manage fanout")


def _staged_record(state: dict, fanout_id: str) -> dict:
    record = state["staged"].get(fanout_id)
    if not isinstance(record, dict):
        raise FanoutCoordinatorError("fanout_staged_not_found")
    return record


def _expire_if_needed(record: dict, stamp: float) -> bool:
    if stamp <= float(record.get("expires_at") or 0):
        return False
    record["status"] = "expired"
    record["expired_at"] = stamp
    return True


def stage_fanout_proposal(
    ledger_dir: Path, proposal: dict, *, live_revision_fn, policy: dict | None = None,
    ttl_sec: int = 1800, now_ts: float | None = None,
) -> dict:
    """校验提案与各项实时 HEAD 后暂存；不创建任何 turn。"""
    validated = project_fanout_service._revalidated_proposal(proposal, policy, now_ts)
    for item in validated["items"]:
        root = Path(item["canonical_root"])
        expected = item.get("expected_revision") or validated["revision"]
        if live_revision_fn(root) != expected:
            raise FanoutCoordinatorError(
                "fanout_item_revision_conflict",
                f"live revision drifted for {item['item_id']}")
    stamp = _stamp(now_ts)
    record = {
        "fanout_id": validated["fanout_id"],
        "status": "awaiting_confirmation",
        "proposal": validated,
        "proposal_digest": compute_proposal_digest(validated),
        "created_at": stamp,
        "expires_at": round(stamp + float(ttl_sec), 3),
    }
    with _state_lock(ledger_dir):
        state = _load_state(ledger_dir)
        state["staged"][validated["fanout_id"]] = record
        _save_state(ledger_dir, state)
    return dict(record)


def _submit_staged(record: dict, ledger_dir: Path, state: dict, *, ledger_path: Path,
                   policy: dict | None, state_dir: Path | None, hub,
                   now_ts: float | None, live_revision_fn) -> dict:
    try:
        return project_fanout_service.submit_fanout_to_scheduler_queue(
            record["proposal"], ledger_path=Path(ledger_path), policy=policy,
            state_dir=state_dir, now_ts=now_ts, live_revision_fn=live_revision_fn,
            abort_on_revision_drift=True, hub=hub)
    except FanoutCoordinatorError as error:
        if error.code != "fanout_item_revision_conflict":
            raise
        comp = getattr(error, "compensation", None) or {}
        record["status"] = comp.get("status", "aborted_drift_compensated")
        record["compensated_turn_ids"] = list(comp.get("compensated_turn_ids", []))
        record["compensation_outcomes"] = list(comp.get("outcomes", []))
        _save_state(ledger_dir, state)
        raise


def confirm_and_submit_fanout(
    ledger_dir: Path, *, fanout_id: str, actor_id: str, actor_role: str,
    expected_digest: str, ledger_path: Path, live_revision_fn, policy: dict | None = None,
    state_dir: Path | None = None, hub=None, now_ts: float | None = None,
) -> dict:
    """owner 确认暂存提案后委托确定性入队；漂移时持久化补偿结果并重抛。"""
    _require_owner(actor_role)
    stamp = _stamp(now_ts)
    with _state_lock(ledger_dir):
        state = _load_state(ledger_dir)
        record = _staged_record(state, fanout_id)
        if record.get("status") == "confirmed" and expected_digest == record.get("proposal_digest"):
            return dict(record)
        if record.get("status") == "cancelled":
            raise FanoutCoordinatorError("fanout_cancelled")
        if expected_digest != record.get("proposal_digest"):
            raise FanoutCoordinatorError("fanout_digest_mismatch")
        if record.get("status") == "expired" or _expire_if_needed(record, stamp):
            record["status"] = "expired"
            _save_state(ledger_dir, state)
            raise FanoutCoordinatorError("fanout_expired")
        result = _submit_staged(
            record, ledger_dir, state, ledger_path=ledger_path, policy=policy,
            state_dir=state_dir, hub=hub, now_ts=now_ts,
            live_revision_fn=live_revision_fn)
        record["status"] = "confirmed"
        record["confirmed_by"] = actor_id
        record["confirmed_at"] = stamp
        record["turn_mappings"] = result.get("turn_mappings", [])
        _save_state(ledger_dir, state)
        return dict(record)


def cancel_staged_fanout(
    ledger_dir: Path, *, fanout_id: str, actor_id: str, actor_role: str,
    reason: str = "", now_ts: float | None = None,
) -> dict:
    """owner 专属幂等取消；重复取消返回既有记录。"""
    _require_owner(actor_role)
    stamp = _stamp(now_ts)
    with _state_lock(ledger_dir):
        state = _load_state(ledger_dir)
        record = _staged_record(state, fanout_id)
        if record.get("status") == "cancelled":
            return dict(record)
        if record.get("status") == "confirmed":
            raise FanoutCoordinatorError("fanout_already_confirmed")
        record["status"] = "cancelled"
        record["cancelled_by"] = actor_id
        record["cancelled_at"] = stamp
        record["cancel_reason"] = reason
        _save_state(ledger_dir, state)
        return dict(record)


def list_staged_fanouts(ledger_dir: Path, *, now_ts: float | None = None) -> list[dict]:
    """列出暂存扇出；到期未确认项顺带标记为 expired。"""
    stamp = _stamp(now_ts)
    with _state_lock(ledger_dir):
        state = _load_state(ledger_dir)
        changed = False
        for record in state["staged"].values():
            if isinstance(record, dict) and record.get("status") == "awaiting_confirmation":
                changed = _expire_if_needed(record, stamp) or changed
        if changed:
            _save_state(ledger_dir, state)
        rows = [dict(record) for record in state["staged"].values() if isinstance(record, dict)]
    rows.sort(key=lambda row: (float(row.get("created_at") or 0), str(row.get("fanout_id"))))
    return rows


def _require_query_text(value: object, code: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise FanoutCoordinatorError(code)
    return value.strip()


def _query_stamp(now_ts: float | None) -> float:
    return float(int(time.time()) if now_ts is None else now_ts)


def _confirmation_items(record: dict) -> list[dict]:
    proposal = record.get("proposal")
    items = proposal.get("items") if isinstance(proposal, dict) else None
    if not isinstance(items, list) or not items:
        raise FanoutLedgerCorruptError("fanout_confirmation_invalid_proposal")
    cleaned: list[dict] = []
    for item in items:
        if not isinstance(item, dict) or not str(item.get("item_id") or "").strip():
            raise FanoutLedgerCorruptError("fanout_confirmation_invalid_proposal")
        cleaned.append(item)
    return cleaned


def _snapshot_confirmation(ledger_dir: Path, fanout_id: str) -> dict:
    with _state_lock(ledger_dir):
        snapshot = copy.deepcopy(_staged_record(_load_state(ledger_dir), fanout_id))
    status = snapshot.get("status")
    if status not in project_fanout_service.FANOUT_RESULT_CONFIRMATIONS:
        raise FanoutLedgerCorruptError("fanout_confirmation_invalid_status")
    return snapshot


def _visible_projects(items: list[dict], resolve_visible_project) -> dict[str, dict]:
    visible: dict[str, dict] = {}
    for item in items:
        root = item.get("canonical_root")
        try:
            mapping = resolve_visible_project(root)
        except FanoutCoordinatorError as error:
            if error.code == "fanout_project_ambiguous":
                raise FanoutCoordinatorError("fanout_staged_not_found") from error
            raise
        if not isinstance(mapping, dict) or not str(mapping.get("project_id") or "").strip():
            raise FanoutCoordinatorError("fanout_staged_not_found")
        visible[str(root)] = {
            "project_id": str(mapping["project_id"]).strip(),
            "project_root": mapping.get("project_root"),
        }
    return visible


def _read_mapped_turns(record: dict, items: list[dict]) -> dict[str, dict | None]:
    mappings: dict[str, dict] = {}
    rows = record.get("turn_mappings")
    if isinstance(rows, list):
        for row in rows:
            if isinstance(row, dict) and row.get("item_id"):
                mappings[str(row["item_id"])] = row
    turns: dict[str, dict | None] = {}
    for item in items:
        item_id = str(item["item_id"])
        mapping = mappings.get(item_id) or {}
        turn_id = mapping.get("turn_id")
        if not turn_id:
            turns[item_id] = None
            continue
        root = Path(mapping.get("canonical_root") or item.get("canonical_root") or "")
        try:
            turns[item_id] = mobile_task_turn_store.get_task_turn(root, str(turn_id))
        except (OSError, UnicodeError, mobile_task_turn_store.TaskTurnError):
            turns[item_id] = None
    return turns


def _read_query_bundle(ledger_dir: Path, fanout_id: str, resolve_visible_project):
    record = _snapshot_confirmation(ledger_dir, fanout_id)
    items = _confirmation_items(record)
    visibility = _visible_projects(items, resolve_visible_project)
    return record, _read_mapped_turns(record, items), visibility


def _query_visible_result(
    ledger_dir: Path, *, fanout_id: str, expected_digest: str,
    resolve_visible_project, now_ts: float,
) -> dict:
    first_record, first_turns, first_vis = _read_query_bundle(
        ledger_dir, fanout_id, resolve_visible_project)
    if first_record.get("proposal_digest") != expected_digest:
        raise FanoutCoordinatorError("fanout_digest_mismatch")
    first_view = project_fanout_service.project_fanout_result(
        first_record, turns_by_item_id=first_turns, visibility_by_root=first_vis,
        now_ts=now_ts)
    second_record, second_turns, second_vis = _read_query_bundle(
        ledger_dir, fanout_id, resolve_visible_project)
    second_view = project_fanout_service.project_fanout_result(
        second_record, turns_by_item_id=second_turns, visibility_by_root=second_vis,
        now_ts=now_ts)
    if first_view != second_view:
        raise FanoutCoordinatorError("fanout_state_changed")
    return first_view


def query_fanout_result(
    ledger_dir: Path, *, fanout_id: str, expected_digest: str, actor_role: str,
    resolve_visible_project, now_ts: float | None = None,
) -> dict:
    """只读查询原确认单逐项结果；零写账本、零补偿、零入队、零唤醒。"""
    _require_owner(actor_role)
    fanout_id = _require_query_text(fanout_id, "invalid_fanout_id")
    expected_digest = _require_query_text(expected_digest, "invalid_expected_digest")
    stamp = _query_stamp(now_ts)
    try:
        return _query_visible_result(
            Path(ledger_dir), fanout_id=fanout_id, expected_digest=expected_digest,
            resolve_visible_project=resolve_visible_project, now_ts=stamp)
    except FanoutCoordinatorError as error:
        if error.code == "fanout_project_ambiguous":
            raise FanoutCoordinatorError("fanout_staged_not_found") from error
        raise
    except (FanoutLedgerCorruptError, FanoutLedgerLockError):
        raise
    except Exception:
        raise FanoutCoordinatorError("service_unavailable") from None
