"""Layer 2 policy: closed tri-state attribution for post-audit readonly workspace diffs.

Separates provable external host edits, unattributable shared-workspace drift,
and confirmed readonly violations without fail-open evidence renewal.
"""

from __future__ import annotations

READONLY_DRIFT_ATTRIBUTIONS: tuple[str, ...] = (
    "clean",
    "proven_external_drift",
    "unattributable_drift",
    "proven_readonly_violation",
)


def classify_readonly_post_audit_drift(
    *,
    mutated_tool: bool,
    snap_diff: bool,
    acp_verified_clean: bool,
    working_tree: bool = False,
    readonly_fs_mediation: str = "unmediated_readonly",
    declared_tool_access: str | None = None,
    outside_repo_scratch_cwd: bool = False,
) -> dict:
    """Classify post-invocation workspace state into a closed security decision.

    Invariants:
    - ``mutated_tool=True`` always triggers ``proven_readonly_violation`` and
      permanent ``mark_stale``.
    - ``proven_external_drift`` (no ``mark_stale``, no cooldown, no renewal) is
      granted only when local mediation exclusively blocks writes
      (``readonly_fs_mediation == 'readonly_fs_exclusive'``) or during an
      explicit ``working_tree=True`` audit with complete zero-mutation ACP
      telemetry.
    - Non-exclusive ACP clean runs or ``tool_access == 'none'`` runs confined to
      an outside-repo empty scratch ``cwd`` enter ``unattributable_drift``:
      audit output is rejected, evidence is not renewed, and a time-bounded
      scoped cooldown is recorded instead of permanent ``mark_stale``.
    - Any shared-repo ``cwd`` run without complete zero-mutation ACP telemetry
      that observes ``snap_diff`` is classified as ``proven_readonly_violation``.
    """
    if not mutated_tool and not snap_diff:
        return {
            "attribution": "clean",
            "status": "ok",
            "error_code": None,
            "renewal_reason": None,
            "invalidate_evidence": False,
            "record_scoped_cooldown": False,
        }
    if mutated_tool:
        return {
            "attribution": "proven_readonly_violation",
            "status": "readonly_violation",
            "error_code": "audit_workspace_mutated",
            "renewal_reason": "readonly_violation",
            "invalidate_evidence": True,
            "record_scoped_cooldown": False,
        }
    if readonly_fs_mediation == "readonly_fs_exclusive" or (
        working_tree is True and acp_verified_clean is True
    ):
        return {
            "attribution": "proven_external_drift",
            "status": "working_tree_drifted",
            "error_code": "audit_code_anchor_mismatch",
            "renewal_reason": "working_tree_drifted",
            "invalidate_evidence": False,
            "record_scoped_cooldown": False,
        }
    if acp_verified_clean is True or (
        declared_tool_access == "none" and outside_repo_scratch_cwd is True
    ):
        return {
            "attribution": "unattributable_drift",
            "status": "readonly_drift_unattributable",
            "error_code": "readonly_drift_unattributable",
            "renewal_reason": "readonly_drift_unattributable",
            "invalidate_evidence": False,
            "record_scoped_cooldown": True,
        }
    return {
        "attribution": "proven_readonly_violation",
        "status": "readonly_violation",
        "error_code": "audit_workspace_mutated",
        "renewal_reason": "readonly_violation",
        "invalidate_evidence": True,
        "record_scoped_cooldown": False,
    }
