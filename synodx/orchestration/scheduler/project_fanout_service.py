"""Coordinator fan-out submission, idempotent ledger and cross-project inbox.

协调者只提交排队回合，不直接起进程；账本按 ``fanout_id`` 幂等去重，
存储与锁下沉到 ``store_fanout_ledger``（Layer 3），损坏账本 fail-closed。
"""

from __future__ import annotations

import hashlib
import time
from pathlib import Path

from synodx.orchestration.mobile import mobile_task_turn_store
from synodx.orchestration.projects import project_needs_me_inbox
from synodx.orchestration.projects.project_collab_inbox_reader import collect_project_collab_inbox_state
from synodx.orchestration.scheduler import project_fanout_coordinator
from synodx.storage.ledgers.store_fanout_ledger import FANOUT_LEDGER_SCHEMA, FanoutLedgerCorruptError, FanoutLedgerLockError, compute_proposal_digest, fanout_ledger_lock, load_fanout_ledger, save_fanout_ledger

__all__ = [
    "FANOUT_LEDGER_SCHEMA",
    "FANOUT_RESULT_SCHEMA",
    "FanoutLedgerCorruptError",
    "FanoutLedgerLockError",
    "compensate_fanout_turns",
    "deterministic_fanout_turn_id",
    "project_fanout_result",
    "query_project_inbox",
    "submit_fanout_to_scheduler_queue",
]

FANOUT_RESULT_SCHEMA = "fanout-result/1"
FANOUT_RESULT_CONFIRMATIONS = frozenset({
    "awaiting_confirmation", "confirmed", "cancelled", "expired",
    "aborted_drift_partial_running", "aborted_drift_compensated",
})
_TURN_STATUSES = frozenset({
    "completed", "failed", "blocked", "running", "queued", "cancelled",
})
_RESULT_ITEM_STATUSES = _TURN_STATUSES | frozenset({"unknown", "awaiting_approval"})
_DRIFT_REASON = "fanout_aborted_revision_drift"


def _raw_items(proposal: dict) -> list[dict]:
    items = proposal.get("items")
    if not isinstance(items, list) or not items:
        raise project_fanout_coordinator.FanoutCoordinatorError("invalid_proposal")
    raws = []
    for item in items:
        if not isinstance(item, dict):
            raise project_fanout_coordinator.FanoutCoordinatorError("invalid_item")
        raw = {
            "item_id": item.get("item_id"), "project_root": item.get("canonical_root"),
            "prompt": item.get("prompt"), "mode": item.get("mode"),
            "assistant_role": item.get("assistant_role"), "preferred_pool": item.get("preferred_pool"),
            "frozen_model_id": item.get("frozen_model_id"), "frozen_effort": item.get("frozen_effort"),
            "write_scope": item.get("write_scope") or None,
        }
        if item.get("expected_revision") is not None:
            raw["expected_revision"] = item.get("expected_revision")
        raws.append(raw)
    return raws


def _revalidated_proposal(proposal: dict, policy: dict | None,
                          now_ts: float | None) -> dict:
    """重新走一遍提案校验，防止提交前被篡改（门禁、写集、身份）。"""
    if not isinstance(proposal, dict):
        raise project_fanout_coordinator.FanoutCoordinatorError("invalid_proposal")
    return project_fanout_coordinator.build_fanout_proposal(
        fanout_id=proposal.get("fanout_id"), revision=proposal.get("revision"),
        summary_owner=proposal.get("summary_owner"), items=_raw_items(proposal),
        policy=policy, now_ts=now_ts,
    )


def _turn_status(turn: dict | None) -> str:
    if turn is None:
        return "unknown"
    if turn.get("paused_deferred") is True:
        return "blocked"
    status = turn.get("status")
    return status if status in _TURN_STATUSES else "unknown"


def _item_revision(proposal: dict, item: dict) -> str:
    return item.get("expected_revision") or proposal["revision"]


def deterministic_fanout_turn_id(fanout_id: str, item_id: str) -> str:
    body = f"{fanout_id}:{item_id}".encode("utf-8")
    return "trn-fan-" + hashlib.sha256(body).hexdigest()[:16]


def _compensate_turn(root: Path, turn: dict, *, hub, state_dir: Path | None,
                     now_ts: float | None) -> str:
    turn_id, status = str(turn["turn_id"]), turn.get("status")
    if status in ("queued", "awaiting_approval"):
        patch = {"status": "cancelled", "cancel_requested": True, "error_code": _DRIFT_REASON}
        mobile_task_turn_store.update_task_turn(
            root, turn_id, patch, now_ts=now_ts, state_dir=state_dir)
        return "cancelled"
    if status == "running":
        mobile_task_turn_store.update_task_turn(
            root, turn_id, {"cancel_requested": True}, now_ts=now_ts, state_dir=state_dir)
        if hub is None:
            return "cancel_requested_running_no_hub"
        hub.cancel_turn(root, turn_id, reason=_DRIFT_REASON)
        return "cancel_requested_running"
    if status in mobile_task_turn_store.TERMINAL_TURN_STATES:
        return "already_terminal"
    return "unknown"


def compensate_fanout_turns(proposal: dict, *, state_dir: Path | None = None,
                            hub=None, now_ts: float | None = None) -> dict:
    outcomes, compensated, has_running = [], [], False
    for item in proposal.get("items", []):
        root = Path(item["canonical_root"])
        turn_id = deterministic_fanout_turn_id(proposal["fanout_id"], item["item_id"])
        turn = mobile_task_turn_store.get_task_turn(root, turn_id, state_dir=state_dir)
        if turn is None:
            continue
        status = _compensate_turn(root, turn, hub=hub, state_dir=state_dir, now_ts=now_ts)
        outcomes.append({"item_id": item["item_id"], "turn_id": turn_id,
                         "compensation_status": status})
        if status == "already_terminal":
            continue
        compensated.append(turn_id)
        has_running = has_running or status.startswith("cancel_requested_running")
    overall = "aborted_drift_partial_running" if has_running else "aborted_drift_compensated"
    return {"status": overall, "compensated_turn_ids": compensated, "outcomes": outcomes}


def _revision_conflict(proposal: dict, *, state_dir: Path | None, hub, now_ts: float | None):
    comp = compensate_fanout_turns(proposal, state_dir=state_dir, hub=hub, now_ts=now_ts)
    error = project_fanout_coordinator.FanoutCoordinatorError(
        "fanout_item_revision_conflict", f"fanout {proposal['fanout_id']!r} revision drifted")
    error.compensation = comp
    return error


def _preflight_revision_check(proposal, live_revision_fn, *, state_dir, hub, now_ts):
    for item in proposal["items"]:
        root = Path(item["canonical_root"])
        if live_revision_fn(root) != _item_revision(proposal, item):
            raise _revision_conflict(proposal, state_dir=state_dir, hub=hub, now_ts=now_ts)


def _create_turn(proposal: dict, item: dict, *, state_dir: Path | None,
                 now_ts: float | None, live, hub) -> dict:
    root = Path(item["canonical_root"])
    revision = proposal["revision"] if live is None else _item_revision(proposal, item)
    kwargs = {
        "prompt": item["prompt"], "mode": item["mode"],
        "actor_id": proposal["summary_owner"], "preferred_pool": item["preferred_pool"],
        "frozen_model_id": item["frozen_model_id"], "frozen_effort": item["frozen_effort"],
        "frozen_pool": item["preferred_pool"], "fanout_id": proposal["fanout_id"],
        "assistant_role": item["assistant_role"]["role_id"], "revision": revision,
        "now_ts": now_ts, "state_dir": state_dir,
    }
    if live is None:
        return mobile_task_turn_store.create_task_turn(root, **kwargs)
    turn_id = deterministic_fanout_turn_id(proposal["fanout_id"], item["item_id"])
    with mobile_task_turn_store.turn_dir_lock(root, state_dir=state_dir):
        existing = mobile_task_turn_store.get_task_turn(root, turn_id, state_dir=state_dir)
        if existing is not None:
            return existing
        if live(root) != revision:
            raise _revision_conflict(proposal, state_dir=state_dir, hub=hub, now_ts=now_ts)
        return mobile_task_turn_store.create_task_turn(root, turn_id=turn_id, **kwargs)


def _create_turns(proposal: dict, *, state_dir: Path | None, now_ts: float | None,
                  live=None, hub) -> tuple[list[dict], list[dict]]:
    """逐项建 turn；单项失败（含 ``OSError``）只标记该项失败，其余继续。"""
    mappings, outcomes = [], []
    for item in proposal["items"]:
        mapping = {"item_id": item["item_id"], "canonical_root": item["canonical_root"],
                   "turn_id": None}
        try:
            turn = _create_turn(proposal, item, state_dir=state_dir, now_ts=now_ts,
                                live=live, hub=hub)
        except (mobile_task_turn_store.TaskTurnError, OSError) as error:
            mapping["status"] = "failed"
            mapping["error_code"] = getattr(error, "code", None) or "turn_create_failed"
            outcomes.append({"item_id": item["item_id"], "status": "failed"})
        else:
            mapping["turn_id"] = str(turn["turn_id"])
            outcomes.append({"item_id": item["item_id"], "status": _turn_status(turn)})
        mappings.append(mapping)
    return mappings, outcomes


def _refresh_outcomes(mappings: list[dict], *, state_dir: Path | None) -> list[dict]:
    outcomes = []
    for mapping in mappings:
        if mapping.get("turn_id") is None:
            outcomes.append({"item_id": mapping.get("item_id"), "status": "failed"})
            continue
        turn = mobile_task_turn_store.get_task_turn(
            Path(mapping["canonical_root"]), str(mapping["turn_id"]), state_dir=state_dir)
        outcomes.append({"item_id": mapping.get("item_id"), "status": _turn_status(turn)})
    return outcomes


def _replay(existing: object, proposal: dict, digest: str, *,
            state_dir: Path | None) -> dict:
    if not isinstance(existing, dict) or not isinstance(existing.get("turn_mappings"), list):
        raise FanoutLedgerCorruptError("fanout_ledger_invalid_entry")
    stored = existing.get("revision")
    if stored != proposal["revision"]:
        raise project_fanout_coordinator.FanoutCoordinatorError(
            "fanout_revision_conflict",
            f"ledger revision {stored!r} != proposal revision {proposal['revision']!r}")
    if existing.get("proposal_digest") != digest:
        raise project_fanout_coordinator.FanoutCoordinatorError(
            "fanout_payload_conflict",
            f"fanout {proposal['fanout_id']!r} revision {proposal['revision']!r} "
            "already recorded with a different payload digest")
    mappings = existing["turn_mappings"]
    summary = project_fanout_coordinator.summarize_fanout_status(
        proposal, _refresh_outcomes(mappings, state_dir=state_dir))
    return {"idempotent_replay": True, "fanout_id": proposal["fanout_id"],
            "revision": stored, "turn_mappings": mappings, "summary": summary}


def submit_fanout_to_scheduler_queue(
    proposal: dict, *, ledger_path: Path, policy: dict | None = None,
    state_dir: Path | None = None, now_ts: float | None = None,
    live_revision_fn=None, abort_on_revision_drift: bool = False, hub=None,
) -> dict:
    """按 ``fanout_id`` 幂等入队；读-查-建-写临界区全程持锁，绝不重复建 turn。"""
    validated = _revalidated_proposal(proposal, policy, now_ts)
    digest = compute_proposal_digest(validated)
    drift_mode = abort_on_revision_drift and live_revision_fn is not None
    if drift_mode:
        _preflight_revision_check(
            validated, live_revision_fn, state_dir=state_dir, hub=hub, now_ts=now_ts)
    live = live_revision_fn if drift_mode else None
    with fanout_ledger_lock(ledger_path):
        ledger = load_fanout_ledger(ledger_path)
        fanout_id = validated["fanout_id"]
        existing = ledger["fanouts"].get(fanout_id)
        if existing is not None:
            return _replay(existing, validated, digest, state_dir=state_dir)
        mappings, outcomes = _create_turns(
            validated, state_dir=state_dir, now_ts=now_ts, live=live, hub=hub)
        ledger["fanouts"][fanout_id] = {
            "revision": validated["revision"], "submitted_at": validated["created_at"],
            "proposal_digest": digest, "turn_mappings": mappings,
        }
        save_fanout_ledger(ledger_path, ledger)
    return {
        "idempotent_replay": False, "fanout_id": fanout_id,
        "revision": validated["revision"], "turn_mappings": mappings,
        "summary": project_fanout_coordinator.summarize_fanout_status(validated, outcomes),
    }


def query_project_inbox(
    project_roots: list[Path], *, help_requests: list[dict] = (),
    approvals: list[dict] = (), state_dir: Path | None = None,
    limit_per_project: int = 50, now_ts: float | None = None,
) -> dict:
    """聚合多个项目的排队回合与显式握手/续接预留为单一「需要我」优先收件箱。"""
    turns, handshakes, reservations, alerts = [], [], [], []
    ts = int(time.time() if now_ts is None else float(now_ts))
    for root in project_roots:
        resolved = Path(root).resolve()
        for turn in mobile_task_turn_store.list_task_turns(
            resolved, limit=limit_per_project, state_dir=state_dir
        ):
            row = dict(turn)
            row.setdefault("project_root", str(resolved))
            turns.append(row)
        if state_dir is None:
            hs_rows, res_rows, alert_rows = collect_project_collab_inbox_state(resolved, limit=limit_per_project, now_ts=ts)
            handshakes.extend(hs_rows)
            reservations.extend(res_rows)
            alerts.extend(alert_rows)
    return project_needs_me_inbox.build_needs_me_inbox(
        turns, help_requests=list(help_requests),
        approvals=list(approvals), handshakes=handshakes,
        relay_reservations=reservations, ledger_alerts=alerts, now_ts=now_ts,
    )


def _index_rows(rows: object) -> dict[str, dict]:
    indexed: dict[str, dict] = {}
    if not isinstance(rows, list):
        return indexed
    for row in rows:
        if isinstance(row, dict) and row.get("item_id"):
            indexed[str(row["item_id"])] = row
    return indexed


def _result_confirmation(record: dict, now_ts: float) -> str:
    status = record.get("status")
    if status not in FANOUT_RESULT_CONFIRMATIONS:
        raise FanoutLedgerCorruptError("fanout_confirmation_invalid_status")
    expires_at = float(record.get("expires_at") or 0)
    if status == "awaiting_confirmation" and now_ts > expires_at:
        return "expired"
    return status


def _turn_owned(record: dict, mapping: dict, turn: dict | None) -> bool:
    if not isinstance(turn, dict) or not mapping:
        return False
    mapped_id = mapping.get("turn_id")
    if not mapped_id or str(turn.get("turn_id") or "") != str(mapped_id):
        return False
    return turn.get("fanout_id") == record.get("fanout_id")


def _result_item_status(record: dict, mapping: dict, turn: dict | None) -> tuple[str, object]:
    mapped_error = mapping.get("error_code") if mapping else None
    if mapping and mapping.get("turn_id") is None and mapping.get("status") == "failed":
        return "failed", mapped_error
    if not _turn_owned(record, mapping, turn):
        return "unknown", mapped_error
    assert turn is not None
    if turn.get("paused_deferred") is True:
        return "blocked", turn.get("error_code") or mapped_error
    status = turn.get("status")
    if status not in _RESULT_ITEM_STATUSES:
        return "unknown", turn.get("error_code") or mapped_error
    return str(status), turn.get("error_code") or mapped_error


def _result_item(*, item_id: str, record: dict, mapping: dict, turn: dict | None,
                 compensation: dict | None, project_id: object) -> dict:
    status, error_code = _result_item_status(record, mapping, turn)
    row: dict = {"item_id": item_id, "status": status}
    if project_id:
        row["project_id"] = project_id
    turn_id = mapping.get("turn_id") if mapping else None
    if turn_id:
        row["turn_id"] = turn_id
    if isinstance(compensation, dict) and compensation.get("compensation_status") is not None:
        row["compensation_status"] = compensation["compensation_status"]
    if error_code:
        row["error_code"] = error_code
    return row


def _confirmed_success(confirmation: str, items: list[dict]) -> bool:
    return bool(confirmation == "confirmed" and items
                and all(row.get("status") == "completed" for row in items))


def _eligible_to_repreview(confirmation: str, items: list[dict]) -> list[str]:
    if confirmation != "confirmed":
        return []
    return [row["item_id"] for row in items if row.get("status") == "failed"]


def project_fanout_result(
    record: dict, *, turns_by_item_id: dict, visibility_by_root: dict, now_ts: float,
) -> dict:
    """纯投影：确认视图、逐项状态、成败与可重新预览项；零 I/O。"""
    confirmation = _result_confirmation(record, now_ts)
    proposal = record.get("proposal") if isinstance(record.get("proposal"), dict) else {}
    proposal_items = proposal.get("items") if isinstance(proposal.get("items"), list) else []
    mappings = _index_rows(record.get("turn_mappings"))
    compensations = _index_rows(record.get("compensation_outcomes"))
    items = []
    for item in proposal_items:
        if not isinstance(item, dict) or not item.get("item_id"):
            continue
        item_id = str(item["item_id"])
        root_key = str(item.get("canonical_root") or "")
        vis = visibility_by_root.get(root_key) or {}
        items.append(_result_item(
            item_id=item_id, record=record, mapping=mappings.get(item_id) or {},
            turn=turns_by_item_id.get(item_id), compensation=compensations.get(item_id),
            project_id=vis.get("project_id") if isinstance(vis, dict) else None))
    return {
        "schema": FANOUT_RESULT_SCHEMA, "fanout_id": record.get("fanout_id"),
        "proposal_digest": record.get("proposal_digest"), "confirmation": confirmation,
        "confirmed_success": _confirmed_success(confirmation, items),
        "items": items, "eligible_to_repreview": _eligible_to_repreview(confirmation, items),
    }
