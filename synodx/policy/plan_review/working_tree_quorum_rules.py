"""Layer 2: Unified working-tree 1R eligibility, run-plan binding, seat tiers, and quorum rules."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from synodx.policy.plan_review.plan_shortage import _live_degraded_review_tiers, reviewer_roles, review_group_tiers
from synodx.policy.allocator.allocator_shortage_policy import ADVISORY_SHORTAGE_STRATEGIES
from synodx.policy.allocator.capability_discovery_allocator import ADVISORY_ROLE_RE
from synodx.policy.plan_review.review_scope_cascade_rules import (
    MAJOR_ROLE_MIN_TIERS, classify_seat_row, expected_verdicts_for_role,
    is_advisory_only_code_scope_eligible, is_canonical_review_seat,
    is_canonical_supervisor_seat, is_passing_verdict_for_role,
)
from synodx.policy.plan_review.routine_review_scope_policy import allowed_tiers_for_seat
from synodx.policy.quorum.audit_verdict import match_verdict_line
from synodx.policy.routing.user_selection_policy import UNKNOWN_FAMILY_SENTINELS
from synodx.runtime.evidence.capability_evidence_tiers import (
    CURRENT_TIER_TAXONOMY_VERSION, normalize_capability_tier, resolve_item_taxonomy_version,
)

WT_WAVE_PREFIX, WT_LOGICAL_PREFIX = "wt-run:", "wt-seat:"
NEW_RECEIPT_ONLY_FIELDS = frozenset({
    "run_plan_path", "run_plan_sha256", "required_formal_roles", "shortage_triggered",
    "shortage_strategy", "review_depth", "min_formal_seats", "escalated_to_major",
})
NEW_SEAT_ONLY_FIELDS = frozenset({"wp_receipt_sha256", "tier", "tier_taxonomy_version"})


def working_tree_wave_id(run_id: str) -> str:
    return f"{WT_WAVE_PREFIX}{str(run_id).strip()}"


def working_tree_logical_audit_id(run_id: str, role: str) -> str:
    return f"{WT_LOGICAL_PREFIX}{str(run_id).strip()}:{str(role).strip()}"


def wp_doc_has_strict_run_markers(wp_doc: Mapping | None) -> bool:
    if not isinstance(wp_doc, Mapping):
        return False
    w_id, l_id = wp_doc.get("wave_id"), wp_doc.get("logical_audit_id")
    return (isinstance(w_id, str) and w_id.startswith(WT_WAVE_PREFIX)) or (isinstance(l_id, str) and l_id.startswith(WT_LOGICAL_PREFIX))


def _norm_families(families: Sequence[object] | None) -> list[str] | None:
    if families is None:
        return []
    if isinstance(families, (str, bytes)) or not isinstance(families, Sequence):
        return None
    out = [item.strip().lower() for item in families if isinstance(item, str) and item.strip()]
    return out if len(out) == len(families) and not any(f in UNKNOWN_FAMILY_SENTINELS for f in out) else None


def has_formal_family_collision(formal_families: Sequence[object], author_families: Sequence[object] | None = None) -> bool:
    f_list, a_list = _norm_families(formal_families), (_norm_families(author_families) if author_families is not None else [])
    return True if (f_list is None or a_list is None) else (len(set(f_list)) < len(f_list) or bool(set(f_list) & set(a_list)))


def is_advisory_family_same_origin(advisory_family: object, author_families: Sequence[object] | None, formal_families: Sequence[object]) -> bool:
    if not isinstance(advisory_family, str) or not (adv := advisory_family.strip().lower()) or adv in UNKNOWN_FAMILY_SENTINELS:
        return False
    return adv in (set(_norm_families(author_families) or ()) | set(_norm_families(formal_families) or ()))


def shortage_requires_advisory(shortage_triggered: bool, shortage_strategy: str | None) -> bool:
    return shortage_triggered is True and shortage_strategy in ADVISORY_SHORTAGE_STRATEGIES


def validate_working_tree_shortage_state(
    effective: Mapping | None, *, shortage_triggered: object, shortage_strategy: object, receipt_data: Mapping | None = None,
) -> str | None:
    if type(shortage_triggered) is not bool:
        return "review_receipt_integrity_failed"
    cfg = effective if isinstance(effective, Mapping) else {}
    live_strat = str(cfg.get("audit_quorum_shortage_strategy") or "strict_hold").strip()
    if shortage_triggered is True:
        adv_cnt = cfg.get("advisory_seat_count", 1)
        ok = (isinstance(shortage_strategy, str) and shortage_strategy in ADVISORY_SHORTAGE_STRATEGIES
              and shortage_strategy == live_strat and cfg.get("advisory_seats_enabled", True) is True
              and type(adv_cnt) is int and adv_cnt >= 1)
        return None if ok else "review_receipt_integrity_failed"
    if shortage_strategy is not None:
        return "review_receipt_integrity_failed"
    if isinstance(receipt_data, Mapping):
        qsr, snap = receipt_data.get("quorum_shortage_resolution"), receipt_data.get("shortage_capability_snapshot")
        if (isinstance(qsr, Mapping) and qsr.get("triggered") is True) or (isinstance(snap, Mapping) and bool(snap)):
            return "review_receipt_integrity_failed"
    return None


def is_single_reviewer_scope_eligible(effective: Mapping | None, scope_res: Mapping | None) -> bool:
    cfg = effective if isinstance(effective, Mapping) else {}
    strat = str(cfg.get("audit_quorum_shortage_strategy") or "strict_hold").strip()
    hold_lock = cfg.get("s1_review_mode") not in ("dual_s1", "dual_s1_or_mixed") and strat in ("strict_hold", "hold")
    return bool(
        isinstance(scope_res, Mapping) and not hold_lock
        and scope_res.get("effective_scope") in ("routine", "milestone") and scope_res.get("escalated_to_major") is not True
        and scope_res.get("effective_cross_review_mode") == "on_disagreement" and scope_res.get("min_formal_seats") == 1
    )


def resolve_working_tree_formal_floors(
    effective: Mapping | None, *, formal_roles: Sequence[str], scope_res: Mapping | None = None,
    shortage_triggered: bool = False, shortage_strategy: str | None = None,
) -> tuple[int, int, bool]:
    if validate_working_tree_shortage_state(effective, shortage_triggered=shortage_triggered, shortage_strategy=shortage_strategy) is not None:
        raise ValueError("shortage_state_invalid")
    cfg = effective if isinstance(effective, Mapping) else {}
    strategy = str(cfg.get("audit_quorum_shortage_strategy") or "strict_hold").strip()
    if not shortage_triggered and reviewer_roles(cfg, formal_roles, scope_res):
        return len(formal_roles), 0, False
    if shortage_triggered is False and is_single_reviewer_scope_eligible(cfg, scope_res) and len(formal_roles) == 1 and is_canonical_review_seat(formal_roles[0]):
        return 1, 0, True
    full_rev, full_sup = max(2, int(cfg.get("quorum_min_reviewers", 2))), max(1, int(cfg.get("quorum_min_supervisors", 1)))
    if strategy in ("strict_hold", "hold"):
        return full_rev, full_sup, False
    if shortage_triggered is True and shortage_strategy == "advisory_plus_1r1s":
        return max(1, int(cfg.get("quorum_shortage_min_reviewers", 1))), max(1, int(cfg.get("quorum_shortage_min_supervisors", 1))), False
    return full_rev, full_sup, False


def resolve_legacy_working_tree_formal_floors(effective: Mapping | None) -> tuple[int, int]:
    cfg = effective if isinstance(effective, Mapping) else {}
    if str(cfg.get("audit_quorum_shortage_strategy") or "strict_hold").strip() in ADVISORY_SHORTAGE_STRATEGIES:
        return max(1, int(cfg.get("quorum_shortage_min_reviewers", 1))), max(1, int(cfg.get("quorum_shortage_min_supervisors", 1)))
    return max(2, int(cfg.get("quorum_min_reviewers", 2))), max(1, int(cfg.get("quorum_min_supervisors", 1)))


def extract_verified_wp_seat_tier(
    wp_doc: Mapping, *, exec_seat: Mapping | None = None,
    dispatch_receipt: Mapping | None = None, is_advisory: bool = False,
    require_v2_taxonomy: bool = False,
) -> tuple[str | None, str | None]:
    tier_err = "advisory_tier_invalid" if is_advisory else "wp_receipt_tier_invalid"
    wp_seat = wp_doc.get("seat") if isinstance(wp_doc.get("seat"), Mapping) else {}
    if require_v2_taxonomy and wp_doc.get("tier_taxonomy_version") != CURRENT_TIER_TAXONOMY_VERSION:
        return None, tier_err
    wp_ver = resolve_item_taxonomy_version(wp_doc, default=1)
    raw_tier = wp_seat.get("tier")
    norm_tier = normalize_capability_tier(raw_tier.strip(), taxonomy_version=wp_ver) if isinstance(raw_tier, str) and raw_tier.strip() else None
    if norm_tier is None:
        return None, tier_err
    if isinstance(exec_seat, Mapping) and exec_seat.get("tier") is not None:
        raw_et = exec_seat.get("tier")
        e_ver = resolve_item_taxonomy_version(dispatch_receipt if isinstance(dispatch_receipt, Mapping) else exec_seat, default=wp_ver)
        if not isinstance(raw_et, str) or not raw_et.strip() or normalize_capability_tier(raw_et.strip(), taxonomy_version=e_ver) != norm_tier:
            return None, "wp_receipt_binding_mismatch"
    if "tier" in wp_doc:
        top_t = wp_doc.get("tier")
        if not isinstance(top_t, str) or not top_t.strip() or normalize_capability_tier(top_t.strip(), taxonomy_version=wp_ver) != norm_tier:
            return None, ("advisory_tier_invalid" if is_advisory else "wp_receipt_binding_mismatch")
    if is_advisory:
        if norm_tier != "tier_s1":
            return None, "advisory_tier_invalid"
        for src in (wp_seat, wp_doc, exec_seat):
            if isinstance(src, Mapping) and (("advisory_only" in src and src.get("advisory_only") is not True) or (
                "voting_weight" in src and (type(src.get("voting_weight")) is not int or src.get("voting_weight") != 0)
            )):
                return None, "wp_receipt_binding_mismatch"
    else:
        for src in (wp_seat, wp_doc, exec_seat):
            if isinstance(src, Mapping) and (("advisory_only" in src and src.get("advisory_only") is not False) or (
                "voting_weight" in src and (type(src.get("voting_weight")) is not int or src.get("voting_weight") != 1)
            )):
                return None, "wp_receipt_binding_mismatch"
    return norm_tier, None


def validate_wp_receipt_payload(
    payload: object, *, raw_text: str, raw_sha: str, raw_len: int, role: str, code_anchor: str,
    expected_pool: str, expected_model: str, expected_family: str, expected_profile_id: str,
    expected_wp_id: str | None = None, expected_slice_id: str | None = None,
    expected_dispatch_id: str | None = None, expected_wave_id: str | None = None,
    expected_logical_audit_id: str | None = None, output_block: Mapping | None = None,
    exec_seat: Mapping | None = None, dispatch_receipt: Mapping | None = None, strict_mode: bool = True,
) -> tuple[dict | None, str | None]:
    if not isinstance(payload, Mapping) or payload.get("schema") != "wp-audit-receipt/1":
        return None, "wp_receipt_schema_invalid"
    wp_seat = payload.get("seat") if isinstance(payload.get("seat"), Mapping) else {}
    exp_fam, got_fam = str(expected_family or "").strip().lower(), str(wp_seat.get("family") or "").strip().lower()
    out_bad = isinstance(output_block, Mapping) and (
        ("sha256" in output_block and output_block.get("sha256") != raw_sha)
        or ("bytes" in output_block and output_block.get("bytes") != raw_len)
    )
    if (out_bad or payload.get("code_anchor_commit") != code_anchor or wp_seat.get("role") != role
            or not expected_pool or wp_seat.get("pool") != expected_pool
            or not expected_model or wp_seat.get("model_id") != expected_model
            or not exp_fam or exp_fam in UNKNOWN_FAMILY_SENTINELS or got_fam != exp_fam
            or str(payload.get("raw_receipt_sha256") or "").strip().lower() != raw_sha):
        return None, "wp_receipt_binding_mismatch"
    if strict_mode:
        id_bad = (
            not expected_wp_id or payload.get("wp_id") != expected_wp_id
            or not expected_dispatch_id or payload.get("dispatch_id") != expected_dispatch_id
            or (expected_slice_id is not None and payload.get("slice_id") != expected_slice_id)
            or (expected_wave_id is not None and payload.get("wave_id") != expected_wave_id)
            or (expected_logical_audit_id is not None and payload.get("logical_audit_id") != expected_logical_audit_id)
            or wp_seat.get("profile_id") != expected_profile_id
        )
    else:
        id_bad = (
            (expected_wp_id is not None and payload.get("wp_id") != expected_wp_id)
            or (expected_slice_id is not None and payload.get("slice_id") != expected_slice_id)
            or (expected_dispatch_id is not None and payload.get("dispatch_id") != expected_dispatch_id)
            or (wp_seat.get("profile_id") is not None and wp_seat.get("profile_id") != expected_profile_id)
        )
    if id_bad or (isinstance(exec_seat, Mapping) and exec_seat.get("profile_id") is not None and exec_seat.get("profile_id") != expected_profile_id):
        return None, "wp_receipt_binding_mismatch"
    verdict = payload.get("verdict")
    if not isinstance(verdict, str) or not (v := verdict.strip()):
        return None, "wp_receipt_verdict_missing"
    prefix, role_allowed = expected_verdicts_for_role(role)
    matched = match_verdict_line(raw_text, prefix, role_allowed)
    if v not in role_allowed or matched != v:
        return None, "wp_receipt_binding_mismatch"
    norm_tier, t_err = extract_verified_wp_seat_tier(
        payload, exec_seat=exec_seat, dispatch_receipt=dispatch_receipt,
        is_advisory=bool(ADVISORY_ROLE_RE.fullmatch(role)), require_v2_taxonomy=strict_mode,
    )
    if t_err is not None or norm_tier is None:
        return None, t_err or "wp_receipt_tier_invalid"
    return {"verdict": v, "tier": norm_tier, "tier_taxonomy_version": CURRENT_TIER_TAXONOMY_VERSION, "profile_id": expected_profile_id}, None


def validate_working_tree_seat_tiers(
    seat_rows: Sequence[Mapping], *, effective: Mapping | None, scope_res: Mapping | None = None,
    shortage_triggered: bool = False, shortage_strategy: str | None = None,
) -> tuple[bool, str | None]:
    if (s_err := validate_working_tree_shortage_state(effective, shortage_triggered=shortage_triggered, shortage_strategy=shortage_strategy)) is not None:
        return False, s_err
    role_min_tiers = (
        scope_res.get("effective_audit_role_min_tiers")
        if isinstance(scope_res, Mapping) and isinstance(scope_res.get("effective_audit_role_min_tiers"), Mapping)
        else MAJOR_ROLE_MIN_TIERS
    )
    if not shortage_triggered and (group_check := review_group_tiers(seat_rows, effective, scope_res)) is not None:
        return group_check
    is_deg = shortage_triggered is True and shortage_strategy == "advisory_plus_2r1s_degraded"
    deg_rev = ("tier_s1", *_live_degraded_review_tiers(effective)) if is_deg else ()
    has_s1_rev = False
    for row in seat_rows:
        kind, c_err = classify_seat_row(row)
        if c_err is not None:
            return False, c_err
        role, raw_t = str(row.get("role") or "").strip(), row.get("tier")
        t_err = "advisory_tier_invalid" if kind == "advisory" else "review_receipt_tier_invalid"
        norm_t = normalize_capability_tier(raw_t.strip(), taxonomy_version=resolve_item_taxonomy_version(row, default=CURRENT_TIER_TAXONOMY_VERSION)) if isinstance(raw_t, str) and raw_t.strip() else None
        if norm_t is None or (kind == "advisory" and norm_t != "tier_s1"):
            return False, t_err
        if kind == "advisory":
            continue
        if is_deg:
            if is_canonical_supervisor_seat(role):
                if norm_t != "tier_s1":
                    return False, "review_receipt_tier_invalid"
            elif norm_t not in deg_rev:
                return False, "review_receipt_tier_invalid"
            elif norm_t == "tier_s1":
                has_s1_rev = True
        elif shortage_triggered is True and shortage_strategy == "advisory_plus_1r1s":
            if norm_t != "tier_s1":
                return False, "review_receipt_tier_invalid"
        elif norm_t not in allowed_tiers_for_seat(
            role, role_min_tiers,
            tier_policy=(scope_res.get("effective_tier_policy") if isinstance(scope_res, Mapping) else None),
        ):
            return False, "review_receipt_tier_invalid"
    return (False, "review_receipt_tier_invalid") if (is_deg and not has_s1_rev) else (True, None)


def validate_run_plan_binding(
    effective: Mapping | None, receipt_data: Mapping, run_plan: Mapping,
    verified_all_roles: Sequence[str], verified_formal_roles: Sequence[str],
    *, code_anchor: str, rec_scope: str,
) -> str | None:
    if not isinstance(run_plan, Mapping) or run_plan.get("schema") != "working-tree-audit-run-plan/1":
        return "review_receipt_integrity_failed"
    st_trig, st_strat = run_plan.get("shortage_triggered"), run_plan.get("shortage_strategy")
    if receipt_data.get("shortage_triggered") is not st_trig or receipt_data.get("shortage_strategy") != st_strat:
        return "review_receipt_integrity_failed"
    if (s_err := validate_working_tree_shortage_state(effective, shortage_triggered=st_trig, shortage_strategy=st_strat, receipt_data=receipt_data)) is not None:
        return s_err
    wp_id, slice_id, run_id = run_plan.get("wp_id"), run_plan.get("slice_id"), run_plan.get("run_id")
    if (not all(isinstance(v, str) and v.strip() for v in (wp_id, slice_id, run_id))
            or receipt_data.get("wp_id") != wp_id or receipt_data.get("slice_id") != slice_id
            or receipt_data.get("run_id") != run_id or run_plan.get("code_anchor") != code_anchor
            or run_plan.get("review_scope") != rec_scope or run_plan.get("wave_id") != working_tree_wave_id(run_id)):
        return "review_receipt_integrity_failed"
    plan_authors, rec_authors = _norm_families(run_plan.get("author_families")), _norm_families(receipt_data.get("author_families"))
    if not plan_authors or not rec_authors or sorted(set(plan_authors)) != sorted(set(rec_authors)):
        return "review_receipt_integrity_failed"
    req_f, disp_r, log_ids = run_plan.get("required_formal_roles"), run_plan.get("dispatched_roles"), run_plan.get("logical_audit_ids")
    if (not isinstance(req_f, list) or not req_f or not isinstance(disp_r, list) or not disp_r
            or len(set(req_f)) != len(req_f) or len(set(disp_r)) != len(disp_r)
            or receipt_data.get("required_formal_roles") != req_f or not isinstance(log_ids, Mapping)
            or dict(log_ids) != {r: working_tree_logical_audit_id(run_id, r) for r in disp_r}
            or {r for r in disp_r if not ADVISORY_ROLE_RE.fullmatch(str(r))} != set(req_f)
            or set(verified_formal_roles) != set(req_f) or set(verified_all_roles) != set(disp_r)):
        return "review_receipt_integrity_failed"
    return None


def evaluate_working_tree_entry_quorum(effective: Mapping | None, roles: Sequence[str], *, scope_res: Mapping | None = None) -> None:
    if len(set(roles)) != len(roles):
        raise ValueError("duplicate_audit_roles")
    cfg = effective if isinstance(effective, Mapping) else {}
    if any(ADVISORY_ROLE_RE.fullmatch(str(r)) for r in roles) and cfg.get("advisory_seats_enabled", True) is False:
        raise ValueError("advisory_seats_disabled")
    formal = [str(r) for r in roles if not ADVISORY_ROLE_RE.fullmatch(str(r))]
    if not formal:
        if roles and is_advisory_only_code_scope_eligible(cfg, scope_res):
            return
        raise ValueError("formal_audit_roles_required")
    if any(not (is_canonical_review_seat(r) or is_canonical_supervisor_seat(r)) for r in formal):
        raise ValueError("invalid_audit_seat_role")
    req_rev, req_sup, is_1r = resolve_working_tree_formal_floors(cfg, formal_roles=formal, scope_res=scope_res)
    if len(formal) == 1:
        if not is_canonical_review_seat(formal[0]):
            raise ValueError("single_reviewer_must_be_review_role" if is_single_reviewer_scope_eligible(cfg, scope_res) else "insufficient_formal_audit_roles")
        if not is_1r:
            raise ValueError("insufficient_formal_audit_roles")
        return
    if sum(1 for r in formal if is_canonical_review_seat(r)) < req_rev or sum(1 for r in formal if is_canonical_supervisor_seat(r)) < req_sup:
        raise ValueError("insufficient_formal_audit_roles")


def _count_passing_and_shortage_adv(
    formal_rows: Sequence[Mapping], adv_rows: Sequence[Mapping], *, require_ok_flag: bool,
    shortage_triggered: bool, shortage_strategy: str | None, authors: Sequence[object] | None, formal_fams: Sequence[str],
) -> tuple[int, int, bool, bool]:
    def _row_pass(r: Mapping) -> bool:
        return (not require_ok_flag or r.get("ok") is True) and is_passing_verdict_for_role(str(r.get("role") or ""), str(r.get("verdict") or ""))
    rev_ok = sum(1 for r in formal_rows if is_canonical_review_seat(str(r.get("role") or "")) and _row_pass(r))
    sup_ok = sum(1 for r in formal_rows if is_canonical_supervisor_seat(str(r.get("role") or "")) and _row_pass(r))
    all_formal_ok = all(_row_pass(r) for r in formal_rows)
    adv_ok = all(_row_pass(r) for r in adv_rows)
    if shortage_requires_advisory(shortage_triggered, shortage_strategy):
        same_ok = [r for r in adv_rows if _row_pass(r) and is_advisory_family_same_origin(r.get("family"), authors, formal_fams)]
        adv_ok = adv_ok and len(same_ok) >= 1 and len(same_ok) == len(adv_rows)
    return rev_ok, sup_ok, all_formal_ok, adv_ok


def evaluate_working_tree_result_quorum(
    effective: Mapping | None, seat_rows: Sequence[Mapping], authors: Sequence[str], *,
    scope_res: Mapping | None = None, shortage_triggered: bool = False, shortage_strategy: str | None = None,
) -> tuple[bool, list[str], bool, str | None]:
    formal_rows, adv_rows, seen = [], [], set()
    for row in seat_rows:
        kind, c_err = classify_seat_row(row)
        role = str(row.get("role") or "").strip() if isinstance(row, Mapping) else ""
        if c_err is not None or role in seen:
            return False, [], False, c_err or "duplicate_audit_roles"
        seen.add(role)
        (adv_rows if kind == "advisory" else formal_rows).append(row)
    formal_fams = [str(r["family"]).strip().lower() for r in formal_rows if isinstance(r.get("family"), str) and r["family"].strip()]
    distinct_formal, collision = sorted(set(formal_fams)), has_formal_family_collision(formal_fams, authors)
    if (s_err := validate_working_tree_shortage_state(effective, shortage_triggered=shortage_triggered, shortage_strategy=shortage_strategy)) is not None:
        return False, distinct_formal, collision, s_err
    if not formal_rows and is_advisory_only_code_scope_eligible(effective, scope_res):
        t_ok, t_err = validate_working_tree_seat_tiers(seat_rows, effective=effective, scope_res=scope_res)
        a_ok = bool(adv_rows) and all(r.get("ok") is True and str(r.get("verdict") or "").strip().upper() in ("PASS", "CLEAR") for r in adv_rows)
        return bool(t_ok and a_ok), [], False, (None if (t_ok and a_ok) else t_err)
    req_rev, req_sup, is_1r = resolve_working_tree_formal_floors(
        effective, formal_roles=[str(r.get("role") or "").strip() for r in formal_rows],
        scope_res=scope_res, shortage_triggered=shortage_triggered, shortage_strategy=shortage_strategy)
    tiers_ok, tier_err = validate_working_tree_seat_tiers(seat_rows, effective=effective, scope_res=scope_res, shortage_triggered=shortage_triggered, shortage_strategy=shortage_strategy)
    rev_ok, sup_ok, all_formal_ok, adv_ok = _count_passing_and_shortage_adv(
        formal_rows, adv_rows, require_ok_flag=True, shortage_triggered=shortage_triggered,
        shortage_strategy=shortage_strategy, authors=authors, formal_fams=formal_fams)
    quorum_ok = len(formal_rows) >= (1 if is_1r else 2) and len(distinct_formal) == len(formal_rows) and not collision and tiers_ok and rev_ok >= req_rev and sup_ok >= req_sup and adv_ok and all_formal_ok
    return quorum_ok, distinct_formal, collision, (None if quorum_ok else tier_err)


def evaluate_handshake_receipt_quorum(
    effective: Mapping | None, data: Mapping, v_formal: Sequence[Mapping], v_adv: Sequence[Mapping], *,
    scope_res: Mapping, run_plan: Mapping | None, strict_mode: bool, any_hold: bool, any_adv_hold: bool,
) -> tuple[bool, str | None]:
    eff_authors, fams = (run_plan["author_families"] if run_plan is not None else data.get("author_families")), [str(r["family"]) for r in v_formal]
    if has_formal_family_collision(fams, eff_authors):
        return False, "review_receipt_integrity_failed"
    st_trig, st_strat = (bool(run_plan["shortage_triggered"]) if run_plan is not None else False), (run_plan.get("shortage_strategy") if run_plan is not None else None)
    tiers_ok, tier_err = validate_working_tree_seat_tiers([*v_formal, *v_adv], effective=effective, scope_res=scope_res, shortage_triggered=st_trig, shortage_strategy=st_strat)
    if not tiers_ok:
        return False, tier_err or "review_receipt_tier_invalid"
    if strict_mode:
        try:
            req_rev, req_sup, is_1r = resolve_working_tree_formal_floors(effective, formal_roles=run_plan["required_formal_roles"], scope_res=scope_res, shortage_triggered=st_trig, shortage_strategy=st_strat)
        except ValueError:
            return False, "review_receipt_integrity_failed"
    else:
        req_rev, req_sup, is_1r = *resolve_legacy_working_tree_formal_floors(effective), False
    rev_pass, sup_pass, all_f_ok, adv_ok = _count_passing_and_shortage_adv(
        v_formal, v_adv, require_ok_flag=False, shortage_triggered=st_trig,
        shortage_strategy=st_strat, authors=eff_authors, formal_fams=fams,
    )
    passed_core = bool(data.get("all_passed") is True and all_f_ok and not any_hold and adv_ok and not any_adv_hold)
    quorum_passed = (passed_core and len(v_formal) == 1 and v_formal[0]["verdict"] == "PASS") if is_1r else (passed_core and rev_pass >= req_rev and sup_pass >= req_sup)
    return (False, "review_receipt_quorum_incomplete") if (data.get("all_passed") is True and not quorum_passed) else (quorum_passed, None)
