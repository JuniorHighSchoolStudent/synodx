"""Layer 2: thin compatibility facade for the plan cross-review policy package.

Pure policy re-exports only: all 69 baseline symbols are owned by the five
``synodx.policy.plan_review_*`` modules and re-exported with strict identity.
"""

from __future__ import annotations

from .policy.plan_review_convergence import (
    _author_resolved_finding,
    _collect_plan_findings,
    _explicit_retracted_ids,
    _finding_id_from,
    _ordered_unique,
    _owner_resolution_covers,
    _owner_resolution_records,
    _submissions_by_seat,
    evaluate_plan_convergence,
    normalize_owner_resolution,
)
from .policy.plan_review_policy_primitives import (
    ALLOWED_OWNER_RESOLUTION_ACTIONS,
    ALLOWED_TRANSITIONS,
    CROSS_REVIEW_MODES,
    PLAN_APPROVAL_RECEIPT_SCHEMA,
    PLAN_REVIEW_SCHEMA,
    PLAN_STATES,
    SEMANTIC_ANCHOR_SCHEMA,
    TERMINAL_STATES,
    VALID_ADVISORY_VERDICTS,
    VALID_ROLES,
    VALID_SEVERITIES,
    VALID_STANCES,
    VALID_VERDICTS,
    PlanCrossReviewPolicyError,
    _AUDITOR_TIERS,
    _HEX40,
    _HEX64,
    _RETRACTION_FIELDS,
    _RESOLVED_WORDS,
    _ROSTER_INTENT_DECLARERS,
    _SEALED_STATES,
    _canonical_audit_tier,
    _fail,
    _record_audit_tier,
    _record_taxonomy_version,
    _require_hex,
    _require_mapping,
    _require_string_list,
    _require_text,
    _require_text_list,
    is_advisory_seat_role,
    normalize_finding,
    reject_advisory_in_formal_seat,
    validate_state_transition,
)
from .policy.plan_review_r2_submissions import (
    _cross_exam_author,
    _normalize_cross_examinations,
    _normalize_r2_new_findings,
    _r1_context,
    _validate_r2_family,
    normalize_r2_submission,
)
from .policy.plan_review_submissions import (
    _normalize_roster_intent,
    normalize_advisory_submission,
    normalize_r1_submission,
    normalize_semantic_anchor,
    should_trigger_r2,
)
from .policy.plan_review_visibility_and_seats import (
    _advisor_blind_projection,
    _assignment_identity,
    _blind_progress_projection,
    _candidate_tier,
    _default_min_tier,
    _pick_replacement,
    _record_advisory_submissions,
    _record_r1_submissions,
    _resolve_min_tier,
    _reviewer_blind_projection,
    _viewer_sealed_projection,
    is_r1_actually_sealed,
    round_visibility,
    select_cross_review_seats,
)
