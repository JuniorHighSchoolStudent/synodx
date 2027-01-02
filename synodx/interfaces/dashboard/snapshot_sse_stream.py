"""Extracted submodule ``snapshot_sse_stream`` from ``dashboard_snapshot_service.py``."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from synodx.interfaces.dashboard.dashboard_viewer_redaction import (
    redact_snapshot_for_viewer,
    redact_sse_envelope_for_viewer,
)
from synodx.storage.analytics.dispatch_analytics import resolve_dispatch_telemetry_path
from synodx.storage.ledgers.event_stream_cursor import format_sse_frame
from synodx.runtime.paths import resolve_project_runtime_dir

from synodx.interfaces.dashboard.snapshot_projection_helpers import _digest, _resolve_handler_role


def write_cached_snapshot(handler, query, selector):
    snap = handler._snapshot(query.get('doc_audit') == ['1'], selector)
    if _resolve_handler_role(handler) == 'viewer':
        snap = redact_snapshot_for_viewer(snap)
        snap.pop('snapshot_revision_digest', None)
        snap['snapshot_revision_digest'] = _digest(snap)
    etag = '"' + snap['snapshot_revision_digest'] + '"'
    if handler.headers.get('If-None-Match') == etag:
        handler.send_response(304)
        handler.send_header('ETag', etag)
        handler.send_header('Content-Length', '0')
        handler.send_header('Connection', 'close')
        handler.end_headers()
        return
    handler._send(200, snap, extra=(('ETag', etag),))


def _cursor_requested(handler, query, once):
    if handler.headers.get('Last-Event-ID') is not None:
        return True
    return 'since_cursor' in query or query.get('cursor') == ['1'] or not once


def _resume_id(handler, query):
    header = handler.headers.get('Last-Event-ID')
    since = query.get('since_cursor', [None])[0]
    cursor = query.get('cursor', [None])[0]
    return header or since or (cursor if cursor and cursor != '1' else None)


def _emit_sse(handler, payload):
    handler.wfile.write(payload)
    handler.wfile.flush()


def write_legacy_events(handler, selector):
    snap = handler._snapshot(selector=selector)
    if _resolve_handler_role(handler) == 'viewer':
        snap = redact_snapshot_for_viewer(snap)
    data = json.dumps(snap, ensure_ascii=False, separators=(',', ':'))
    cursor = handler.server.coop_state['cursor_buffer'].latest_cursor()
    handler.send_response(200)
    handler.send_header('Content-Type', 'text/event-stream; charset=utf-8')
    handler.send_header('Cache-Control', 'no-cache')
    handler.send_header('X-Synodx-Event-Cursor', cursor)
    handler.end_headers()
    _emit_sse(handler, ('event: snapshot\ndata: ' + data + '\n\n').encode('utf-8'))


def _open_sse(handler):
    cursor = handler.server.coop_state['cursor_buffer'].latest_cursor()
    handler.send_response(200)
    handler.send_header('Content-Type', 'text/event-stream; charset=utf-8')
    handler.send_header('Cache-Control', 'no-cache')
    handler.send_header('X-Synodx-Event-Cursor', cursor)
    handler.end_headers()


def _write_resume(handler, resume, snap, *, viewer=False):
    latest = handler.server.coop_state['cursor_buffer'].latest_cursor()
    mode = resume['mode']
    if mode == 'delta_replay':
        for env in resume['events']:
            event = redact_sse_envelope_for_viewer(env) if viewer else env
            handler.wfile.write(format_sse_frame(
                'delta', event, cursor_id=event['cursor_id']))
        return
    if viewer and not snap.get('redacted'):
        snap = redact_snapshot_for_viewer(snap)
    if mode == 'resync_required':
        payload = {'reason': resume['reason'], 'snapshot': snap}
        handler.wfile.write(format_sse_frame('resync_required', payload, cursor_id=latest))
        return
    if mode == 'initial_snapshot':
        handler.wfile.write(format_sse_frame('snapshot', snap, cursor_id=latest))
        return
    handler.wfile.write(format_sse_frame('caught_up', {'cursor_id': latest}, cursor_id=latest))


def _dashboard_state(handler):
    server = getattr(handler, "server", None)
    state = getattr(server, "coop_state", None)
    if not isinstance(state, dict):
        state = getattr(server, "state", None)
    return state if isinstance(state, dict) else {}


def _plan_ledger_path(root: Path) -> Path:
    primary = resolve_project_runtime_dir(root) / "plan-cross-review-ledger.json"
    fallback = Path(root) / ".synodx" / "plan-cross-review-ledger.json"
    if primary.is_file():
        return primary
    if fallback.is_file():
        return fallback
    return primary


def _fingerprint_paths(root: Path) -> list[tuple[Path, Path]]:
    root_path = Path(root)
    try:
        root_real = root_path.resolve(strict=True)
    except (OSError, RuntimeError):
        root_real = root_path.absolute()
    runtime = resolve_project_runtime_dir(root_path)
    try:
        runtime_real = runtime.resolve()
    except (OSError, RuntimeError):
        runtime_real = runtime.absolute()
    ledger_path = _plan_ledger_path(root_path)
    ledger_boundary = (
        runtime_real
        if _resolved_within(ledger_path, runtime_real)
        else root_real
    )
    try:
        ledger_parent = ledger_path.parent.resolve()
    except (OSError, RuntimeError):
        ledger_parent = ledger_path.parent.absolute()
    entries = [
        (resolve_dispatch_telemetry_path(root_path), runtime_real),
        (ledger_path, ledger_boundary),
        (ledger_parent / "plan-approval-receipt.json", ledger_boundary),
        (runtime / "plan-approval-receipt.json", runtime_real),
        (runtime / "handshakes" / "events-meta.json", runtime_real),
    ]
    for sub in ("feature-lifecycle", "stage-budgets"):
        sub_dir = runtime / sub
        try:
            items = sorted(sub_dir.glob("*.json")) if sub_dir.is_dir() else []
        except OSError:
            items = []
        for item in items:
            entries.append((item, runtime_real))
    requests_dir = root_path / "coordination" / "requests"
    try:
        children = sorted(requests_dir.glob("*")) if requests_dir.is_dir() else []
    except OSError:
        children = []
    for child in children:
        try:
            if not child.is_dir():
                continue
        except OSError:
            continue
        if not _resolved_within(child, root_real):
            continue
        entries.append((child / "plan-review-ledger.json", root_real))
        entries.append((child / "plan-approval-receipt.json", root_real))
    return entries


def _resolved_within(path: Path, boundary: Path) -> bool:
    try:
        return path.resolve().is_relative_to(boundary)
    except (OSError, RuntimeError, ValueError):
        return False


def _fingerprint_row(boundary_real: Path, path: Path):
    try:
        resolved = path.resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    try:
        if not resolved.is_relative_to(boundary_real) or not resolved.is_file():
            return None
        stat = resolved.stat()
        relative = resolved.relative_to(boundary_real).as_posix()
        return (relative, int(stat.st_mtime_ns), int(stat.st_size))
    except (OSError, ValueError):
        return None


def _telemetry_and_plan_fingerprint(root: Path) -> str:
    root_path = Path(root)
    rows = {}
    for path, boundary in _fingerprint_paths(root_path):
        row = _fingerprint_row(boundary, path)
        if row is not None:
            rows[row[0]] = row
    digest = hashlib.sha256()
    for key in sorted(rows):
        relative, mtime_ns, size = rows[key]
        digest.update(
            f"{relative}\0{mtime_ns}\0{size}\n".encode("utf-8"))
    return digest.hexdigest()


def _sse_poll_interval(handler) -> float:
    options = _dashboard_state(handler).get("snapshot_options")
    raw = options.get("telemetry_poll_sec", 1.5) if isinstance(options, dict) else 1.5
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return 1.5
    if value != value:
        return 1.5
    return max(0.1, min(2.0, value))


def _stream_target(handler, selector) -> tuple[Path, str]:
    resolve = getattr(handler, "_resolve_target", None)
    if callable(resolve):
        try:
            root, entry, _cfg, _opts = resolve(selector)
        except (OSError, ValueError, KeyError, TypeError):
            root, entry = None, None
        if root is not None:
            entry = entry if isinstance(entry, dict) else {}
            project_id = str(entry.get("project_id") or Path(root).name)
            return Path(root), project_id
    state = _dashboard_state(handler)
    raw_root = state.get("root")
    root = Path(raw_root) if raw_root else Path(".")
    return root, root.name


def _pump_cursor(handler, seq, *, viewer=False, root=None, project_id=None):
    coop_state = handler.server.coop_state
    buf = coop_state['cursor_buffer']
    p_stream = coop_state.get('persistent_event_stream')
    p_seq = p_stream.latest_seq if p_stream is not None else 0
    poll_sec = _sse_poll_interval(handler)
    if root is None:
        root_path, default_id = _stream_target(handler, None)
    else:
        root_path = Path(root)
        default_id = root_path.name
    project_id = str(project_id) if project_id else default_id
    last_fp = _telemetry_and_plan_fingerprint(root_path)
    try:
        while True:
            events = buf.wait_for_after(seq, timeout=poll_sec)
            if not events and p_stream is not None:
                ext_events = p_stream.wait_for_after(p_seq, timeout=0.0)
                for ext in ext_events:
                    p_seq = ext['seq']
                    events.append(buf.append_event(
                        ext['event_type'], ext['payload'],
                        state_revision=ext.get('state_revision', ''),
                    ))
            elif p_stream is not None:
                p_seq = p_stream.latest_seq
            for env in events:
                event = redact_sse_envelope_for_viewer(env) if viewer else env
                handler.wfile.write(format_sse_frame(
                    'delta', event, cursor_id=event['cursor_id']))
                seq = env['seq']
            new_fp = _telemetry_and_plan_fingerprint(root_path)
            if new_fp != last_fp:
                payload = {
                    "event_type": "telemetry_updated",
                    "project_id": project_id,
                    "revision": new_fp[:16],
                }
                handler.wfile.write(format_sse_frame('delta', payload))
                last_fp = new_fp
            elif not events:
                handler.wfile.write(b': heartbeat\n\n')
            handler.wfile.flush()
    except OSError:
        return


def send_event_stream(handler, query, selector):
    once = query.get('once') == ['1']
    if not _cursor_requested(handler, query, once):
        write_legacy_events(handler, selector)
        return
    viewer = _resolve_handler_role(handler) == 'viewer'
    snap = handler._snapshot(selector=selector)
    if viewer:
        snap = redact_snapshot_for_viewer(snap)
    buf = handler.server.coop_state['cursor_buffer']
    resume = buf.resume_from_cursor(_resume_id(handler, query))
    _open_sse(handler)
    _write_resume(handler, resume, snap, viewer=viewer)
    handler.wfile.flush()
    if not once:
        root, project_id = _stream_target(handler, selector)
        _pump_cursor(handler, int(str(resume['latest_cursor']).rsplit(':', 1)[1]),
                     viewer=viewer, root=root, project_id=project_id)
