"""Layer 4: mobile executor outcome parsing and ACP telemetry validation."""
from __future__ import annotations
import json, re
from collections.abc import Mapping
from pathlib import Path
from synodx.orchestration.dispatch.acp_exec_bridge import parse_acp_envelope

def _fragment(part) -> str:
    return part if isinstance(part, str) else (
        part["text"] if isinstance(part, dict) and isinstance(part.get("text"), str) else "")
def _message_text(item: dict) -> str:
    body = item["message"] if isinstance(item.get("message"), dict) else item
    if body.get("role", item.get("role")) not in (None, "assistant"):
        return ""
    content = body.get("text", body.get("content"))
    if isinstance(content, list):
        return "".join(_fragment(part) for part in content).strip()
    return content.strip() if isinstance(content, str) else ""
def _jsonl_text(raw: str) -> str:
    found = ""
    for line in raw.splitlines():
        try:
            found = _message_text(json.loads(line)) or found
        except (json.JSONDecodeError, TypeError):
            continue
    return found
def _reply_text(executor: dict, output_file: Path, stdout: str) -> str:
    if executor.get("output_mode") == "output_file":
        try:
            filed = output_file.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError):
            filed = ""
        if filed:
            return filed
    text = _jsonl_text(stdout) if executor.get("output_mode") == "jsonl_last_text" else ""
    return text or stdout.strip()

_ACP_TOOL_COUNTERS = (
    'tool_calls_count', 'readonly_tool_calls', 'mutating_tool_calls',
    'denied_tool_calls', 'denied_mutating_tool_calls', 'denied_sensitive_read_calls',
)
_ACP_PATH_LISTS = ('denied_sensitive_paths', 'denied_outside_paths')
_STREAM_EVENT_TYPES = frozenset({
    'system', 'assistant', 'user', 'tool_use', 'tool_result', 'result',
})
_HEARTBEAT_LINE_RE = re.compile(r"^\s*\[acp-exec\]\s+active\s+elapsed=.*$")
_TRANSIENT_CAPACITY_RE = re.compile(
    r"(?:\b(?:http(?:/\d(?:\.\d)?)?|status(?:\s*code)?|error(?:\s*code)?|code)"
    r"\s*[:=#]?\s*429\b"
    r"|resource_exhausted|too many requests|rate limit exceeded)",
    re.IGNORECASE,
)


def _annotate_transient_capacity_fault(result: dict) -> dict:
    if (result.get("ok") is True or result.get("cancelled") is True
            or result.get("fault_kind") is not None
            or result.get("retryable") is False):
        return result
    texts = []
    stderr = result.get("stderr")
    if isinstance(stderr, str) and stderr:
        texts.append("\n".join(
            line for line in stderr.splitlines()
            if _HEARTBEAT_LINE_RE.match(line) is None
        ))
    for key in ("error_message", "reply_text"):
        value = result.get(key)
        if isinstance(value, str) and value:
            texts.append(value)
    if any(_TRANSIENT_CAPACITY_RE.search(text) for text in texts):
        result["fault_kind"] = "capacity_exhausted"
        result["retryable"] = True
    return result


def _try_json_dict(raw: str) -> dict | None:
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _parse_json_frames(stdout: str) -> list[dict]:
    stripped = (stdout or "").strip()
    if not stripped:
        return []
    try:
        whole = json.loads(stripped)
        if isinstance(whole, dict):
            return [whole]
        if isinstance(whole, list):
            return [item for item in whole if isinstance(item, dict)]
    except (json.JSONDecodeError, TypeError, ValueError):
        pass
    frames = []
    for line in stripped.splitlines():
        item = _try_json_dict(line.strip())
        if item is not None:
            frames.append(item)
    return frames


def _extract_observed_model(frames: list[dict]) -> str | None:
    for frame in reversed(frames):
        for key in ('observed_model_id', 'model_id', 'model'):
            val = frame.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        msg = frame.get('message')
        if isinstance(msg, Mapping):
            val = msg.get('model')
            if isinstance(val, str) and val.strip():
                return val.strip()
    return None


_STREAM_OK_STATUSES = frozenset({'OK', 'SUCCESS', 'COMPLETED', 'DONE'})


def _layer_has_stream_error(layer: Mapping) -> bool:
    if layer.get("is_error") is True:
        return True
    if "status" in layer and layer.get("status") is not None:
        raw_status = layer.get("status")
        if not isinstance(raw_status, str):
            return True
        stripped = raw_status.strip()
        if stripped and stripped.upper() not in _STREAM_OK_STATUSES:
            return True
    return False


def _frame_reply_text(frame: dict) -> str:
    for key in ('result', 'response', 'reply_text', 'output', 'text'):
        val = frame.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
        if key == 'result' and isinstance(val, Mapping):
            for nested_key in ('response', 'reply_text', 'output', 'text'):
                nested_val = val.get(nested_key)
                if isinstance(nested_val, str) and nested_val.strip():
                    return nested_val.strip()
    return _message_text(frame)


_STREAM_FAULT_TEXT_KEYS = ('error_message', 'message', 'detail', 'error')


def _extract_stream_terminal_fault(terminal: Mapping) -> dict:
    fault: dict = {}
    layers = [terminal]
    for key in ('result', 'error'):
        nested = terminal.get(key)
        if isinstance(nested, Mapping):
            layers.append(nested)
            for inner_key in ('result', 'error'):
                inner = nested.get(inner_key)
                if isinstance(inner, Mapping):
                    layers.append(inner)
    fragments: list[str] = []
    raw_codes: list[str] = []
    for layer in layers:
        kind = layer.get('fault_kind')
        if 'fault_kind' not in fault and isinstance(kind, str) and kind.strip():
            fault['fault_kind'] = kind.strip()
        error_code = layer.get('error_code')
        if isinstance(error_code, str):
            code = error_code.strip()
            if code and code != 'stream_json_error_result' and code not in raw_codes:
                raw_codes.append(code)
        retryable = layer.get('retryable')
        if 'retryable' not in fault and type(retryable) is bool:
            fault['retryable'] = retryable
        for key in _STREAM_FAULT_TEXT_KEYS:
            value = layer.get(key)
            if isinstance(value, str) and value.strip():
                text = value.strip()
                if text not in fragments:
                    fragments.append(text)
    if 'fault_kind' not in fault and raw_codes:
        fault['fault_kind'] = raw_codes[0]
    if fragments:
        fault['error_message'] = '\n'.join(fragments)
    else:
        reply = _frame_reply_text(dict(terminal))
        if reply:
            fault['error_message'] = reply
    return fault


def _is_stream_terminal_error(terminal: dict) -> bool:
    if _layer_has_stream_error(terminal):
        return True
    nested = terminal.get("result")
    if isinstance(nested, Mapping) and _layer_has_stream_error(nested):
        return True
    return False


def _stream_delta_fallback(frames: list[dict]) -> str:
    parts = []
    for frame in frames:
        su = frame.get("step_update")
        if (isinstance(su, Mapping)
                and su.get("state") == "ACTIVE"
                and isinstance(su.get("text_delta"), str)):
            parts.append(su["text_delta"])
    return "".join(parts).strip()


def _json_response_outcome(executor: dict, stdout: str, stderr: str,
                           code_rc: int, elapsed, excerpt: str,
                           watchdog: dict) -> dict:
    frames = _parse_json_frames(stdout)
    argv = executor.get("argv_template") or ()
    is_stream = (
        executor.get("output_mode") == "stream_json"
        or any(isinstance(part, str) and "stream-json" in part for part in argv)
        or any(frame.get("type") in _STREAM_EVENT_TYPES or "event" in frame
               for frame in frames)
    )
    observed = _extract_observed_model(frames)
    reply = ""
    err_code = None
    terminal_fault = None
    ok = False
    if is_stream:
        terminal = next(
            (frame for frame in reversed(frames)
             if frame.get("type") == "result" or frame.get("event") == "result"),
            None,
        )
        if terminal is None:
            err_code = "stream_json_missing_result" if (code_rc == 0 or frames) else f"exit_{code_rc}"
        elif _is_stream_terminal_error(terminal):
            err_code = "stream_json_error_result"
            reply = _frame_reply_text(terminal)
            terminal_fault = _extract_stream_terminal_fault(terminal)
        else:
            reply = _frame_reply_text(terminal)
            if not reply:
                for frame in reversed(frames):
                    text = _message_text(frame)
                    if text:
                        reply = text
                        break
            if not reply:
                reply = _stream_delta_fallback(frames)
            ok = code_rc == 0 and bool(reply)
            if not ok:
                err_code = "empty_reply" if code_rc == 0 else f"exit_{code_rc}"
    else:
        for frame in reversed(frames):
            text = _frame_reply_text(frame)
            if text:
                reply = text
                break
        ok = code_rc == 0 and bool(reply)
        if not ok:
            err_code = "empty_reply" if code_rc == 0 else f"exit_{code_rc}"
    result = {"process_spawned": True, "ok": ok, "cancelled": False,
              "reply_text": reply, "exit_code": code_rc, "error_code": err_code,
              "stdout": stdout, "stderr": stderr, "stderr_excerpt": excerpt,
              "duration_ms": elapsed, **watchdog}
    if observed is not None:
        result["observed_model_id"] = observed
    if terminal_fault:
        result.update(terminal_fault)
    return _annotate_transient_capacity_fault(result)


def _validate_acp_telemetry(envelope: Mapping, result: dict) -> str | None:
    required_keys = (
        "telemetry_complete", "post_tool_reply_present",
        *_ACP_TOOL_COUNTERS, *_ACP_PATH_LISTS,
    )
    if any(key not in envelope for key in required_keys):
        return "acp_telemetry_invalid"
    telemetry_complete = envelope.get("telemetry_complete")
    post_tool_reply_present = envelope.get("post_tool_reply_present")
    if type(telemetry_complete) is not bool or type(post_tool_reply_present) is not bool:
        return "acp_telemetry_invalid"
    if envelope.get("ok") is True and telemetry_complete is not True:
        return "acp_telemetry_incomplete"
    counters: dict[str, int] = {}
    for key in _ACP_TOOL_COUNTERS:
        val = envelope.get(key)
        if type(val) is not int or val < 0:
            return "acp_telemetry_invalid"
        counters[key] = val
    if counters["tool_calls_count"] < (
            counters["readonly_tool_calls"] + counters["mutating_tool_calls"]):
        return "acp_telemetry_invalid"
    if counters["denied_tool_calls"] < (
            counters["denied_mutating_tool_calls"]
            + counters["denied_sensitive_read_calls"]):
        return "acp_telemetry_invalid"
    path_lists: dict[str, list[str]] = {}
    for key in _ACP_PATH_LISTS:
        items = envelope.get(key)
        if (not isinstance(items, list) or len(items) > 32
                or any(not isinstance(item, str) for item in items)):
            return "acp_telemetry_invalid"
        path_lists[key] = list(items)
    result["telemetry_complete"] = telemetry_complete
    result["post_tool_reply_present"] = post_tool_reply_present
    result.update(counters)
    result.update(path_lists)
    result["tool_telemetry_source"] = "acp_client"
    return None


def _acp_envelope_outcome(stdout: str, stderr: str, code_rc: int, elapsed, excerpt: str, watchdog: dict) -> dict:
    envelope = parse_acp_envelope(stdout)
    if envelope is None:
        return {"process_spawned": True, "ok": False, "cancelled": False, "reply_text": "",
                "exit_code": code_rc, "error_code": "acp_envelope_invalid" if code_rc == 0 else f"exit_{code_rc}",
                "stdout": stdout, "stderr": stderr, "stderr_excerpt": excerpt, "duration_ms": elapsed, **watchdog}
    reply = envelope.get("reply_text") if isinstance(envelope.get("reply_text"), str) else ""
    env_ok = envelope.get("ok") is True and code_rc == 0 and bool(reply.strip())
    err_code = None if env_ok else (
        envelope.get("error_code") if isinstance(envelope.get("error_code"), str) and envelope.get("error_code")
        else ("empty_reply" if code_rc == 0 else f"exit_{code_rc}")
    )
    tail = envelope.get("stderr_tail")
    merged_stderr = stderr
    if isinstance(tail, str) and tail.strip() and tail.strip() not in (stderr or ""):
        merged_stderr = f"{stderr}\n{tail}" if stderr else tail
    final_excerpt = excerpt or (tail[-600:] if isinstance(tail, str) and tail else "")
    result = {"process_spawned": True, "ok": env_ok, "cancelled": False, "reply_text": reply.strip(),
              "exit_code": code_rc, "error_code": err_code, "stdout": stdout, "stderr": merged_stderr,
              "stderr_excerpt": final_excerpt, "duration_ms": elapsed, **watchdog}
    for key in ("observed_model_id", "observed_effort", "fault_kind", "retryable", "stop_reason"):
        if envelope.get(key) is not None:
            result[key] = envelope[key]
    error_message = envelope.get("error_message")
    if isinstance(error_message, str) and error_message.strip():
        result["error_message"] = error_message
    telemetry_err = _validate_acp_telemetry(envelope, result)
    if telemetry_err is not None:
        result["ok"] = False
        result["error_code"] = telemetry_err
    return result
def _outcome(reason, rc, stdout, stderr, elapsed, killed_tree, proven, stall_reason,
             liveness_mode, was_active, last_age, executor, output_file) -> dict:
    excerpt = (stderr or "")[-600:]
    watchdog = {"killed_tree": bool(killed_tree), "qualified_stop_proven": bool(proven), "stall_reason": stall_reason, "liveness_mode": liveness_mode, "was_active_at_timeout": bool(was_active), "last_activity_age_sec": last_age}
    if reason in ("cancelled", "timeout", "idle"):
        code = {"cancelled": "cancelled_by_user", "timeout": "executor_timeout", "idle": "executor_idle_timeout"}[reason]
        res = {"process_spawned": True, "ok": False, "cancelled": reason == "cancelled",
               "reply_text": "", "exit_code": -1,
               "error_code": code, "stdout": stdout, "stderr": stderr,
               "stderr_excerpt": excerpt, "duration_ms": elapsed, **watchdog}
        if reason in ("timeout", "idle"):
            res["fault_kind"] = code
            res["retryable"] = True
        return res
    code_rc = rc if isinstance(rc, int) else -1
    if executor.get("output_mode") == "acp_envelope":
        return _acp_envelope_outcome(stdout, stderr, code_rc, elapsed, excerpt, watchdog)
    if executor.get("output_mode") in ("json_response", "stream_json"):
        return _json_response_outcome(executor, stdout, stderr, code_rc, elapsed, excerpt, watchdog)
    reply = _reply_text(executor, output_file, stdout)
    ok = code_rc == 0 and bool(reply)
    error = None if ok else ("empty_reply" if code_rc == 0 else f"exit_{code_rc}")
    return _annotate_transient_capacity_fault(
        {"process_spawned": True, "ok": ok, "cancelled": False, "reply_text": reply,
         "exit_code": code_rc, "error_code": error,
         "stdout": stdout, "stderr": stderr, "stderr_excerpt": excerpt, "duration_ms": elapsed, **watchdog})
def _positive(value) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return None if isinstance(value, bool) or number <= 0 else number
