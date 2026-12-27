"""Layer 2 纯计算：门控状态、污染族解析与诊断桶归集。"""

from __future__ import annotations

from collections.abc import Mapping

from synodx.policy.quorum.roster_audit_diagnostics import _add_reason, _collect_filtered_reasons, _collect_pair_reason_values, _collect_pool_reason_values, _iter_diagnostic_entries, _merge_metadata, _selected_profile_channels
from synodx.policy.quorum.roster_audit_primitives import _POOL_KEYS, _decode_pair_key, _first_text, _normalize_skip_reason, _row_family, _row_pair, _text, _walk_mappings


_PAIR_REASON_KEYS = {
    "cooldowns": "cooldown_active",
    "active_cooldowns": "cooldown_active",
    "model_cooldowns": "cooldown_active",
    "without_prior_usage_winner": "overridden_by_prior_usage",
    "without_prior_usage_winners": "overridden_by_prior_usage",
    "prior_usage_overridden": "overridden_by_prior_usage",
    "prior_usage_winners": "overridden_by_prior_usage",
    "role_binding_filtered": "role_binding",
    "role_binding_blocked": "role_binding",
    "role_binding_candidates": "role_binding",
    "concurrency_limited": "concurrency_limit",
    "concurrency_limited_models": "concurrency_limit",
    "concurrency_limited_candidates": "concurrency_limit",
    "max_credit_excluded": "max_credit_multiplier",
    "max_credit_multiplier_excluded": "max_credit_multiplier",
    "credit_cap_excluded": "max_credit_multiplier",
    "exhausted_models": "quota_exhausted",
    "quota_exhausted_models": "quota_exhausted",
    "quota_exhausted_candidates": "quota_exhausted",
    "unprobed_candidates": "unprobed_or_expired",
    "expired_candidates": "unprobed_or_expired",
    "tier_mismatch_candidates": "tier_mismatch",
    "tier_mismatches": "tier_mismatch",
}

_POOL_REASON_KEYS = {
    "quota_low_pools": "quota_low",
    "low_quota_pools": "quota_low",
    "quota_low": "quota_low",
    "quota_exhausted_pools": "quota_exhausted",
    "exhausted_pools": "quota_exhausted",
    "disabled_pools": "pool_disabled",
}

_GATE_BLOCKED = frozenset((
    "blocked", "blocked_by_pool_gate", "disabled", "disabled_by_pool_gate",
    "disabled_by_default_pool_policy", "closed",
))
_GATE_ALLOWED = frozenset((
    "open", "allowed", "enabled", "gate_bypassed_disabled_pool",
))


def _tainted_raw_is_false(raw) -> bool:
    return raw.get("tainted") is False or raw.get("active") is False


def _add_tainted_pair(state, pool, model, row=None) -> None:
    if pool and model:
        state["tainted_pairs"].add((pool, model))
    if isinstance(row, Mapping):
        family = _row_family(row)
        if family:
            state["tainted_families"].add(family)


def _parse_tainted_mapping(value, state) -> None:
    row_pool, row_model = _row_pair(value, state["profile_map"])
    family = _row_family(value)
    if family:
        state["tainted_families"].add(family)
    if row_pool and row_model:
        state["tainted_pairs"].add((row_pool, row_model))
    if family or (row_pool and row_model):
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
                p2, m2 = _row_pair(raw, state["profile_map"])
                _add_tainted_pair(state, p2 or decoded[0], m2 or decoded[1], raw)
            else:
                state["tainted_pairs"].add(decoded)
            continue
        if isinstance(raw, Mapping):
            if _tainted_raw_is_false(raw):
                continue
            p2, m2 = _row_pair(raw, state["profile_map"])
            fam2 = _row_family(raw)
            if fam2:
                state["tainted_families"].add(fam2)
            if p2 and m2:
                state["tainted_pairs"].add((p2, m2))
            if fam2 or (p2 and m2) or raw.get("tainted") is True:
                state["tainted_families"].add(key_text)
        elif isinstance(raw, (list, tuple, set)):
            if raw:
                state["tainted_families"].add(key_text)
            for item in raw:
                if isinstance(item, str):
                    item_text = _text(item)
                    if item_text:
                        state["tainted_pairs"].add((key_text, item_text))
                        state["tainted_families"].add(item_text)
                elif isinstance(item, Mapping):
                    p2, m2 = _row_pair(item, state["profile_map"])
                    _add_tainted_pair(state, p2, m2, item)
        elif isinstance(raw, str):
            family_name = _text(raw)
            if family_name:
                state["tainted_families"].add(family_name)
        elif raw is True:
            state["tainted_families"].add(key_text)


def _parse_tainted_families(value, state) -> None:
    if value is None:
        return
    if isinstance(value, str):
        family = _text(value)
        if family:
            state["tainted_families"].add(family)
        decoded = _decode_pair_key(value)
        if decoded is not None:
            state["tainted_pairs"].add(decoded)
        return
    if isinstance(value, Mapping):
        _parse_tainted_mapping(value, state)
        return
    if isinstance(value, (list, tuple, set)):
        for item in value:
            _parse_tainted_families(item, state)


def _collect_family_map(diagnostics, state) -> None:
    if not isinstance(diagnostics, Mapping):
        return
    for table_key in ("family_map", "model_families", "origin_families", "families"):
        table = diagnostics.get(table_key)
        if not isinstance(table, Mapping):
            continue
        for raw_key, raw_value in table.items():
            key_text = _text(raw_key)
            if key_text is None:
                continue
            family = None
            pair = None
            if isinstance(raw_value, str):
                family = _text(raw_value)
            elif isinstance(raw_value, Mapping):
                family = _row_family(raw_value)
                p2, m2 = _row_pair(raw_value, state["profile_map"])
                if p2 and m2:
                    pair = (p2, m2)
            decoded = _decode_pair_key(key_text)
            if decoded is not None:
                pair = pair or decoded
            elif family:
                state["model_family"].setdefault(key_text, family)
            if pair and family:
                state["pair_family"].setdefault(pair, family)
            if pair and pair[1] and family:
                state["model_family"].setdefault(pair[1], family)


def _gate_row_state(row) -> bool | None:
    if row is True:
        return True
    if row is False:
        return False
    if isinstance(row, str):
        text = row.strip().lower()
        if text in _GATE_BLOCKED:
            return False
        if text in _GATE_ALLOWED:
            return True
        return None
    if not isinstance(row, Mapping):
        return None
    if "allowed" in row:
        return row.get("allowed") is True
    if "enabled" in row:
        if row.get("enabled") is False:
            return False
        if row.get("enabled") is True:
            return True
    status = _text(row.get("gate_status") or row.get("status"))
    if status:
        lower = status.lower()
        if lower in _GATE_BLOCKED:
            return False
        if lower in _GATE_ALLOWED:
            return True
    if row.get("configured_enabled") is False and row.get("allowed") is not True:
        return False
    reason = _text(row.get("reason"))
    if reason and "disable" in reason.lower() and "bypass" not in reason.lower():
        return False
    return None


def _collect_pool_gate_states(value) -> tuple[set[str], set[str]]:
    enabled: set[str] = set()
    disabled: set[str] = set()
    if value is None:
        return enabled, disabled
    if isinstance(value, str):
        pool = _text(value)
        state = _gate_row_state(value)
        if pool and state is False:
            disabled.add(pool)
        elif pool and state is True:
            enabled.add(pool)
        elif pool:
            disabled.add(pool)
        return enabled, disabled
    if isinstance(value, Mapping):
        pool, model = _row_pair(value, None)
        gate_keys = ("enabled", "allowed", "gate_status", "status",
                     "configured_enabled", "reason")
        if pool is not None and model is None and any(key in value for key in gate_keys):
            state = _gate_row_state(value)
            if state is True:
                enabled.add(pool)
            elif state is False:
                disabled.add(pool)
            return enabled, disabled
        for key, raw in value.items():
            key_text = _text(key)
            if not key_text:
                continue
            decoded = _decode_pair_key(key_text)
            state = _gate_row_state(raw)
            if state is None and isinstance(raw, Mapping):
                p2 = _first_text(raw, _POOL_KEYS) or (decoded[0] if decoded else key_text)
                pool_name = p2
            else:
                pool_name = decoded[0] if decoded else key_text
            if state is True:
                enabled.add(pool_name)
            elif state is False:
                disabled.add(pool_name)
        return enabled, disabled
    if isinstance(value, (list, tuple, set)):
        for item in value:
            sub_enabled, sub_disabled = _collect_pool_gate_states(item)
            enabled |= sub_enabled
            disabled |= sub_disabled
    return enabled, disabled


def _collect_pool_gates(diagnostics, effective_config, state) -> None:
    config = effective_config if isinstance(effective_config, Mapping) else {}
    diag = diagnostics if isinstance(diagnostics, Mapping) else {}
    enabled_diag: set[str] = set()
    disabled_diag: set[str] = set()
    if diag.get("enforce_pool_gates") is not False:
        enabled_diag, disabled_diag = _collect_pool_gate_states(
            diag.get("pool_gates"))
    enabled_cfg: set[str] = set()
    disabled_cfg: set[str] = set()
    if config.get("enforce_pool_gates") is not False:
        enabled_cfg, disabled_cfg = _collect_pool_gate_states(
            config.get("pool_gates"))
        if config.get("default_pool_enabled") is False:
            state["default_pool_enabled"] = False
    if diag.get("enforce_pool_gates") is not False and diag.get("default_pool_enabled") is False:
        state["default_pool_enabled"] = False
    disabled = disabled_diag | (disabled_cfg - enabled_diag)
    for pool in sorted(disabled):
        _add_reason(state, "pool_disabled", pool=pool)
    state["gate_enabled_pools"] = enabled_diag | enabled_cfg


def _index_metadata(diagnostics, selected_profiles, state) -> None:
    for row in _walk_mappings([selected_profiles, diagnostics]):
        pool, model = _row_pair(row, None)
        profile_id = _text(row.get("profile_id"))
        if profile_id and pool and model:
            state["profile_map"].setdefault(profile_id, (pool, model))
    for row in _walk_mappings([selected_profiles, diagnostics]):
        pool, model = _row_pair(row, state["profile_map"])
        if pool and model:
            _merge_metadata(state, pool, model, row)
    _collect_family_map(diagnostics, state)


def _strip_reason_key_suffix(key: str) -> str:
    text = key.strip().lower()
    for suffix in ("_candidates", "_models", "_pools", "_pairs", "_rows",
                   "_excluded", "_filtered", "_skipped", "_reasons", "_list", "_items"):
        if text.endswith(suffix):
            return text[: -len(suffix)]
    return text


def _collect_diagnostics(diagnostics, effective_config, selected_profiles) -> dict:
    diag = diagnostics if isinstance(diagnostics, Mapping) else {}
    selected_channels = _selected_profile_channels(selected_profiles)
    state = {
        "pair_reasons": {},
        "pool_reasons": {},
        "model_reasons": {},
        "tainted_families": set(),
        "tainted_pairs": set(),
        "pair_family": {},
        "model_family": {},
        "pair_meta": {},
        "model_meta": {},
        "profile_map": {},
        "default_pool_enabled": True,
        "gate_enabled_pools": set(),
        "selected_channels": selected_channels,
        "ignore_audit_tier_mismatch": selected_channels == {"exec"},
    }
    _index_metadata(diag, selected_profiles, state)
    _collect_family_map(effective_config, state)
    _collect_filtered_reasons(diag, state)
    _parse_tainted_families(diag.get("tainted_families"), state)
    handled = {"filtered_candidates", "filtered_out", "tainted_families", "pool_gates"}
    if "tainted_pairs" in diag:
        for pool, model, _ in _iter_diagnostic_entries(
                diag.get("tainted_pairs"), state["profile_map"]):
            _add_reason(state, "family_tainted", pool=pool, model=model)
        handled.add("tainted_pairs")
    for key, reason in _PAIR_REASON_KEYS.items():
        if key in diag:
            _collect_pair_reason_values(diag.get(key), reason, state)
            handled.add(key)
    for key, reason in _POOL_REASON_KEYS.items():
        if key in diag:
            _collect_pool_reason_values(diag.get(key), reason, state)
            handled.add(key)
    for key, raw in diag.items():
        if not isinstance(key, str) or key in handled:
            continue
        reason = _normalize_skip_reason(key)
        if reason is None:
            reason = _normalize_skip_reason(_strip_reason_key_suffix(key))
        if reason is None:
            continue
        if reason in ("pool_disabled", "quota_low"):
            _collect_pool_reason_values(raw, reason, state)
        else:
            _collect_pair_reason_values(raw, reason, state)
    _collect_pool_gates(diag, effective_config, state)
    return state
