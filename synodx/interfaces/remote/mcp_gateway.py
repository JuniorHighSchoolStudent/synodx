"""Long-lived stdio framing and bounded admission for version-pinned MCP requests."""
from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
from threading import BoundedSemaphore, Lock

from synodx.interfaces.remote.mcp_release import ReleaseError, checked_path, pin_release, release_home
from synodx.interfaces.remote.mcp_stdio_server import (
    _is_parse_error, read_jsonrpc_message, write_jsonrpc_message,
)
from synodx.interfaces.remote.mcp_worker import invoke


def _failure(req_id, error, pin=None):
    data = {"code": getattr(error, "code", "mcp_request_failed")}
    if pin:
        data.update(release_id=pin["release_id"], generation=pin["generation"])
    return {"jsonrpc": "2.0", "id": req_id, "error": {
        "code": -32603, "message": "MCP request failed; execution may have occurred", "data": data}}


def _execute(home, pin, message, paths):
    key = message.get("id") if isinstance(message, dict) else None
    try:
        snapshot = checked_path(home, pin["release_id"])
        reply = invoke(snapshot, {"message": message, "paths": paths})
        if (reply.get("jsonrpc") != "2.0" or "id" not in reply or reply["id"] != key
                or type(reply["id"]) is not type(key) or ("result" in reply) == ("error" in reply)):
            raise ReleaseError("mcp_worker_invalid_reply")
        if "result" in reply and message.get("method") != "initialize":
            reply["result"].setdefault("_meta", {})["synodx"] = {
                "release_id": pin["release_id"], "generation": pin["generation"],
                "gateway_pid": os.getpid(),
            }
        return reply
    except Exception as exc:
        return _failure(key, exc, pin)


def serve_gateway(project_root, *, global_config_path=None, project_config_path=None):
    """Pin at frame admission, never at worker start or completion."""
    reader, writer = sys.stdin.buffer, sys.stdout.buffer
    home = release_home()
    paths = {"project_root": str(Path(project_root).absolute()),
             "global_config_path": str(Path(global_config_path).absolute()) if global_config_path else None,
             "project_config_path": str(Path(project_config_path).absolute()) if project_config_path else None}
    capacity = BoundedSemaphore(4)
    output = Lock()
    started = False

    def emit(reply, framing):
        with output:
            write_jsonrpc_message(writer, reply, framing=framing)

    def run(request, framing, version):
        try:
            emit(_execute(home, version, request, paths), framing)
        finally:
            capacity.release()

    with ThreadPoolExecutor(max_workers=4, thread_name_prefix="mcp") as workers:
        while True:
            request, framing = read_jsonrpc_message(reader)
            if request is None:
                return 0
            if _is_parse_error(request):
                emit(request, framing)
                continue
            if isinstance(request, dict) and "id" not in request:
                continue
            capacity.acquire()
            try:
                pin = pin_release(home, bootstrap=not started)
                started = True
            except Exception as exc:
                capacity.release()
                emit(_failure(request.get("id") if isinstance(request, dict) else None, exc), framing)
                continue
            if isinstance(request, dict) and request.get("method") == "initialize":
                run(request, framing, pin)
            else:
                workers.submit(run, request, framing, pin)
