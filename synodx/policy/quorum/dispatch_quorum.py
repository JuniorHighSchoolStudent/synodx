"""Audit-seat quorum resolved from the layered config, explicit overrides win."""

from collections.abc import Mapping

from synodx.policy.allocator.capability_evidence_allocation_options import quorum_audit_roles

_EXPLICIT = 'explicit'
_CONFIG = 'config'


def _field_source(config_view: Mapping, key: str) -> dict:
    layer = config_view.get('provenance', {}).get(key, 'default')
    sha = None
    if layer == 'global':
        sha = config_view.get('global_sha256')
    elif layer == 'project':
        sha = config_view.get('project_sha256')
    return {'layer': layer, 'sha256': sha}


def _config_quorum(config_view: Mapping) -> dict:
    effective = config_view.get('effective', {})
    roles = quorum_audit_roles(effective)
    if not roles:
        return {'origin': _CONFIG, 'roles': [],
                'gaps': ['quorum_undeclared']}
    return {
        'origin': _CONFIG,
        'reviewers': effective.get('quorum_min_reviewers'),
        'supervisors': effective.get('quorum_min_supervisors'),
        'roles': list(roles),
        'config_source': {
            'quorum_min_reviewers': _field_source(config_view, 'quorum_min_reviewers'),
            'quorum_min_supervisors': _field_source(config_view, 'quorum_min_supervisors'),
        },
    }


def resolve_audit_seats(config_view: Mapping | None, *, explicit_roles=None) -> tuple[tuple, dict]:
    """Audit seats for a command run.

    ``explicit_roles`` (the raw CLI value, ``''`` meaning "no audit seats")
    wins over the config quorum; otherwise seats are generated from
    ``quorum_min_reviewers`` / ``quorum_min_supervisors``. The returned block
    records the quorum used and the layer plus sha256 it came from.
    """
    view = config_view if isinstance(config_view, Mapping) else {}
    if explicit_roles is not None:
        roles = tuple(part.strip() for part in str(explicit_roles).split(',')
                      if part.strip())
        return roles, {'origin': _EXPLICIT, 'roles': list(roles)}
    return _config_roles(_config_quorum(view))


def _config_roles(block: dict) -> tuple[tuple, dict]:
    return tuple(block.get('roles') or ()), block


def allocate_audit_seats(config_view: Mapping | None, *, explicit_roles=None) -> tuple[tuple, dict]:
    """Quorum for the legacy ``allocate`` CLI.

    Seat names always come from the effective config quorum (defaults
    included); explicit ``--audit-roles`` still wins.
    """
    return resolve_audit_seats(config_view, explicit_roles=explicit_roles)
