"""Executor-profile resolved capability declarations (execution style, roles, limits)."""

from collections.abc import Mapping, Sequence

from synodx.orchestration.dispatch.executor_profile_primitives import DispatchProfileError, _CAPABILITY_KEY_GROUPS, _CONTRACT_CAPABILITY_KEYS, _supports_mode, validate_mode_overrides

_MISSING = object()
_VALID_EXECUTION_STYLES = frozenset({
    'packaged_context_only', 'packaged_context_patch_apply', 'interactive_tools',
})
_ATTACHMENT_DELIVERY_FIELDS = frozenset({
    'supported', 'default_mode', 'auto_offload_filename',
    'max_attachment_bytes', 'max_total_attachment_bytes', 'max_attachment_count',
})
_ATTACHMENT_DELIVERY_POSITIVE_INTS = (
    'max_attachment_bytes', 'max_total_attachment_bytes', 'max_attachment_count',
)


def _cap_values_equal(left, right) -> bool:
    if type(left) is not type(right):
        return False
    if isinstance(left, Mapping):
        if set(left) != set(right):
            return False
        return all(_cap_values_equal(left[k], right[k]) for k in left)
    if isinstance(left, list):
        return (len(left) == len(right)
                and all(_cap_values_equal(a, b) for a, b in zip(left, right)))
    return left == right


def _extract_layer_capability_keys(
    layer: Mapping, keys: Sequence[str], error_code: str,
) -> dict:
    if 'capability_boundary' in layer and not isinstance(layer.get('capability_boundary'), Mapping):
        raise DispatchProfileError('capability_boundary_invalid')
    boundary = layer.get('capability_boundary')
    boundary_map = boundary if isinstance(boundary, Mapping) else {}
    extracted = {}
    for key in keys:
        in_top = key in layer
        in_cb = key in boundary_map
        if in_top and in_cb:
            if not _cap_values_equal(layer[key], boundary_map[key]):
                raise DispatchProfileError(error_code)
            value = layer[key]
        elif in_top:
            value = layer[key]
        elif in_cb:
            value = boundary_map[key]
        else:
            continue
        if value is None:
            raise DispatchProfileError(error_code)
        extracted[key] = value
    return extracted


def _validate_layer_capability_keys(layer: Mapping) -> None:
    for keys, error_code in _CAPABILITY_KEY_GROUPS:
        _extract_layer_capability_keys(layer, keys, error_code)


def _resolved_capability_view(
    entry: Mapping,
    mode: str,
    keys: Sequence[str] = _CONTRACT_CAPABILITY_KEYS,
    error_code: str = 'capability_boundary_invalid',
) -> dict:
    """Return the mode-resolved capability view in strict layer priority order."""
    if not isinstance(entry, Mapping):
        return {}
    validate_mode_overrides(entry)
    if not _supports_mode(entry, mode):
        return {}
    merged = _extract_layer_capability_keys(entry, keys, error_code)
    overrides = entry.get('mode_overrides')
    mode_override = overrides.get(mode) if isinstance(overrides, Mapping) else None
    if isinstance(mode_override, Mapping):
        merged.update(
            _extract_layer_capability_keys(mode_override, keys, error_code))
    return merged


def resolve_executor_execution_style(entry: Mapping, *, mode: str = 'ask') -> str:
    """Resolve the declared execution style fail-closed."""
    view = _resolved_capability_view(
        entry, mode, ('execution_style',), 'execution_style_invalid')
    style = view.get('execution_style', _MISSING)
    if style is _MISSING:
        return 'unspecified'
    if isinstance(style, str) and style in _VALID_EXECUTION_STYLES:
        return style
    raise DispatchProfileError('execution_style_invalid')


def _role_fit_tuple(value) -> tuple[str, ...]:
    if value is _MISSING:
        return ()
    if not isinstance(value, list):
        raise DispatchProfileError('executor_role_fit_invalid')
    result, seen = [], set()
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise DispatchProfileError('executor_role_fit_invalid')
        role = item.strip()
        if role not in seen:
            seen.add(role)
            result.append(role)
    return tuple(result)


def resolve_executor_role_fit(entry: Mapping, *, mode: str = 'ask') -> dict:
    """Resolve declared recommended/excluded audit roles fail-closed."""
    view = _resolved_capability_view(
        entry, mode, ('recommended_roles', 'excluded_roles'),
        'executor_role_fit_invalid')
    return {
        'recommended_roles': _role_fit_tuple(
            view.get('recommended_roles', _MISSING)),
        'excluded_roles': _role_fit_tuple(
            view.get('excluded_roles', _MISSING)),
    }


def _positive_int_or_missing(value, code: str):
    if value is _MISSING:
        return None
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise DispatchProfileError(code)
    return value


def _nonempty_str_or_missing(value, code: str):
    if value is _MISSING:
        return None
    if not isinstance(value, str) or not value.strip():
        raise DispatchProfileError(code)
    return value.strip()


def _normalize_attachment_delivery(value) -> dict:
    code = 'executor_input_limits_invalid'
    delivery = {
        'supported': False, 'default_mode': None, 'auto_offload_filename': None,
        'max_attachment_bytes': None, 'max_total_attachment_bytes': None,
        'max_attachment_count': None,
    }
    if value is _MISSING:
        return delivery
    if not isinstance(value, Mapping) or set(value) - _ATTACHMENT_DELIVERY_FIELDS:
        raise DispatchProfileError(code)
    if 'supported' in value:
        if type(value['supported']) is not bool:
            raise DispatchProfileError(code)
        delivery['supported'] = value['supported']
    for key in ('default_mode', 'auto_offload_filename'):
        if key in value:
            delivery[key] = _nonempty_str_or_missing(value[key], code)
    for key in _ATTACHMENT_DELIVERY_POSITIVE_INTS:
        if key in value:
            delivery[key] = _positive_int_or_missing(value[key], code)
    return delivery


def resolve_executor_input_limits(entry: Mapping, *, mode: str = 'ask') -> dict:
    """Resolve declared input and attachment-delivery limits fail-closed."""
    code = 'executor_input_limits_invalid'
    view = _resolved_capability_view(
        entry, mode,
        ('max_input_chars', 'max_input_bytes', 'attachment_delivery'), code)
    return {
        'max_input_chars': _positive_int_or_missing(
            view.get('max_input_chars', _MISSING), code),
        'max_input_bytes': _positive_int_or_missing(
            view.get('max_input_bytes', _MISSING), code),
        'attachment_delivery': _normalize_attachment_delivery(
            view.get('attachment_delivery', _MISSING)),
    }
