"""``dispatch`` subcommand: data-driven seat dispatch with a JSON receipt."""

from synodx.interfaces.cli.cli_dispatch_parser import (
    _normalize_structured_writeset_path,
    register_dispatch_subcommand,
)
from synodx.policy.allocator.capability_discovery_allocator import execution_rank
from synodx.runtime.paths import reject_reparse_chain
from synodx.storage.analytics.dispatch_analytics import (
    extract_markdown_heading_from_head,
    sanitize_semantic_title,
)
from synodx.storage.ledgers.store_semantic_checkpoints import read_execution_anchor
from synodx.interfaces.cli.dispatch_cmd_audit_preflight import resolve_audit_seat_capability
from synodx.interfaces.cli.dispatch_cmd_entrypoint import execute_dispatch_subcommand

from synodx.interfaces.cli import (
    dispatch_cmd_constants as _dispatch_cmd_constants,
    dispatch_cmd_receipt_quota as _dispatch_cmd_receipt_quota,
    dispatch_cmd_holds as _dispatch_cmd_holds,
    dispatch_cmd_plan_binding as _dispatch_cmd_plan_binding,
    dispatch_cmd_package_select as _dispatch_cmd_package_select,
    dispatch_cmd_local_targets as _dispatch_cmd_local_targets,
    dispatch_cmd_plan_draft as _dispatch_cmd_plan_draft,
    dispatch_cmd_attempt_prep as _dispatch_cmd_attempt_prep,
    dispatch_cmd_attempt_finish as _dispatch_cmd_attempt_finish,
    dispatch_cmd_escalation_prep as _dispatch_cmd_escalation_prep,
    dispatch_cmd_dispatch_loop_core as _dispatch_cmd_dispatch_loop_core,
    dispatch_cmd_dispatch_loop_ext as _dispatch_cmd_dispatch_loop_ext,
    dispatch_cmd_audit_preflight as _dispatch_cmd_audit_preflight,
    dispatch_cmd_audit_seats as _dispatch_cmd_audit_seats,
    dispatch_cmd_audit_telemetry as _dispatch_cmd_audit_telemetry,
    dispatch_cmd_advisory_bridge as _dispatch_cmd_advisory_bridge,
    dispatch_cmd_audit_staging as _dispatch_cmd_audit_staging,
    dispatch_cmd_audit_post_gate as _dispatch_cmd_audit_post_gate,
    dispatch_cmd_audit_runner as _dispatch_cmd_audit_runner,
    dispatch_cmd_entrypoint as _dispatch_cmd_entrypoint,
)
from synodx.runtime.facade_bridge import install_facade_bridge


install_facade_bridge(__name__, (_dispatch_cmd_constants, _dispatch_cmd_receipt_quota, _dispatch_cmd_holds, _dispatch_cmd_plan_binding, _dispatch_cmd_package_select, _dispatch_cmd_local_targets, _dispatch_cmd_plan_draft, _dispatch_cmd_attempt_prep, _dispatch_cmd_attempt_finish, _dispatch_cmd_escalation_prep, _dispatch_cmd_dispatch_loop_core, _dispatch_cmd_dispatch_loop_ext, _dispatch_cmd_audit_preflight, _dispatch_cmd_audit_seats, _dispatch_cmd_audit_telemetry, _dispatch_cmd_advisory_bridge, _dispatch_cmd_audit_staging, _dispatch_cmd_audit_post_gate, _dispatch_cmd_audit_runner, _dispatch_cmd_entrypoint))
