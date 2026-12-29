"""Layer 3 report builders for Pareto, shadow replay, full-candidate replay, and calibration."""

from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from pathlib import Path

from synodx.policy.routing.full_candidate_replay import (
    calibrate_cost_tolerance_band,
    evaluate_full_candidate_replay,
)
from synodx.policy.routing.online_calibration_policy import evaluate_online_calibration
from synodx.policy.routing.pareto_harness_tax import (
    _cost_sample,
    evaluate_pareto_calibration,
    evaluate_shadow_replay,
    resolve_default_now_ts,
)
from synodx.storage.analytics.analytics_pricing_catalog import resolve_local_pricing_context
from synodx.storage.analytics.analytics_telemetry_read import load_dispatch_telemetry


def load_effective_and_pricing(
    project_root: str | Path,
    *,
    global_config_path: Path | None = None,
    project_config_path: Path | None = None,
) -> tuple[dict, dict, Mapping | None]:
    """Load effective layered config, local pricing-catalog/1 context, and public prior."""
    effective: dict = {}
    try:
        from synodx.policy.config.layered_config_manager import load_effective_config
        view = load_effective_config(
            Path(project_root), global_config_path=global_config_path,
            project_config_path=project_config_path)
        if isinstance(view, Mapping) and isinstance(view.get("effective"), Mapping):
            effective = dict(view["effective"])
    except Exception:
        effective = {}
    pricing_ctx = resolve_local_pricing_context(
        project_root, effective=effective,
        global_config_path=global_config_path, project_config_path=project_config_path)
    prior = None
    if effective.get("public_prior_path") is not None:
        try:
            from synodx.policy.routing.cost_quota_policy import load_public_prior
            prior = load_public_prior(
                Path(project_root), effective.get("public_prior_path"),
                allowed_import_roots=effective.get("allowed_import_roots") or ())
        except Exception:
            prior = None
    return effective, pricing_ctx, prior


def prepare_enriched_analytics_records(
    project_root: str | Path,
    *,
    report_records_fn,
    enrich_records_fn,
    since_ts: int | None,
    slice_id: str | None,
    window_days: int | float | None,
    now_ts: int | None,
    project_id: str | None,
    dispatch_slice_map: Mapping[str, str] | None,
    global_config_path: Path | None = None,
    project_config_path: Path | None = None,
) -> tuple[list[dict], int, dict, dict, Mapping | None]:
    """Load telemetry records and enrich unknown-cost rows via local pricing-catalog/1."""
    records, _cutoff = report_records_fn(
        project_root, since_ts=since_ts, slice_id=slice_id,
        window_days=window_days, now_ts=now_ts, state_dir=None, telemetry_path=None,
        project_id=project_id, dispatch_slice_map=dispatch_slice_map)
    try:
        _raw, corrupt = load_dispatch_telemetry(
            project_root, window_days=window_days, now_ts=now_ts, project_id=project_id)
    except Exception:
        corrupt = 0
    effective, pricing_ctx, prior = load_effective_and_pricing(
        project_root, global_config_path=global_config_path,
        project_config_path=project_config_path)
    if pricing_ctx["pricing_table"] or prior is not None:
        enriched, _meta = enrich_records_fn(
            records, pricing_table=pricing_ctx["pricing_table"],
            prior=prior, allow_prior_fallback=pricing_ctx["allow_prior_fallback"])
        records = [
            (orig if _cost_sample(orig) is not None and _cost_sample(new) is None else new)
            for orig, new in zip(records, enriched)
        ]
    return records, corrupt, effective, pricing_ctx, prior


def build_pareto_or_shadow_impl(
    project_root: str | Path,
    *,
    evaluator,
    with_now: bool,
    report_records_fn,
    enrich_records_fn,
    since_ts: int | None = None,
    slice_id: str | None = None,
    window_days: int | float | None = None,
    project_id: str | None = None,
    dispatch_slice_map: Mapping[str, str] | None = None,
    now_ts: int | None = None,
    global_config_path: Path | None = None,
    project_config_path: Path | None = None,
) -> dict:
    records, corrupt, _eff, pricing_ctx, _prior = prepare_enriched_analytics_records(
        project_root, report_records_fn=report_records_fn,
        enrich_records_fn=enrich_records_fn, since_ts=since_ts, slice_id=slice_id,
        window_days=window_days, now_ts=(now_ts if with_now else None),
        project_id=project_id, dispatch_slice_map=dispatch_slice_map,
        global_config_path=global_config_path, project_config_path=project_config_path)
    if with_now:
        effective_now = (resolve_default_now_ts(records, int(time.time()))
                         if now_ts is None else int(now_ts))
        payload = evaluator(records, now_ts=effective_now)
    else:
        payload = evaluator(records)
    payload["corrupt_record_count"] = corrupt
    payload["pricing_catalog_status"] = pricing_ctx["pricing_catalog_status"]
    payload["pricing_catalog_digest"] = pricing_ctx["pricing_catalog_digest"]
    return payload


def build_full_candidate_replay_impl(
    project_root: str | Path,
    *,
    report_records_fn,
    enrich_records_fn,
    candidates: Sequence[Mapping] | None = None,
    since_ts: int | None = None,
    slice_id: str | None = None,
    window_days: int | float | None = None,
    project_id: str | None = None,
    dispatch_slice_map: Mapping[str, str] | None = None,
    global_config_path: Path | None = None,
    project_config_path: Path | None = None,
) -> dict:
    records, corrupt, effective, pricing_ctx, prior = prepare_enriched_analytics_records(
        project_root, report_records_fn=report_records_fn,
        enrich_records_fn=enrich_records_fn, since_ts=since_ts, slice_id=slice_id,
        window_days=window_days, now_ts=None, project_id=project_id,
        dispatch_slice_map=dispatch_slice_map,
        global_config_path=global_config_path, project_config_path=project_config_path)
    payload = evaluate_full_candidate_replay(
        records, candidates=candidates, effective_config=effective,
        pricing_table=pricing_ctx["pricing_table"], public_prior=prior)
    payload["corrupt_record_count"] = corrupt
    payload["pricing_catalog_status"] = pricing_ctx["pricing_catalog_status"]
    payload["pricing_catalog_digest"] = pricing_ctx["pricing_catalog_digest"]
    return payload


def build_scheduler_v2_calibration_impl(
    project_root: str | Path,
    *,
    report_records_fn,
    enrich_records_fn,
    candidates: Sequence[Mapping] | None = None,
    since_ts: int | None = None,
    slice_id: str | None = None,
    window_days: int | float | None = None,
    project_id: str | None = None,
    dispatch_slice_map: Mapping[str, str] | None = None,
    now_ts: int | None = None,
    global_config_path: Path | None = None,
    project_config_path: Path | None = None,
) -> dict:
    records, corrupt, effective, pricing_ctx, prior = prepare_enriched_analytics_records(
        project_root, report_records_fn=report_records_fn,
        enrich_records_fn=enrich_records_fn, since_ts=since_ts, slice_id=slice_id,
        window_days=window_days, now_ts=now_ts, project_id=project_id,
        dispatch_slice_map=dispatch_slice_map,
        global_config_path=global_config_path, project_config_path=project_config_path)
    effective_now = (resolve_default_now_ts(records, int(time.time()))
                     if now_ts is None else int(now_ts))
    online = evaluate_online_calibration(
        records, now_ts=effective_now,
        policy=effective.get("online_calibration_policy"))
    band = calibrate_cost_tolerance_band(
        records, candidates=candidates, effective_config=effective,
        pricing_table=pricing_ctx["pricing_table"], public_prior=prior)
    return {
        "schema": "scheduler-v2-calibration/1",
        "read_only": True,
        "advisory_only": True,
        "now_ts": effective_now,
        "corrupt_record_count": corrupt,
        "pricing_catalog_status": pricing_ctx["pricing_catalog_status"],
        "pricing_catalog_digest": pricing_ctx["pricing_catalog_digest"],
        "pricing_catalog_error": pricing_ctx["pricing_catalog_error"],
        "online_calibration": online,
        "tolerance_band_calibration": band,
    }


__all__ = [
    "build_full_candidate_replay_impl",
    "build_pareto_or_shadow_impl",
    "build_scheduler_v2_calibration_impl",
    "evaluate_pareto_calibration",
    "evaluate_shadow_replay",
    "load_effective_and_pricing",
    "prepare_enriched_analytics_records",
]
