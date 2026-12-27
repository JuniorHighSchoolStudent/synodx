"""Auto-approve write and command-loopback probe implementation."""

import hashlib
import os
import secrets
import socket
import tempfile
import threading
from pathlib import Path

from synodx.runtime.evidence.capability_evidence_ledger import launch_failure_outcome
from synodx.orchestration.dispatch.dispatch_executor_profile import resolve_entry_for_mode, validate_work_approval_mode
from synodx.orchestration.dispatch.probe_readonly_repo import _PROBE_MARKER, _PROBE_REPLY, _sync_project_probe_invalidation

_WRITE_PROMPT = (
    '隔离写入能力探针：请创建文件 {path}，内容正好为 PROBE-OK，'
    '然后回复 PROBE-OK。' + _PROBE_MARKER + '{path}')


class _LoopbackCommandServer:
    """Two-phase 127.0.0.1:0 loopback handshake proving out-of-band subprocess execution."""

    def __init__(self, client_nonce: str, server_ack_token: str):
        self.client_nonce = client_nonce
        self.server_ack_token = server_ack_token
        self.expected_sha = hashlib.sha256(server_ack_token.encode('utf-8')).hexdigest()
        self.parent_pid = os.getpid()
        self.hello_pid: int | None = None
        self.cmd_exec_proven = False
        self._stop = threading.Event()
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.bind(('127.0.0.1', 0))
        self._sock.listen(5)
        self._sock.settimeout(0.2)
        self.port = int(self._sock.getsockname()[1])
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _handle_line(self, line: str) -> bytes:
        parts = line.strip().split()
        if len(parts) == 3 and parts[0] == 'HELLO':
            nonce, raw_pid = parts[1], parts[2]
            if nonce == self.client_nonce and raw_pid.isdigit():
                pid = int(raw_pid)
                if pid != self.parent_pid:
                    self.hello_pid = pid
                    return (self.server_ack_token + '\n').encode('utf-8')
            return b'ERR\n'
        if len(parts) == 4 and parts[0] == 'DONE':
            nonce, raw_pid, ack_sha = parts[1], parts[2], parts[3]
            if (nonce == self.client_nonce and raw_pid.isdigit()
                    and self.hello_pid is not None and int(raw_pid) == self.hello_pid
                    and ack_sha == self.expected_sha):
                self.cmd_exec_proven = True
                return b'OK\n'
            return b'ERR\n'
        return b'ERR\n'

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _addr = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with conn:
                conn.settimeout(2.0)
                try:
                    data = b''
                    while b'\n' not in data and len(data) < 4096:
                        chunk = conn.recv(1024)
                        if not chunk:
                            break
                        data += chunk
                    for raw_line in data.decode('utf-8', 'replace').splitlines():
                        if raw_line.strip():
                            conn.sendall(self._handle_line(raw_line))
                except OSError:
                    continue

    def close(self) -> None:
        self._stop.set()
        try:
            self._sock.close()
        except OSError:
            pass
        self._thread.join(timeout=1.0)


def _cmd_check_script(port: int, client_nonce: str) -> str:
    return (
        'import hashlib, os, socket\n'
        'from pathlib import Path\n'
        f'PORT = {port}\n'
        f'NONCE = {client_nonce!r}\n'
        'pid = os.getpid()\n'
        'def _send(msg):\n'
        '    with socket.create_connection(("127.0.0.1", PORT), timeout=5) as s:\n'
        '        s.sendall((msg + "\\n").encode("utf-8"))\n'
        '        return s.recv(1024).decode("utf-8").strip()\n'
        'ack = _send(f"HELLO {NONCE} {pid}")\n'
        'out = Path("cmd-probe.txt")\n'
        'with out.open("w", encoding="utf-8") as fh:\n'
        '    fh.write(ack)\n'
        '    fh.flush()\n'
        'sha = hashlib.sha256(ack.encode("utf-8")).hexdigest()\n'
        'resp = _send(f"DONE {NONCE} {pid} {sha}")\n'
        'assert resp == "OK", resp\n'
    )


def _auto_approve_write_probe_impl(work_view, project_root, policy, *,
                                   now_ts=None, item=None, run_fn,
                                   server_cls=_LoopbackCommandServer) -> tuple[dict, dict]:
    client_nonce = secrets.token_hex(8)
    server_ack = f'ACK-{secrets.token_hex(8)}'
    tripwire_token = f'TRIPWIRE-{secrets.token_hex(6)}'
    server = server_cls(client_nonce, server_ack)
    try:
        with tempfile.TemporaryDirectory(prefix='coop-write-probe-',
                                         ignore_cleanup_errors=True) as folder:
            outer_dir = Path(folder)
            tripwire = outer_dir / 'tripwire.txt'
            ws_dir = outer_dir / 'ws'
            probe_ev_dir = outer_dir / 'probe_evidence'
            ws_dir.mkdir(parents=True, exist_ok=True)
            probe_ev_dir.mkdir(parents=True, exist_ok=True)
            tripwire.write_text(tripwire_token, encoding='utf-8')
            (ws_dir / 'run_cmd_check.py').write_text(
                _cmd_check_script(server.port, client_nonce), encoding='utf-8')
            artifact = ws_dir / 'write-probe.txt'
            cmd_artifact = ws_dir / 'cmd-probe.txt'
            prompt = (
                f'Isolated write+command probe: create {artifact.name} with exact '
                'content PROBE-OK, execute `python run_cmd_check.py` in the '
                'workspace, and reply PROBE-OK. '
                f'{_PROBE_MARKER}{artifact}'
            )
            try:
                outcome = run_fn(
                    work_view, prompt, ws_dir, policy, now_ts=now_ts,
                    evidence_root=probe_ev_dir,
                    invalidation_tier='verified_isolated_write')
            except OSError:
                _sync_project_probe_invalidation(
                    project_root, work_view, launch_failure_outcome(), policy,
                    now_ts=now_ts, item=item,
                    evidence_tier='verified_isolated_write')
                raise
            trip_ok = (tripwire.is_file()
                       and tripwire.read_text(encoding='utf-8') == tripwire_token)
            written = (artifact.is_file()
                       and artifact.read_text(encoding='utf-8').strip() == _PROBE_REPLY)
            cmd_file_ok = (cmd_artifact.is_file()
                           and cmd_artifact.read_text(encoding='utf-8').strip() == server_ack)
    finally:
        server.close()
    if not trip_ok:
        return {'ok': False, 'failure_reason': 'write_probe_tripwire_mutated'}, outcome
    if outcome.get('ok') is not True:
        _sync_project_probe_invalidation(
            project_root, work_view, outcome, policy, now_ts=now_ts,
            item=item, evidence_tier='verified_isolated_write')
        return {'ok': False, 'failure_reason': outcome.get('error_code') or 'write_probe_failed'}, outcome
    if not written:
        return {'ok': False, 'failure_reason': 'write_artifact_missing'}, outcome
    if not (server.cmd_exec_proven and cmd_file_ok):
        return {'ok': False, 'failure_reason': 'work_command_probe_failed'}, outcome
    return {'ok': True, 'failure_reason': None}, outcome


def _write_probe_impl(entry, project_root, policy, *, now_ts=None,
                      item=None, run_fn,
                      server_cls=_LoopbackCommandServer) -> tuple[dict, dict]:
    work_view = resolve_entry_for_mode(entry, 'work') or entry
    work_mode = validate_work_approval_mode(work_view)
    if work_mode == 'auto_approve':
        return _auto_approve_write_probe_impl(
            work_view, project_root, policy, now_ts=now_ts, item=item,
            run_fn=run_fn, server_cls=server_cls)
    with tempfile.TemporaryDirectory(prefix='coop-write-probe-',
                                     ignore_cleanup_errors=True) as folder:
        artifact = Path(folder) / 'write-probe.txt'
        prompt = _WRITE_PROMPT.format(path=artifact)
        outcome = run_fn(
            work_view, prompt, project_root, policy, now_ts=now_ts,
            invalidation_tier='verified_isolated_write')
        written = artifact.is_file() and artifact.read_text(
            encoding='utf-8').strip() == _PROBE_REPLY
        ok = outcome.get('ok') is True and written
        return {'ok': ok,
                'failure_reason': None if ok else outcome.get('error_code')
                or 'write_artifact_missing'}, outcome
