"""Layer 4: mobile executor outcome parsing and ACP telemetry validation."""
from __future__ import annotations
import importlib, json, re
from collections.abc import Mapping
from pathlib import Path
from synodx.orchestration.dispatch.acp_exec_bridge import parse_acp_envelope
from synodx.runtime.evidence.provider_errors import attach_failure, terminal_error, envelope_error
_ei = importlib.import_module("synodx.runtime.evidence.evidence_invalidation")
if not hasattr(_ei, "_json_has_retry_hint"):
    _ei = importlib.reload(_ei)
(_BAD_CODE_SLUG_RE, _HTTP_STATUS_PATTERNS, _PLAIN_429_RE, _QUOTA_TEXT_TOKENS, _RETRYABLE_429_HINT_RE, _RETRYABLE_FAULT_EXEMPTIONS, _collapse_json_blocks, _filter_stdout_json_lines, _has_cross_stream_json_429, _has_unambiguous_non_429_fault, _is_bad_json_field, _is_json_hist_frame, _is_non_retryable_429_quota, _is_sanitized_noise_line, _json_error_layers, _json_has_retry_hint, _sanitize_stderr_for_matching, _stderr_pattern_matched, _stream_terminal_state, is_hard_global_fault_reason, is_quota_or_billing_fault_reason) = (getattr(_ei, k) for k in ("_BAD_CODE_SLUG_RE", "_HTTP_STATUS_PATTERNS", "_PLAIN_429_RE", "_QUOTA_TEXT_TOKENS", "_RETRYABLE_429_HINT_RE", "_RETRYABLE_FAULT_EXEMPTIONS", "_collapse_json_blocks", "_filter_stdout_json_lines", "_has_cross_stream_json_429", "_has_unambiguous_non_429_fault", "_is_bad_json_field", "_is_json_hist_frame", "_is_non_retryable_429_quota", "_is_sanitized_noise_line", "_json_error_layers", "_json_has_retry_hint", "_sanitize_stderr_for_matching", "_stderr_pattern_matched", "_stream_terminal_state", "is_hard_global_fault_reason", "is_quota_or_billing_fault_reason"))

def _fragment(part) -> str:
    return part if isinstance(part, str) else (part["text"] if isinstance(part, dict) and isinstance(part.get("text"), str) else "")
def _message_text(item: dict) -> str:
    if any(str(item.get(k) or "").strip().lower() in ("tool_result", "tool_use", "user", "system") for k in ("type", "event")):
        return ""
    body = item["message"] if isinstance(item.get("message"), dict) else item
    if body.get("role", item.get("role")) not in (None, "assistant"):
        return ""
    content = body.get("text", body.get("content"))
    return "".join(_fragment(p) for p in content).strip() if isinstance(content, list) else (content.strip() if isinstance(content, str) else "")
def _jsonl_text(raw: str) -> str:
    found = ""
    for line in raw.splitlines():
        if (it := _try_json_dict(line.strip())) is not None and not any(str(it.get(k) or "").strip().lower() in ("tool_result", "tool_use", "user", "system") for k in ("type", "event")):
            found = _frame_reply_text(it) or found
    return found
def _filed_text(executor: dict, output_file: Path) -> str:
    try:
        return output_file.read_text(encoding="utf-8").strip() if executor.get("output_mode") == "output_file" else ""
    except (OSError, UnicodeError):
        return ""
def _reply_text(executor: dict, output_file: Path, stdout: str) -> str:
    if (filed := _filed_text(executor, output_file)):
        return filed
    if executor.get("output_mode") == "jsonl_last_text":
        return _jsonl_text(stdout) or "\n".join(l for l in stdout.splitlines() if _try_json_dict(l.strip()) is None).strip()
    return stdout.strip()
_ACP_TOOL_COUNTERS = ('tool_calls_count', 'readonly_tool_calls', 'mutating_tool_calls', 'denied_tool_calls', 'denied_mutating_tool_calls', 'denied_sensitive_read_calls')
_ACP_PATH_LISTS, _STREAM_EVENT_TYPES = ('denied_sensitive_paths', 'denied_outside_paths'), frozenset({'system', 'assistant', 'user', 'tool_use', 'tool_result', 'result'})
_HEARTBEAT_LINE_RE, _TRANSIENT_CAPACITY_RE = re.compile(r"^\s*\[acp-exec\]\s+active\s+elapsed=.*$"), _PLAIN_429_RE
def _annotate_transient_capacity_fault(result: dict) -> dict:
    if result.get("ok") is True or result.get("cancelled") is True or result.get("exit_code") == 3 or result.get("retryable") is False:
        return result
    if (fk := result.get("fault_kind")) is not None:
        io_txt = _sanitize_stderr_for_matching("\n".join(s for s in (str(result.get("stdout") or ""), str(result.get("stderr") or "")) if s))
        if str(fk).strip().lower() in ("quota_exceeded", "quota exceeded") and _RETRYABLE_429_HINT_RE.search(io_txt) and not _is_non_retryable_429_quota(f"{result.get('error_message') or ''}\n{io_txt}") and ("429" in io_txt or _PLAIN_429_RE.search(io_txt)):
            result["fault_kind"], result["retryable"] = "capacity_exhausted", True
        return result
    if _has_cross_stream_json_429(result.get("stdout"), result.get("stderr")):
        result["fault_kind"], result["retryable"] = "capacity_exhausted", True
        return result
    if {"other_error", "429_quota"} & {_stream_terminal_state(result.get("stdout")), _stream_terminal_state(result.get("stderr"))}:
        return result
    texts = [f for key in ("stderr", "error_message", "reply_text") if isinstance(raw := result.get(key), str) and raw and (f := _sanitize_stderr_for_matching(_filter_stdout_json_lines(raw))).strip()]
    if any(_TRANSIENT_CAPACITY_RE.search(t) for t in texts) and (
            result.get("retryable") is True or not any(_is_non_retryable_429_quota(t) for t in texts)):
        result["fault_kind"], result["retryable"] = "capacity_exhausted", True
    return result
def _try_json_dict(raw: str) -> dict | None:
    try:
        return parsed if isinstance(parsed := json.loads(raw), dict) else None
    except (json.JSONDecodeError, TypeError, ValueError):
        return None
def _parse_json_frames(stdout: str) -> list[dict]:
    if not (stripped := _collapse_json_blocks(stdout or "").strip()):
        return []
    try:
        whole = json.loads(stripped)
        if isinstance(whole, dict):
            return [whole]
        if isinstance(whole, list):
            return [item for item in whole if isinstance(item, dict)]
    except (json.JSONDecodeError, TypeError, ValueError):
        pass
    return [item for line in stripped.splitlines() if (item := _try_json_dict(line.strip())) is not None]
def _extract_observed_model(frames: list[dict]) -> str | None:
    for frame in reversed(frames):
        for key in ('observed_model_id', 'model_id', 'model'):
            if isinstance(val := frame.get(key), str) and val.strip():
                return val.strip()
        if isinstance(msg := frame.get('message'), Mapping) and isinstance(val := msg.get('model'), str) and val.strip():
            return val.strip()
    return None
_STREAM_OK_STATUSES = frozenset({'OK', 'SUCCESS', 'COMPLETED', 'DONE'})
def _layer_has_stream_error(layer: Mapping) -> bool:
    return any(_is_bad_json_field(k, layer.get(k))
               for k in ("type", "event", "is_error", "error", "error_code", "error_message", "fault_kind", "code", "status", "status_code", "http_status"))
def _frame_reply_text(frame: dict) -> str:
    for key in ('result', 'response', 'reply_text', 'output', 'text'):
        if isinstance(val := frame.get(key), str) and val.strip():
            return val.strip()
        if key == 'result' and isinstance(val, Mapping):
            for nested_key in ('response', 'reply_text', 'output', 'text'):
                if isinstance(nested_val := val.get(nested_key), str) and nested_val.strip():
                    return nested_val.strip()
    return _message_text(frame)
_STREAM_FAULT_TEXT_KEYS = ('error_message', 'message', 'detail', 'reason', 'description', 'error')
_GENERIC_STREAM_CODES = frozenset({'stream_json_error_result', 'json_response_error_result', 'result', 'error', 'err', 'failed', 'failure', 'fault', 'exception'})
def _extract_stream_terminal_fault(terminal: Mapping) -> dict:
    fault, layers, fragments, raw_codes = {}, _json_error_layers(terminal), [], []
    record = terminal_error(terminal, origin="provider.result")
    if record:
        fault["upstream_error"] = record
    for layer in layers:
        if 'fault_kind' not in fault:
            if isinstance(kind := layer.get('fault_kind'), str) and kind.strip():
                fault['fault_kind'] = kind.strip()
            elif type(kind) is int and kind != 0:
                fault['fault_kind'] = str(kind)
        for c_key in ('error_code', 'code', 'status', 'status_code', 'http_status', 'error', 'fault_kind', 'type'):
            if not _is_bad_json_field(c_key, raw_c := layer.get(c_key)) or (c_key == 'error' and not (type(raw_c) is int or (isinstance(raw_c, str) and (raw_c.strip().isdigit() or (_BAD_CODE_SLUG_RE.fullmatch(raw_c.strip()) and (is_hard_global_fault_reason(raw_c) or is_quota_or_billing_fault_reason(raw_c) or raw_c.strip().lower() in ('capacity_exhausted', 'rate_limited', 'resource_exhausted'))))))):
                continue
            code = raw_c.strip() if isinstance(raw_c, str) else (str(raw_c) if type(raw_c) is int else '')
            if code and code.lower() not in _GENERIC_STREAM_CODES and code not in raw_codes:
                raw_codes.append(code)
        if 'retryable' not in fault and type(retryable := layer.get('retryable')) is bool:
            fault['retryable'] = retryable
        for key in _STREAM_FAULT_TEXT_KEYS:
            if isinstance(value := layer.get(key), str) and (text := value.strip()) and text not in fragments:
                fragments.append(text)
    if 'retryable' not in fault and _json_has_retry_hint(terminal):
        fault['retryable'] = True
    for rc_tok in raw_codes:
        if (tag := f'status={rc_tok}' if rc_tok.isdigit() else rc_tok) not in fragments:
            fragments.append(tag)
    if (reply := _frame_reply_text(dict(terminal))) and reply not in fragments:
        fragments.append(reply)
    clean_frags = tuple(_sanitize_stderr_for_matching(f) for f in fragments)
    all_toks = (*raw_codes, *clean_frags)
    has_perm_or_402 = any(is_hard_global_fault_reason(t, ignore_quota=True) or t.strip() == '402' or _HTTP_STATUS_PATTERNS['402'].search(t) for t in all_toks)
    has_429 = ('429' in raw_codes or any(c.lower() in ('capacity_exhausted', 'resource_exhausted') for c in raw_codes)
               or any(_PLAIN_429_RE.search(f) for f in clean_frags))
    has_billing = _is_non_retryable_429_quota(' '.join(all_toks)) if has_429 else any(is_quota_or_billing_fault_reason(t) for t in all_toks)
    if has_429 and not has_perm_or_402 and (fault.get('retryable') is True or (fault.get('retryable') is not False and not has_billing)):
        fault['fault_kind'] = 'capacity_exhausted'
        fault.setdefault('retryable', True)
    elif 'fault_kind' not in fault and raw_codes:
        non_429 = [c for c in raw_codes if c != '429']
        if non_429 or not has_billing:
            hard_c = next((c for c in non_429 if is_hard_global_fault_reason(c) or is_quota_or_billing_fault_reason(c)), None)
            fault['fault_kind'] = hard_c or (non_429[0] if (has_billing and non_429) else raw_codes[0])
    if fragments:
        fault['error_message'] = '\n'.join(fragments)
    return fault
def _is_concrete_fault(fault: Mapping) -> bool:
    fk, msg = str(fault.get('fault_kind') or '').strip(), str(fault.get('error_message') or '')
    return (is_hard_global_fault_reason(fk) or is_quota_or_billing_fault_reason(fk)
            or fk.lower() in ('429', 'capacity_exhausted', 'rate_limited', 'resource_exhausted', *_RETRYABLE_FAULT_EXEMPTIONS)
            or is_hard_global_fault_reason(msg) or is_quota_or_billing_fault_reason(msg) or _PLAIN_429_RE.search(msg) is not None)
def _extract_combined_stream_fault(terminal: Mapping, prior_frames: list[dict]) -> dict:
    if _is_concrete_fault(fault := _extract_stream_terminal_fault(terminal)):
        return fault
    for pf in reversed(prior_frames):
        if not _is_json_hist_frame(pf) and _is_stream_terminal_error(pf) and _is_concrete_fault(pf_fault := _extract_stream_terminal_fault(pf)):
            if 'fault_kind' in pf_fault:
                fault['fault_kind'] = pf_fault['fault_kind']
            if 'retryable' not in fault and 'retryable' in pf_fault:
                fault['retryable'] = pf_fault['retryable']
            if (merged := [m for m in (pf_fault.get('error_message'), fault.get('error_message')) if isinstance(m, str) and m.strip()]):
                fault['error_message'] = '\n'.join(dict.fromkeys(line for chunk in merged for line in chunk.splitlines() if line.strip()))
            break
    return fault
def _is_stream_terminal_error(terminal: dict) -> bool:
    return any(_layer_has_stream_error(lyr) for lyr in _json_error_layers(terminal))
def _stream_delta_fallback(frames: list[dict]) -> str:
    return "".join(su["text_delta"] for f in frames if isinstance(su := f.get("step_update"), Mapping) and su.get("state") == "ACTIVE" and isinstance(su.get("text_delta"), str)).strip()
def _json_response_outcome(executor: dict, stdout: str, stderr: str, code_rc: int, elapsed, excerpt: str, watchdog: dict) -> dict:
    collapsed = _collapse_json_blocks(stdout or "")
    frames, tail = _parse_json_frames(collapsed), _non_json_tail(collapsed)
    argv = executor.get("argv_template") or ()
    is_stream = (executor.get("output_mode") == "stream_json"
                 or any(isinstance(part, str) and "stream-json" in part for part in argv)
                 or any(frame.get("type") in _STREAM_EVENT_TYPES or "event" in frame for frame in frames))
    observed = _extract_observed_model(frames)
    reply, err_code, terminal_fault, ok = "", None, None, False
    if is_stream:
        term_pair = next(((i, f) for i, f in reversed(list(enumerate(frames)))
                          if f.get("type") == "result" or f.get("event") == "result"
                          or (not _is_json_hist_frame(f) and _is_stream_terminal_error(f))), None)
        if term_pair is None:
            err_code = "stream_json_missing_result" if (code_rc == 0 or frames) else f"exit_{code_rc}"
        elif _is_stream_terminal_error(term_pair[1]):
            err_code = "stream_json_error_result"
            reply = _frame_reply_text(term_pair[1])
            terminal_fault = _extract_combined_stream_fault(term_pair[1], frames[:term_pair[0]])
        else:
            terminal = term_pair[1]
            reply = (_frame_reply_text(terminal)
                     or next((t for f in reversed(frames) if (t := _message_text(f))), "")
                     or _stream_delta_fallback(frames))
            ok = code_rc == 0 and bool(reply)
            if not ok:
                err_code = "empty_reply" if code_rc == 0 else f"exit_{code_rc}"
    else:
        for idx in range(len(frames) - 1, -1, -1):
            frame = frames[idx]
            if not _is_json_hist_frame(frame) and _is_stream_terminal_error(frame):
                err_code = "json_response_error_result"
                reply = _frame_reply_text(frame)
                terminal_fault = _extract_combined_stream_fault(frame, frames[:idx])
                break
            if (text := _frame_reply_text(frame)):
                reply = text
                break
        if err_code is None:
            ok = code_rc == 0 and bool(reply)
            if not ok:
                err_code = "empty_reply" if code_rc == 0 else f"exit_{code_rc}"
    if (ok or terminal_fault is None) and (sec_err := _secondary_json_error(stderr))[0] is not None:
        if ok:
            ok, err_code = False, ("stream_json_error_result" if is_stream else "json_response_error_result")
        terminal_fault = _extract_combined_stream_fault(sec_err[0], sec_err[1])
    elif ok and (sec_b := _secondary_plain_billing_fault(stderr)) is not None:
        ok, err_code, terminal_fault = False, ("stream_json_error_result" if is_stream else "json_response_error_result"), {"fault_kind": sec_b, "error_message": sec_b}
    if (tail_st := (_stream_terminal_state(tail) if tail else None)) in ("other_error", "429_quota"):
        ok, terminal_fault, reply = False, None, tail
        err_code = f"exit_{code_rc}" if code_rc != 0 else (err_code or ("stream_json_missing_result" if is_stream else "json_response_error_result"))
    elif tail and not reply:
        reply = tail
    pure_json = bool(frames) and not tail and all(_try_json_dict(l.strip()) is not None for l in collapsed.splitlines() if l.strip())
    result = {"process_spawned": True, "structured_output": pure_json, "ok": ok, "cancelled": False, "reply_text": reply,
              "exit_code": code_rc, "error_code": err_code, "stdout": stdout, "stderr": stderr, "stderr_excerpt": excerpt, "duration_ms": elapsed, **watchdog}
    if observed is not None:
        result["observed_model_id"] = observed
    if terminal_fault:
        drop_cap = (code_rc == 3 or _has_unambiguous_non_429_fault(collapsed) or _has_unambiguous_non_429_fault(stderr)) and terminal_fault.get("fault_kind") == "capacity_exhausted"
        result.update({k: v for k, v in terminal_fault.items() if not (drop_cap and k in ("fault_kind", "retryable"))})
    return _annotate_transient_capacity_fault(result)
_CLI_FOOTER_RE = re.compile(
    r'^\s*(?:\[[^\]]+\]\s.*|(?:finished|completed|elapsed|duration|tokens?|usage)\b.*|(?:error|err|fatal|failed|failure|exception|abort(?:ed)?|panic|exiting|exit(?:\s+code)?)\b(?:[:\s-].*|$)|.*\b(?:request|command|invocation|execution|api|stream)\s+(?:failed|aborted|terminated)\b.*)$', re.IGNORECASE)
def _non_json_tail(collapsed: str) -> str:
    tail: list[str] = []
    for raw_l in reversed((collapsed or "").splitlines()):
        if not (s := raw_l.strip()):
            continue
        if _try_json_dict(s) is not None:
            break
        if not (_HEARTBEAT_LINE_RE.match(raw_l) or (_CLI_FOOTER_RE.match(s) and _stream_terminal_state(raw_l) is None)):
            tail.append(raw_l)
    return "\n".join(reversed(tail)).strip()
def _is_json_led_stream(stdout: str) -> bool:
    for raw_l in (stdout or "").splitlines():
        if not (s := raw_l.strip()) or _HEARTBEAT_LINE_RE.match(raw_l) or re.match(r'^\[[^\]]+\]\s', s):
            continue
        return _try_json_dict(s) is not None
    return False

def _jsonl_terminal_error_frame(stdout: str, *, strict_tail: bool = False) -> tuple[dict | None, list[dict]]:
    if strict_tail and any("```" in l for l in (stdout or "").splitlines() if _try_json_dict(l.strip()) is None):
        return None, []
    lines = (stdout or "").splitlines()
    json_led = _is_json_led_stream(stdout) if strict_tail else True
    for l_idx in range(len(lines) - 1, -1, -1):
        raw_l = lines[l_idx]
        if not (s := raw_l.strip()):
            continue
        if (frame := _try_json_dict(s)) is None:
            if strict_tail and (re.match(r'^(?:ADVISORY_)?VERDICT\s*:', s) or (
                    not json_led and not (_HEARTBEAT_LINE_RE.match(raw_l) or _CLI_FOOTER_RE.match(s) or _stream_terminal_state(raw_l) is not None))):
                return None, []
            continue
        if any(str(frame.get(k) or "").strip().lower() in ("tool_result", "tool_use", "user", "system") for k in ("type", "event")):
            continue
        if not _is_json_hist_frame(frame) and _is_stream_terminal_error(frame):
            prior = [pf for pl in lines[:l_idx] if (pf := _try_json_dict(pl.strip())) is not None]
            return frame, prior
        if _frame_reply_text(frame):
            return None, []
    return None, []
def _secondary_json_error(*streams: str) -> tuple[dict | None, list[dict]]:
    for raw in streams:
        if raw and (pair := _jsonl_terminal_error_frame(_collapse_json_blocks(raw), strict_tail=True))[0] is not None:
            return pair
    return None, []
def _secondary_plain_billing_fault(*streams: str) -> str | None:
    for raw in streams:
        if not raw or _stream_terminal_state(raw) == '429' or any("```" in l for l in raw.splitlines() if _try_json_dict(l.strip()) is None):
            continue
        for raw_l in reversed(raw.splitlines()):
            s = re.sub(r'`[^`\r\n]+`', ' ', raw_l).strip()
            if not s or _HEARTBEAT_LINE_RE.match(raw_l) or (_CLI_FOOTER_RE.match(s) and _stream_terminal_state(s) is None):
                continue
            if not _is_sanitized_noise_line(raw_l) and not (_PLAIN_429_RE.search(s) and not _is_non_retryable_429_quota(s)):
                if (hit := next((c for c in ('402', *_QUOTA_TEXT_TOKENS) if _stderr_pattern_matched(s, c, True)), None)):
                    return hit
            break
    return None

def _validate_acp_telemetry(envelope: Mapping, result: dict) -> str | None:
    if any(k not in envelope for k in ("telemetry_complete", "post_tool_reply_present", *_ACP_TOOL_COUNTERS, *_ACP_PATH_LISTS)):
        return "acp_telemetry_invalid"
    tc, ptr = envelope.get("telemetry_complete"), envelope.get("post_tool_reply_present")
    if type(tc) is not bool or type(ptr) is not bool:
        return "acp_telemetry_invalid"
    if envelope.get("ok") is True and tc is not True:
        return "acp_telemetry_incomplete"
    if any(type(v := envelope.get(k)) is not int or v < 0 for k in _ACP_TOOL_COUNTERS):
        return "acp_telemetry_invalid"
    counters = {k: envelope[k] for k in _ACP_TOOL_COUNTERS}
    if (counters["tool_calls_count"] < counters["readonly_tool_calls"] + counters["mutating_tool_calls"]
            or counters["denied_tool_calls"] < counters["denied_mutating_tool_calls"] + counters["denied_sensitive_read_calls"]):
        return "acp_telemetry_invalid"
    if any(not isinstance(it := envelope.get(k), list) or len(it) > 32 or any(not isinstance(x, str) for x in it) for k in _ACP_PATH_LISTS):
        return "acp_telemetry_invalid"
    result.update(telemetry_complete=tc, post_tool_reply_present=ptr, tool_telemetry_source="acp_client",
                  **counters, **{k: list(envelope[k]) for k in _ACP_PATH_LISTS})
    return None

def _acp_envelope_outcome(stdout: str, stderr: str, code_rc: int, elapsed, excerpt: str, watchdog: dict) -> dict:
    if (envelope := parse_acp_envelope(stdout)) is None:
        return {"process_spawned": True, "ok": False, "cancelled": False, "reply_text": "",
                "exit_code": code_rc, "error_code": "acp_envelope_invalid" if code_rc == 0 else f"exit_{code_rc}",
                "stdout": stdout, "stderr": stderr, "stderr_excerpt": excerpt, "duration_ms": elapsed, **watchdog}
    reply = envelope.get("reply_text") if isinstance(envelope.get("reply_text"), str) else ""
    env_ok = envelope.get("ok") is True and code_rc == 0 and bool(reply.strip())
    err_code = None if env_ok else (envelope.get("error_code") if isinstance(envelope.get("error_code"), str) and envelope.get("error_code") else ("empty_reply" if code_rc == 0 else f"exit_{code_rc}"))
    tail = envelope.get("stderr_tail")
    merged_stderr = f"{stderr}\n{tail}" if (isinstance(tail, str) and tail.strip() and tail.strip() not in (stderr or "") and stderr) else (tail if (isinstance(tail, str) and tail.strip() and not stderr) else stderr)
    result = {"process_spawned": True, "structured_output": True, "ok": env_ok, "cancelled": False, "reply_text": reply.strip(),
              "exit_code": code_rc, "error_code": err_code, "stdout": stdout, "stderr": merged_stderr,
              "stderr_excerpt": excerpt or (tail[-600:] if isinstance(tail, str) and tail else ""), "duration_ms": elapsed, **watchdog}
    result.update({k: envelope[k] for k in ("observed_model_id", "observed_effort", "fault_kind", "retryable", "stop_reason") if envelope.get(k) is not None})
    if isinstance(em := envelope.get("error_message"), str) and em.strip():
        result["error_message"] = em
    if (telemetry_err := _validate_acp_telemetry(envelope, result)) is not None:
        result["ok"], result["error_code"] = False, telemetry_err
    elif not env_ok:
        attach_failure(result, envelope_error(envelope))
    return result
def _outcome(reason, rc, stdout, stderr, elapsed, killed_tree, proven, stall_reason,
             liveness_mode, was_active, last_age, executor, output_file) -> dict:
    excerpt = (stderr or "")[-600:]
    watchdog = {"killed_tree": bool(killed_tree), "qualified_stop_proven": bool(proven), "stall_reason": stall_reason, "liveness_mode": liveness_mode, "was_active_at_timeout": bool(was_active), "last_activity_age_sec": last_age}
    if reason in ("cancelled", "timeout", "idle"):
        code = {"cancelled": "cancelled_by_user", "timeout": "executor_timeout", "idle": "executor_idle_timeout"}[reason]
        res = {"process_spawned": True, "ok": False, "cancelled": reason == "cancelled", "reply_text": "", "exit_code": -1,
               "error_code": code, "stdout": stdout, "stderr": stderr, "stderr_excerpt": excerpt, "duration_ms": elapsed, **watchdog}
        if reason in ("timeout", "idle"):
            res["fault_kind"], res["retryable"] = code, True
        return res
    code_rc = rc if isinstance(rc, int) else -1
    if executor.get("output_mode") == "acp_envelope":
        return _acp_envelope_outcome(stdout, stderr, code_rc, elapsed, excerpt, watchdog)
    if executor.get("output_mode") in ("json_response", "stream_json"):
        return _json_response_outcome(executor, stdout, stderr, code_rc, elapsed, excerpt, watchdog)
    mode = executor.get("output_mode")
    filed = _filed_text(executor, output_file) if mode == "output_file" else ""
    eff_out = _collapse_json_blocks((filed or stdout) if mode == "output_file" else stdout)
    tail = _non_json_tail(eff_out)
    j_err, j_prior = _jsonl_terminal_error_frame(eff_out, strict_tail=(mode != "jsonl_last_text")) if mode in ("jsonl_last_text", None, "stdout", "output_file") else (None, [])
    sec_streams = (stdout, stderr) if filed else (stderr,)
    if j_err is None and mode in ("jsonl_last_text", None, "stdout", "output_file"):
        j_err, j_prior = _secondary_json_error(*sec_streams)
    sec_bill = _secondary_plain_billing_fault(*sec_streams) if (code_rc == 0 and j_err is None and mode in ("jsonl_last_text", None, "stdout", "output_file")) else None
    reply = (_frame_reply_text(j_err) or filed or tail) if j_err is not None else _reply_text(executor, output_file, stdout)
    ok = code_rc == 0 and bool(reply) and j_err is None and sec_bill is None
    error = None if ok else ("json_response_error_result" if (code_rc == 0 and (j_err is not None or sec_bill is not None)) else ("empty_reply" if code_rc == 0 else f"exit_{code_rc}"))
    res = {"process_spawned": True, "ok": ok, "cancelled": False, "reply_text": reply, "exit_code": code_rc,
           "error_code": error, "stdout": stdout, "stderr": stderr, "stderr_excerpt": excerpt, "duration_ms": elapsed, **watchdog}
    if sec_bill is not None:
        res.update(fault_kind=sec_bill, error_message=sec_bill)
    if j_err is not None:
        res["structured_output"] = not tail and all(_try_json_dict(l.strip()) is not None for l in eff_out.splitlines() if l.strip())
        tf = {} if (tail and _stream_terminal_state(tail) in ("other_error", "429_quota")) else _extract_combined_stream_fault(j_err, j_prior)
        drop_cap = (code_rc == 3 or _has_unambiguous_non_429_fault(stderr)) and tf.get("fault_kind") == "capacity_exhausted"
        res.update({k: v for k, v in tf.items() if not (drop_cap and k in ("fault_kind", "retryable"))})
    return _annotate_transient_capacity_fault(res)
def _positive(value) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return None if isinstance(value, bool) or number <= 0 else number
