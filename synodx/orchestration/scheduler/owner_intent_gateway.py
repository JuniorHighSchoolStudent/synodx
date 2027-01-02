"""Owner action inbox, immutable communication records, and dispatch control."""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from synodx.runtime.execution.process_env_policy import runtime_timeout
from synodx.orchestration.projects.project_collab_inbox_reader import (
    project_action_inbox_for_viewer,
    summarize_collab_action_inbox,
)
from synodx.runtime.paths import resolve_git_common_dir, resolve_project_runtime_dir
from synodx.storage.ledgers.persistent_event_cursor_stream import publish_project_cursor_event
from synodx.storage.ledgers.store_locked_json import locked_file
from synodx.telemetry.gc.runtime_gc_admission import GcAdmissionError, acquire_object_fence, release_object_fence

OWNER_INBOX_SCHEMA = "owner-action-inbox/1"
COMM_RECORD_SCHEMA = "communication-record/1"
DRAFT_LESSON_SCHEMA = "knowledge-lesson-draft/1"
PROCESSED_INTENTS_CAP = 256
_INBOX_NAME = "inbox-state.json"
_STATE_LOCKS_GUARD = threading.Lock()
_STATE_LOCKS: dict[str, threading.RLock] = {}
@contextmanager
def _state_lock(sync_dir: Path):
    key = os.path.normcase(str(Path(sync_dir).resolve()))
    with _STATE_LOCKS_GUARD:
        proc_lock = _STATE_LOCKS.setdefault(key, threading.RLock())
    err_fn = lambda: OwnerIntentError("inbox_lock_timeout", status_code=503)
    with proc_lock, locked_file(Path(sync_dir) / _INBOX_NAME, lock_error_factory=err_fn):
        yield

class OwnerIntentError(ValueError):
    def __init__(self, code: str, message: str = "", *, status_code: int = 400):
        self.code = code
        self.status_code = status_code
        super().__init__(message or code)
def _empty_state() -> dict:
    return {"schema": OWNER_INBOX_SCHEMA, "inbox_revision": 1, "paused": False,
            "dispatch_reason": "", "help_requests": [], "processed_intents": {}}
def _dump(payload: dict) -> bytes:
    rendered = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return rendered.encode("utf-8")
def _required_text(value: object, code: str) -> str:
    if not isinstance(value, str) or value.strip() == "":
        raise OwnerIntentError(code, status_code=400)
    return value.strip()
def _string_list(values: object, code: str) -> list[str]:
    if isinstance(values, (str, bytes)) or not isinstance(values, (list, tuple)):
        raise OwnerIntentError(code, status_code=400)
    return [str(item) for item in values]
def _stamp(now_ts: float | None) -> float:
    return round(time.time() if now_ts is None else float(now_ts), 3)
def _require_revision(expected_revision: object) -> None:
    if isinstance(expected_revision, bool) or not isinstance(expected_revision, int):
        raise OwnerIntentError("invalid_intent_envelope", status_code=400)
def _dispatch_label(paused: bool, active_task_count: int) -> str:
    if not paused:
        return "active"
    return "paused_draining" if int(active_task_count) > 0 else "paused_quiescent"
def resolve_mobile_sync_dir(project_root: Path, state_dir: Path | None = None) -> Path:
    if state_dir is not None:
        return Path(state_dir)
    root = Path(project_root)
    config = root / "coordination" / "project-config.json"
    if resolve_git_common_dir(root) is not None and not config.is_file():
        return resolve_project_runtime_dir(root) / "mobile_sync"
    if (root / "coordination").is_dir():
        return root / "coordination" / ".runtime" / "mobile_sync"
    return root / ".synodx" / "mobile_sync"
def _load_state(sync_dir: Path) -> dict:
    path, state = sync_dir / _INBOX_NAME, _empty_state()
    if not path.is_file():
        return state
    raw = json.loads(path.read_text(encoding="utf-8"))
    reason = raw.get("dispatch_reason", raw.get("reason", ""))
    state.update(inbox_revision=int(raw.get("inbox_revision", 1)), paused=bool(raw.get("paused", False)),
                 dispatch_reason=str(reason or ""), help_requests=list(raw.get("help_requests") or []),
                 processed_intents=dict(raw.get("processed_intents") or {}))
    return state
def _fence_target(path: Path) -> tuple[Path, str] | None:
    """Map a managed runtime path onto the GC entry object it mutates."""
    resolved = Path(path).resolve()
    for parent in resolved.parents:
        if parent.name == ".runtime" and parent.parent.name == "coordination":
            rel = resolved.relative_to(parent)
            entry = Path(*rel.parts[:2]) if rel.parts[0] == "worktrees" else rel.parts[0]
            return parent.parent.parent, (parent.relative_to(parent.parent.parent) / entry).as_posix()
        if parent.name == "synodx" and parent.parent.name == ".git":
            rel = resolved.relative_to(parent)
            if rel.parts:
                entry = Path(*rel.parts[:2]).as_posix() if rel.parts[0] == "worktrees" and len(rel.parts) >= 2 else rel.parts[0]
                return parent.parent.parent, f".git/synodx/{entry}"
    return None
@contextmanager
def _runtime_fence(path: Path, body: bytes):
    """Hold the GC object fence for `path`; every write failure still releases it."""
    target, fence, token = _fence_target(path), None, None
    if target is not None:
        try:
            fence, token = acquire_object_fence(
                *target, owner_id="owner_intent_gateway", plan_id="owner-intent-gateway",
                plan_digest=hashlib.sha256(body).hexdigest())
        except GcAdmissionError:
            raise OwnerIntentError("runtime_object_fenced", status_code=409) from None
    try:
        yield
    finally:
        if fence is not None:
            release_object_fence(fence, token)

def _atomic_write_json(path: Path, payload: dict) -> None:
    """Writers into `.runtime` share the GC object fence for the same entry id."""
    from synodx.runtime.io_primitives import atomic_write_bytes
    path.parent.mkdir(parents=True, exist_ok=True)
    body = _dump(payload)
    with _runtime_fence(path, body):
        atomic_write_bytes(path, body, prefix=".inbox-")
def _write_new_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    body = _dump(payload)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    with _runtime_fence(path, body):
        fd = os.open(os.fspath(path), flags, 0o644)
        try:
            os.write(fd, body)
            os.fsync(fd)
        finally:
            os.close(fd)
def _help_counts(items: list) -> tuple[int, int]:
    opened = sum(isinstance(item, dict) and item.get("status") == "open" for item in items)
    closed = sum(isinstance(item, dict) and item.get("status") == "resolved" for item in items)
    return opened, closed
def _archive_paths(directory: Path) -> list[Path]:
    if not directory.is_dir():
        return []
    return sorted(path for path in directory.glob("*.json") if path.is_file())
def _read_archive(directory: Path) -> list[dict]:
    rows: list[dict] = []
    for path in _archive_paths(directory):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            continue
        if isinstance(payload, dict):
            rows.append(payload)
    return rows
def is_project_dispatch_paused(project_root: Path, *, state_dir: Path | None = None) -> bool:
    sync_dir = resolve_mobile_sync_dir(project_root, state_dir)
    return bool(_load_state(sync_dir).get("paused", False))

def get_mobile_sync_summary(project_root: Path, *, active_task_count: int = 0, state_dir: Path | None = None) -> dict:
    sync_dir = resolve_mobile_sync_dir(project_root, state_dir)
    state = _load_state(sync_dir)
    opened, closed = _help_counts(state["help_requests"])
    return {"inbox_revision": int(state["inbox_revision"]), "open_help_count": opened,
            "resolved_help_count": closed,
            "draft_lesson_count": len(_archive_paths(sync_dir / "draft_lessons")),
            "communication_count": len(_archive_paths(sync_dir / "communications")),
            "dispatch_state": _dispatch_label(bool(state["paused"]), active_task_count)}
def _run_git(root: Path, args: list[str]) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            ["git", "-C", os.fspath(root), *args], capture_output=True, check=False,
            text=True, encoding="utf-8", errors="replace", timeout=runtime_timeout("GIT_METADATA"), shell=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
def _diff_sections(text: str) -> list[list[str]]:
    sections, current = [], []
    for line in text.splitlines():
        if line.startswith("diff --git ") and current:
            sections.append(current)
            current = []
        if line.startswith("diff --git ") or current:
            current.append(line)
    return sections + ([current] if current else [])
def _section_path(header: str) -> str:
    body = header[11:] if header.startswith("diff --git ") else header
    if body.startswith('"'):
        right = body.rsplit('" "', 1)[-1].removesuffix('"')
        return right[2:] if right.startswith("b/") else right
    index = body.rfind(" b/")
    return body[index + 3:] if index >= 0 else body
def _diff_counts(lines: list[str]) -> tuple[int, int]:
    additions = sum(line.startswith("+") and not line.startswith("+++") for line in lines)
    deletions = sum(line.startswith("-") and not line.startswith("---") for line in lines)
    return additions, deletions
def _file_record(lines: list[str], max_lines: int) -> dict:
    limit = max(0, int(max_lines))
    additions, deletions = _diff_counts(lines)
    return {"path": _section_path(lines[0]) if lines else "", "additions": additions,
            "deletions": deletions, "patch": "\n".join(lines[:limit]),
            "truncated": len(lines) > limit}
def collect_controlled_git_diff(project_root: Path, *, max_files: int = 12, max_lines_per_file: int = 60) -> dict:
    root = Path(project_root)
    if not root.is_dir():
        raise OwnerIntentError("invalid_project_root", status_code=400)
    probed = _run_git(root, ["rev-parse", "--verify", "HEAD"])
    if probed is None or probed.returncode != 0 or not probed.stdout.strip():
        return {"available": False, "head_commit": None, "file_count": 0, "files": []}
    diff = _run_git(root, ["diff", "HEAD", "--unified=2", "--no-color"])
    text = diff.stdout if diff is not None and diff.returncode == 0 else ""
    files = [_file_record(lines, max_lines_per_file) for lines in _diff_sections(text)[:max(0, int(max_files))]]
    return {"available": True, "head_commit": probed.stdout.strip(), "file_count": len(files), "files": files}
def _help_item(fields: dict, now_ts: float | None) -> dict:
    return {"help_id": "hlp-" + secrets.token_hex(6), "work_ref": fields["work_ref"],
            "role_id": fields["role_id"], "title": fields["title"], "question": fields["question"],
            "options": fields["options"], "context_refs": fields["context_refs"],
            "severity": fields["severity"], "status": "open", "created_at": _stamp(now_ts),
            "resolution": None}
def submit_owner_help_request(project_root: Path, *, work_ref: str, role_id: str, title: str, question: str, options: list[str] | tuple[str, ...] = (), context_refs: list[str] | tuple[str, ...] = (), severity: str = "awaiting_owner", now_ts: float | None = None, state_dir: Path | None = None, dedup_key: str | None = None) -> dict:
    code = "invalid_help_request"
    fields = {"work_ref": _required_text(work_ref, code), "role_id": _required_text(role_id, code),
              "title": _required_text(title, code), "question": _required_text(question, code),
              "options": _string_list(options, code), "context_refs": _string_list(context_refs, code),
              "severity": str(severity)}
    key = None if dedup_key is None else _required_text(dedup_key, code)
    sync_dir = resolve_mobile_sync_dir(project_root, state_dir)
    with _state_lock(sync_dir):
        state = _load_state(sync_dir)
        existing = next((item for item in state["help_requests"]
                         if isinstance(item, dict) and key is not None and item.get("dedup_key") == key), None)
        if existing is not None:
            return {**existing, "inbox_revision": state["inbox_revision"], "deduplicated": True}
        item = _help_item(fields, now_ts)
        if key is not None:
            item["dedup_key"] = key
        state["inbox_revision"] = int(state["inbox_revision"]) + 1
        state["help_requests"].append(item)
        _atomic_write_json(sync_dir / _INBOX_NAME, state)
    if state_dir is None and resolve_git_common_dir(Path(project_root)) is not None:
        publish_project_cursor_event(
            Path(project_root), "help_request_opened",
            {"help_id": item["help_id"], "work_ref": item["work_ref"], "title": item["title"]},
            state_revision=str(state["inbox_revision"]),
        )
    return {**item, "inbox_revision": state["inbox_revision"], "deduplicated": False}
def _safe_comm_id(value: object, code: str) -> str:
    text = _required_text(value, code)
    if any(char in text for char in "\\/:\x00") or ".." in text:
        raise OwnerIntentError(code, status_code=400)
    return text

def append_communication_record(project_root: Path, record: dict, *, state_dir: Path | None = None) -> dict:
    """Append one immutable communication record; same comm_id returns the stored copy."""
    if not isinstance(record, dict):
        raise OwnerIntentError("invalid_communication_record", status_code=400)
    comm_id = _safe_comm_id(record.get("comm_id"), "invalid_communication_record")
    sync_dir = resolve_mobile_sync_dir(project_root, state_dir)
    path = sync_dir / "communications" / f"{comm_id}.json"
    with _state_lock(sync_dir):
        try:
            _write_new_json(path, record)
            return {**record, "deduplicated": False}
        except FileExistsError:
            stored = _read_archive(sync_dir / "communications")
            previous = next((item for item in stored if item.get("comm_id") == comm_id), record)
            return {**previous, "deduplicated": True}


def get_action_inbox(project_root: Path, *, active_task_count: int = 0, include_diff: bool = True, state_dir: Path | None = None, viewer_redacted: bool = False) -> dict:
    summary = get_mobile_sync_summary(project_root, active_task_count=active_task_count, state_dir=state_dir)
    sync_dir = resolve_mobile_sync_dir(project_root, state_dir)
    state = _load_state(sync_dir)
    diff = (None if viewer_redacted else collect_controlled_git_diff(project_root)) if include_diff else None
    helps = [dict(item) for item in state["help_requests"] if isinstance(item, dict)]
    collab = summarize_collab_action_inbox(project_root, viewer_redacted=viewer_redacted) if state_dir is None else {
        "handshakes": [], "pending_relay_reservations": [], "ledger_alerts": [],
        "collaboration_summary": {"status": "ok", "active_handshake_count": 0, "needs_attention_handshake_count": 0,
                                  "fenced_writer_count": 0, "pending_relay_reservation_count": 0, "ledger_alert_count": 0},
    }
    inbox = {"schema": OWNER_INBOX_SCHEMA, **summary, "dispatch_reason": str(state.get("dispatch_reason") or ""),
             "help_requests": helps, "draft_lessons": _read_archive(sync_dir / "draft_lessons"),
             "communications": _read_archive(sync_dir / "communications"), "git_diff": diff, **collab}
    return project_action_inbox_for_viewer(inbox) if viewer_redacted else inbox
def _payload_sha256(intent_type: str, payload: dict) -> str:
    try:
        raw = json.dumps({"intent_type": intent_type, "payload": payload}, sort_keys=True,
                         separators=(",", ":"), ensure_ascii=False)
    except (TypeError, ValueError) as exc:
        raise OwnerIntentError("invalid_intent_envelope", status_code=400) from exc
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()
def _idempotent_result(state: dict, key: str, digest: str) -> dict | None:
    stored = state["processed_intents"].get(key)
    if stored is None:
        return None
    previous = stored.get("result") if isinstance(stored, dict) else None
    matched = isinstance(stored, dict) and stored.get("payload_sha256") == digest
    if not matched or not isinstance(previous, dict):
        raise OwnerIntentError("idempotency_payload_mismatch", status_code=409)
    return {**previous, "idempotent_replay": True}
def _open_help_item(state: dict, help_id: object) -> dict:
    matches = [item for item in state["help_requests"] if isinstance(help_id, str) and help_id.strip() and isinstance(item, dict) and item.get("help_id") == help_id]
    if not matches or matches[0].get("status") not in ("open", "resolved"):
        raise OwnerIntentError("help_request_not_found", status_code=404)
    if matches[0].get("status") == "resolved":
        raise OwnerIntentError("help_request_already_resolved", status_code=409)
    return matches[0]
def _resolution_answer(payload: dict) -> tuple[str, str]:
    selected = "" if payload.get("selected_option") is None else str(payload.get("selected_option")).strip()
    note = "" if payload.get("note") is None else str(payload.get("note")).strip()
    if selected == "" and note == "":
        raise OwnerIntentError("resolution_answer_required", status_code=400)
    return selected, note
def _communication_body(comm_id, work_ref, actor_id, help_id, selected, note, recorded_at) -> dict:
    return {"schema": COMM_RECORD_SCHEMA, "comm_id": comm_id, "work_ref": work_ref,
            "actor_id": actor_id, "help_id": help_id, "selected_option": selected, "note": note,
            "recorded_at": recorded_at, "source_channel": "paired_device_intent"}
def _lesson_body(lesson_id: str, item: dict, comm_id: str, summary: str, recorded_at: float) -> dict:
    return {"schema": DRAFT_LESSON_SCHEMA, "lesson_id": lesson_id, "status": "draft", "verified": False,
            "active": False, "requires_independent_evaluation": True, "source_help_id": item["help_id"],
            "source_comm_id": comm_id, "work_ref": item["work_ref"], "title": item["title"],
            "lesson_summary": summary, "recorded_at": recorded_at}
def _prepare_resolve(state: dict, payload: dict, actor_id: str, ts: float) -> dict:
    item = _open_help_item(state, payload.get("help_id"))
    selected, note = _resolution_answer(payload)
    comm_id = "com-" + secrets.token_hex(6)
    record = _communication_body(comm_id, str(item["work_ref"]), actor_id, str(item["help_id"]), selected, note, ts)
    files = [{"rel": Path("communications") / f"{comm_id}.json", "body": record}]
    lesson_id = None
    if bool(payload.get("crystallize_draft_lesson", False)):
        lesson_id = "lsn-" + secrets.token_hex(6)
        summary = str(payload.get("lesson_summary") or note or selected)
        lesson = _lesson_body(lesson_id, item, comm_id, summary, ts)
        files.append({"rel": Path("draft_lessons") / f"{lesson_id}.json", "body": lesson})
    item["status"] = "resolved"
    item["resolution"] = {"actor_id": actor_id, "selected_option": selected, "note": note, "communication_id": comm_id, "draft_lesson_id": lesson_id, "resolved_at": ts}
    return {"files": files, "comm_id": comm_id, "lesson_id": lesson_id}
def _prepare_dispatch(state: dict, payload: dict, actor_id: str, ts: float) -> dict:
    action = payload.get("action")
    if action not in ("pause", "resume"):
        raise OwnerIntentError("invalid_dispatch_action", status_code=400)
    reason = str(payload.get("reason") or "")
    state["paused"] = action == "pause"
    state["dispatch_reason"] = reason
    comm_id = "com-" + secrets.token_hex(6)
    record = _communication_body(comm_id, str(payload.get("work_ref") or ""), actor_id, None, str(action), reason, ts)
    record["action"] = action
    record["intent_type"] = "set_dispatch_control"
    rel = Path("communications") / f"{comm_id}.json"
    return {"files": [{"rel": rel, "body": record}], "comm_id": comm_id, "lesson_id": None}
def _route_intent(state: dict, intent_type: str, payload: dict, actor: str, ts: float) -> dict:
    if intent_type == "resolve_help_request":
        return _prepare_resolve(state, payload, actor, ts)
    if intent_type == "set_dispatch_control":
        return _prepare_dispatch(state, payload, actor, ts)
    raise OwnerIntentError("unknown_intent_type", status_code=400)
def _bounded_intents(processed: dict) -> dict:
    if len(processed) <= PROCESSED_INTENTS_CAP:
        return processed
    return dict(list(processed.items())[-PROCESSED_INTENTS_CAP:])

def _commit_intent(sync_dir, state, key, digest, outcome, expected_revision, intent_type, tasks) -> dict:
    for entry in outcome["files"]:
        _write_new_json(sync_dir / entry["rel"], entry["body"])
    new_rev = int(expected_revision) + 1
    state["inbox_revision"] = new_rev
    result = {"applied": True, "idempotent_replay": False, "intent_type": intent_type,
              "previous_revision": expected_revision, "inbox_revision": new_rev,
              "communication_id": outcome["comm_id"], "draft_lesson_id": outcome["lesson_id"],
              "dispatch_state": _dispatch_label(bool(state["paused"]), tasks)}
    state["processed_intents"][key] = {"payload_sha256": digest, "result": dict(result)}
    state["processed_intents"] = _bounded_intents(state["processed_intents"])
    _atomic_write_json(sync_dir / _INBOX_NAME, state)
    return result
def apply_owner_intent(project_root: Path, *, intent_type: str, idempotency_key: str, expected_revision: int, actor_id: str, payload: dict, active_task_count: int = 0, now_ts: float | None = None, state_dir: Path | None = None) -> dict:
    key = _required_text(idempotency_key, "invalid_intent_envelope")
    actor = _required_text(actor_id, "invalid_intent_envelope")
    _require_revision(expected_revision)
    if not isinstance(payload, dict):
        raise OwnerIntentError("invalid_intent_envelope", status_code=400)
    sync_dir = resolve_mobile_sync_dir(project_root, state_dir)
    with _state_lock(sync_dir):
        state = _load_state(sync_dir)
        digest = _payload_sha256(str(intent_type), payload)
        replay = _idempotent_result(state, key, digest)
        if replay is not None:
            return replay
        if expected_revision != state["inbox_revision"]:
            raise OwnerIntentError("inbox_revision_conflict", status_code=409)
        outcome = _route_intent(state, str(intent_type), payload, actor, _stamp(now_ts))
        committed = _commit_intent(sync_dir, state, key, digest, outcome, expected_revision, str(intent_type), active_task_count)
    if state_dir is None and resolve_git_common_dir(Path(project_root)) is not None:
        publish_project_cursor_event(
            Path(project_root), "owner_intent_applied",
            {"intent_type": str(intent_type), "dispatch_state": committed["dispatch_state"], "inbox_revision": committed["inbox_revision"]},
            state_revision=str(committed["inbox_revision"]),
        )
    return committed
