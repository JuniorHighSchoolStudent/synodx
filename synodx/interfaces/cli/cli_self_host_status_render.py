"""Layer 6: Markdown rendering and retest diagnostics for self-host pool status."""

from __future__ import annotations

from collections.abc import Mapping

from synodx.orchestration.dispatch.seat_catalog_and_targets import (
    _classify_tier,
    _expected_fingerprints,
    build_selection_catalog,
)
from synodx.runtime.evidence.capability_evidence_ledger import plan_retests


def compute_status_expected_fingerprints(
    models_by_pool: Mapping,
    executors,
    selection_policy: Mapping,
    evidence_policy: Mapping,
    prior,
) -> dict:
    """Build expected (v2 + safe v1 fallback) fingerprint specs across discovered models."""
    overrides = (selection_policy or {}).get("model_tier_overrides") or {}
    wanted: list[dict] = []
    for pool, rows in (models_by_pool or {}).items():
        for raw in rows or ():
            cat = build_selection_catalog([dict(raw, pool=pool)])
            if not cat:
                continue
            prof = cat[0]
            tier = _classify_tier(prof, overrides, prior)
            if tier is None:
                continue
            for ev_tier in ("verified_isolated_write", "verified_readonly_invocation"):
                wanted.append({
                    "pool": pool,
                    "model": prof["model_id"],
                    "evidence_tier": ev_tier,
                })
    fps, _conflicts = _expected_fingerprints(wanted, executors, evidence_policy)
    return fps or {}


def summarize_readonly_retest_reasons(
    project_root,
    models_by_pool: Mapping,
    expected_fps: Mapping,
    evidence_policy: Mapping,
    *,
    now_ts: int,
    blocked_by_pool: Mapping[str, set[str]],
) -> tuple[dict[str, int], dict[str, dict[str, int]]]:
    """Count readonly retest reasons overall and per pool for healthy candidate models."""
    wanted: list[tuple[str, str, str]] = []
    for pool, rows in (models_by_pool or {}).items():
        blocked = blocked_by_pool.get(pool, set())
        for raw in rows or ():
            model_id = str(raw.get("model_id") or "").strip()
            if not model_id or model_id in blocked or raw.get("default_auto_call_disabled") is True:
                continue
            wanted.append((pool, model_id, "verified_readonly_invocation"))
    planned = plan_retests(
        project_root,
        wanted,
        now_ts=now_ts,
        policy=evidence_policy,
        expected_fingerprints=expected_fps,
    )
    totals: dict[str, int] = {}
    by_pool: dict[str, dict[str, int]] = {}
    for item in planned:
        reason = str(item.get("reason") or "missing")
        pool = str(item.get("pool") or "")
        totals[reason] = totals.get(reason, 0) + 1
        p_bucket = by_pool.setdefault(pool, {})
        p_bucket[reason] = p_bucket.get(reason, 0) + 1
    return totals, by_pool


def render_self_host_status_markdown(payload: Mapping) -> str:
    """Render two-tier cached vs probe-ready status and retest reason diagnostics."""
    readiness = payload.get("self_host_readiness") or {}
    alignment = payload.get("model_alignment") or {}
    ready_exec = readiness.get("ready_exec_pools") or ()
    ready_ro = readiness.get("ready_readonly_audit_pools") or ()
    probe_ro = readiness.get("probeable_readonly_audit_pools") or ()
    reasons = readiness.get("readonly_retest_reasons") or {}
    reason_summary = (
        ", ".join(f"{k}={v}" for k, v in sorted(reasons.items()) if v)
        or "none"
    )
    lines = [
        f"# SynodX Self-Host Status: {payload.get('project_id')}",
        "",
        f"- Matrix models: `{payload.get('matrix_model_count')}` (synced: `{payload.get('matrix_synced')}`)",
        f"- Model alignment: `{alignment.get('aligned')}` (policy changed: {alignment.get('config_changed')}, "
        f"missing: {len(alignment.get('missing', []))}, not observed: {len(alignment.get('not_observed', []))}, "
        f"changed: {len(alignment.get('changed', {}))}, unresolved: {len(alignment.get('unresolved', {}))})",
        f"- Ready exec pools ({len(ready_exec)}): `{', '.join(ready_exec) or 'none'}`",
        f"- Ready readonly audit pools ({len(ready_ro)}): `{', '.join(ready_ro) or 'none'}`",
        f"- Probe-ready readonly audit pools ({len(probe_ro)}): `{', '.join(probe_ro) or 'none'}`",
        f"- Readonly retest reasons: `{reason_summary}`",
        f"- Ready audit families: `{', '.join(readiness.get('ready_audit_families') or ()) or 'none'}`",
        f"- Cross-family audit ready: `{readiness.get('cross_family_audit_ready')}` "
        f"(probe-ready: `{readiness.get('cross_family_audit_probe_ready', readiness.get('cross_family_audit_ready'))}`)",
        "",
        "| Pool | Enabled | Work | Readonly (Cached / Probe) | Families | Exhausted | Cooldowns |",
        "|---|---|---|---|---|---|---|",
    ]
    for row in payload.get("pools") or ():
        ro_cell = f"`{row['ready_for_readonly_audit']}` / `{row.get('probeable_for_readonly_audit', False)}`"
        lines.append(
            f"| `{row['pool']}` | `{row['enabled']}` | `{row['ready_for_work']}` "
            f"| {ro_cell} | `{','.join(row['families']) or '-'}` "
            f"| `{','.join(row['quota_exhausted_models']) or '-'}` | `{row['active_cooldown_count']}` |"
        )
    return "\n".join(lines) + "\n"
