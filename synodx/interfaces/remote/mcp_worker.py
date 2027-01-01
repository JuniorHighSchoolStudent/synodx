"""One private process per accepted request. Only its parent owns the client stream."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

from synodx.interfaces.remote.mcp_release import ReleaseError

TRANSPORT_ABI = 1
STORAGE_ABI = 1

_BOOT = """
import os, sys
sys.path.insert(0, sys.argv[1])
response_fd = os.dup(1)
os.dup2(2, 1)
from synodx.interfaces.remote.mcp_worker import serve_one
serve_one(response_fd)
"""


def invoke(snapshot, payload, *, timeout=None):
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    env.pop("PYTHONPATH", None)
    try:
        # Exercise the same working directory used by detached plan/feature workers before activation.
        cwd = snapshot if payload.get("preflight") else Path(sys.executable).parent
        proc = subprocess.run(
            [sys.executable, "-I", "-B", "-c", _BOOT, str(snapshot)],
            input=json.dumps(payload, ensure_ascii=True, allow_nan=False).encode("ascii"),
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, cwd=cwd, env=env,
            timeout=timeout, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode:
            raise ReleaseError("mcp_worker_failed")
        envelope = json.loads(proc.stdout)
        if not isinstance(envelope, dict) or envelope.get("transport_abi") != TRANSPORT_ABI:
            raise ReleaseError("mcp_transport_incompatible")
        value = envelope["value"]
        if not isinstance(value, dict):
            raise ReleaseError("mcp_worker_invalid_reply")
        return value
    except subprocess.TimeoutExpired as exc:
        raise ReleaseError("mcp_preflight_timeout") from exc
    except ReleaseError:
        raise
    except NotADirectoryError as exc:
        raise ReleaseError("mcp_worker_cwd_unavailable") from exc
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ReleaseError("mcp_worker_invalid_reply") from exc


def _discovery(handle):
    from synodx.interfaces.remote.mcp_stdio_server import METHOD_NOT_FOUND

    surface = {"transport_abi": TRANSPORT_ABI, "storage_abi": STORAGE_ABI}
    optional = ("resources/templates/list", "prompts/list")
    for method in ("initialize", "tools/list", "resources/list", *optional):
        reply = handle({"jsonrpc": "2.0", "id": 1, "method": method}, project_root=Path.cwd())
        if method in optional and reply.get("error", {}).get("code") == METHOD_NOT_FOUND:
            surface[method] = {"unsupported": True}
            continue
        result = reply.get("result")
        if not isinstance(result, dict) or "nextCursor" in result or "error" in reply:
            raise ReleaseError("mcp_discovery_failed")
        surface[method] = result
    if not (surface["initialize"]["protocolVersion"] and surface["initialize"]["serverInfo"]["name"]
            and surface["tools/list"]["tools"] and surface["resources/list"]["resources"]):
        raise ReleaseError("mcp_discovery_failed")
    return surface


def serve_one(fd):
    from synodx.interfaces.remote.mcp_stdio_server import handle_mcp_request

    payload = json.load(sys.stdin.buffer)
    if payload.get("preflight"):
        value = _discovery(handle_mcp_request)
    else:
        options = {key: Path(path) if path else None for key, path in payload["paths"].items()}
        value = handle_mcp_request(payload["message"], **options)
    result = {"transport_abi": TRANSPORT_ABI, "value": value}
    with os.fdopen(fd, "wb") as out:
        out.write(json.dumps(result, ensure_ascii=True, allow_nan=False).encode("ascii"))
