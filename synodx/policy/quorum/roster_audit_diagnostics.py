"""Layer 2 纯计算：诊断条目展开、原因归集与元数据合并。"""

from __future__ import annotations

from collections.abc import Mapping

from synodx.policy.quorum.roster_audit_primitives import SKIP_REASONS, _decode_pair_key, _first_sequence_field, _normalize_skip_reason, _row_family, _row_pair, _row_reasons, _text, _walk_mappings


def _iter_diagnostic_entries(value, profile_map=None, default_pool=None):
    if value is None:
        return
    if isinstance(value, str):
        decoded = _decode_pair_key(value)
        if decoded is not None:
            yield decoded[0], decoded[1], {}
        else:
            model = _text(value)
            if model is not None:
                yield default_pool, model, {}
        return
    if isinstance(value, Mapping):
        row_pool, row_model = _row_pair(value, profile_map)
        row_sequence = _first_sequence_field(value)
        if (row_pool is not None or row_model is not None) and not (
                row_model is None and row_sequence is not None):
            yield row_pool or default_pool, row_model, value
            return
        if row_sequence is not None and row_pool is not None:
            base_meta = dict(value)
            for item in row_sequence:
                for p2, m2, meta in _iter_diagnostic_entries(
                        item, profile_map, row_pool or default_pool):
                    merged = dict(base_meta)
                    if isinstance(meta, Mapping):
                        merged.update(meta)
                    yield p2 or row_pool or default_pool, m2, merged
            return
        for key, raw in value.items():
            key_text = _text(key)
            if not key_text:
                continue
            decoded = _decode_pair_key(key_text)
            if decoded is not None:
                if raw is False:
                    continue
                if isinstance(raw, Mapping):
                    p2, m2 = _row_pair(raw, profile_map)
                    yield p2 or decoded[0], m2 or decoded[1], raw
                else:
                    yield decoded[0], decoded[1], raw if isinstance(raw, Mapping) else {"raw": raw}
                continue
            pool = default_pool or key_text
            if isinstance(raw, str):
                model = _text(raw)
                if model is not None:
                    yield pool, model, {}
                continue
            if isinstance(raw, Mapping):
                nested = _first_sequence_field(raw)
                if nested is not None:
                    base_meta = dict(raw)
                    for item in nested:
                        for p2, m2, meta in _iter_diagnostic_entries(item, profile_map, pool):
                            merged = dict(base_meta)
                            if isinstance(meta, Mapping):
                                merged.update(meta)
                            yield p2 or pool, m2, merged
                    continue
                p2, m2 = _row_pair(raw, profile_map)
                if p2 is not None or m2 is not None:
                    yield p2 or pool, m2, raw
                    continue
                for subkey, subval in raw.items():
                    model = _text(subkey)
                    if not model:
                        continue
                    meta = subval if isinstance(subval, Mapping) else {"raw": subval}
                    yield pool, model, meta
                continue
            if isinstance(raw, (list, tuple, set)):
                for item in raw:
                    if not isinstance(item, (Mapping, list, tuple, set, str)):
                        continue
                    for p2, m2, meta in _iter_diagnostic_entries(item, profile_map, pool):
                        yield p2 or pool, m2, meta
                continue
            if default_pool is not None:
                yield default_pool, key_text, {"raw": raw}
        return
    if isinstance(value, (list, tuple, set)):
        for item in value:
            if isinstance(item, (Mapping, list, tuple, set, str)):
                yield from _iter_diagnostic_entries(item, profile_map, default_pool)


_PROFILE_ROLE_KEYS = ("role", "seat", "assigned_role", "seat_role", "role_slot", "slot")


def _profile_role_text(row):
    if not isinstance(row, Mapping):
        return None
    for key in _PROFILE_ROLE_KEYS:
        text = _text(row.get(key))
        if text is not None:
            return text.lower()
    return None


def _profile_channel(role) -> str:
    if role is None:
        return "unknown"
    if role.startswith("exec"):
        return "exec"
    if role.startswith(("review", "sup", "advisory")) or role == "plan":
        return "audit"
    return "unknown"


def _selected_profile_channels(selected_profiles) -> set[str]:
    channels: set[str] = set()
    if selected_profiles is None:
        return channels
    if isinstance(selected_profiles, Mapping):
        rows = [selected_profiles]
    elif isinstance(selected_profiles, (str, bytes)):
        rows = []
    else:
        try:
            rows = list(selected_profiles)
        except TypeError:
            return {"unknown"}
    for row in rows:
        channels.add(_profile_channel(_profile_role_text(row)))
    return channels


def _add_reason(state, reason: str, pool=None, model=None) -> None:
    if reason not in SKIP_REASONS:
        return
    if pool and model:
        state["pair_reasons"].setdefault((pool, model), set()).add(reason)
    elif pool:
        state["pool_reasons"].setdefault(pool, set()).add(reason)
    elif model:
        state["model_reasons"].setdefault(model, set()).add(reason)


def _merge_metadata(state, pool, model, row) -> None:
    if not isinstance(row, Mapping):
        return
    if pool and model:
        target = state["pair_meta"].setdefault((pool, model), {})
        for key, value in row.items():
            if value is not None and key not in target:
                target[key] = value
        family = _row_family(row)
        if family:
            state["pair_family"].setdefault((pool, model), family)
    if model:
        target = state["model_meta"].setdefault(model, {})
        for key, value in row.items():
            if value is not None and key not in target:
                target[key] = value
        family = _row_family(row)
        if family:
            state["model_family"].setdefault(model, family)
    profile_id = _text(row.get("profile_id"))
    if profile_id and pool and model:
        state["profile_map"].setdefault(profile_id, (pool, model))


def _is_reason_bucketed(value) -> bool:
    if not isinstance(value, Mapping):
        return False
    if _row_pair(value, None) != (None, None):
        return False
    return any(_normalize_skip_reason(key) is not None for key in value)


def _is_audit_channel_row(row) -> bool:
    if not isinstance(row, Mapping):
        return False
    channel = _text(row.get("channel"))
    return channel is not None and channel.lower() == "audit"


def _should_skip_filtered_reason(state, row, reason: str) -> bool:
    if reason != "tier_mismatch":
        return False
    if state.get("ignore_audit_tier_mismatch") is not True:
        return False
    return _is_audit_channel_row(row)


def _collect_filtered_reasons(diagnostics, state) -> None:
    if not isinstance(diagnostics, Mapping):
        return
    value = diagnostics.get("filtered_candidates")
    if not value:
        value = diagnostics.get("filtered_out")
    if value is None:
        return
    if _is_reason_bucketed(value):
        for key, raw in value.items():
            reason = _normalize_skip_reason(key)
            if reason is None:
                continue
            for pool, model, row in _iter_diagnostic_entries(raw, state["profile_map"]):
                if isinstance(row, Mapping):
                    _merge_metadata(state, pool, model, row)
                if _should_skip_filtered_reason(state, row, reason):
                    continue
                _add_reason(state, reason, pool=pool, model=model)
        return
    for pool, model, row in _iter_diagnostic_entries(value, state["profile_map"]):
        if not isinstance(row, Mapping):
            continue
        _merge_metadata(state, pool, model, row)
        for reason in _row_reasons(row):
            if _should_skip_filtered_reason(state, row, reason):
                continue
            _add_reason(state, reason, pool=pool, model=model)


def _entry_inactive(row, reason: str) -> bool:
    if row.get("active") is False or row.get("expired") is True:
        return True
    status = _text(row.get("status"))
    if status and status.lower() in {"expired", "cleared", "inactive", "released"}:
        return True
    if reason == "cooldown_active" and row.get("cooldown_active") is False:
        return True
    if reason == "overridden_by_prior_usage" and row.get("overridden") is False:
        return True
    return False


def _collect_pair_reason_values(value, reason: str, state) -> None:
    for pool, model, row in _iter_diagnostic_entries(value, state["profile_map"]):
        if isinstance(row, Mapping) and _entry_inactive(row, reason):
            continue
        if isinstance(row, Mapping):
            _merge_metadata(state, pool, model, row)
        _add_reason(state, reason, pool=pool, model=model)


def _pool_value_active(raw, reason: str) -> bool:
    if raw is None or raw is False:
        return False
    if isinstance(raw, str):
        text = raw.strip().lower()
        if text in {"ok", "allowed", "enabled", "open", "healthy", "normal", "none"}:
            return False
    if isinstance(raw, Mapping):
        if reason == "quota_low" and raw.get("quota_low") is False:
            return False
        if reason == "quota_exhausted" and raw.get("quota_exhausted") is False:
            return False
        if raw.get("active") is False or raw.get("expired") is True:
            return False
    return True


def _collect_pool_string_value(pool: str, raw: str, reason: str, state) -> None:
    text = raw.strip().lower()
    if text in {"ok", "allowed", "enabled", "open", "healthy", "normal", "none", "false"}:
        return
    if text in {"low", "warning", "quota_low", "exhausted", "disabled", "blocked",
                "blocked_by_pool_gate", "disabled_by_pool_gate"}:
        _add_reason(state, reason, pool=pool)
        return
    model = _text(raw)
    if model:
        _add_reason(state, reason, pool=pool, model=model)


def _collect_pool_reason_values(value, reason: str, state) -> None:
    if value is None:
        return
    if isinstance(value, str):
        decoded = _decode_pair_key(value)
        if decoded is not None:
            _add_reason(state, reason, pool=decoded[0], model=decoded[1])
            return
        pool = _text(value)
        if pool:
            _add_reason(state, reason, pool=pool)
        return
    if isinstance(value, (list, tuple, set)):
        for item in value:
            _collect_pool_reason_values(item, reason, state)
        return
    if not isinstance(value, Mapping):
        return
    pool, model = _row_pair(value, state["profile_map"])
    if pool is not None or model is not None:
        if _pool_value_active(value, reason):
            _add_reason(state, reason, pool=pool, model=model)
        return
    for key, raw in value.items():
        key_text = _text(key)
        if not key_text:
            continue
        decoded = _decode_pair_key(key_text)
        if decoded is not None:
            if _pool_value_active(raw, reason):
                _add_reason(state, reason, pool=decoded[0], model=decoded[1])
            continue
        if isinstance(raw, Mapping):
            p2, m2 = _row_pair(raw, state["profile_map"])
            if p2 and m2:
                if _pool_value_active(raw, reason):
                    _add_reason(state, reason, pool=p2, model=m2)
            elif _pool_value_active(raw, reason):
                _add_reason(state, reason, pool=key_text)
        elif isinstance(raw, (list, tuple, set)):
            if _pool_value_active(raw, reason):
                _add_reason(state, reason, pool=key_text)
            for item in raw:
                if isinstance(item, str):
                    model = _text(item)
                    if model:
                        _add_reason(state, reason, pool=key_text, model=model)
                elif isinstance(item, Mapping):
                    p2, m2 = _row_pair(item, state["profile_map"])
                    if p2 and m2:
                        _add_reason(state, reason, pool=p2, model=m2)
        elif isinstance(raw, str):
            _collect_pool_string_value(key_text, raw, reason, state)
        elif _pool_value_active(raw, reason) and raw:
            _add_reason(state, reason, pool=key_text)
