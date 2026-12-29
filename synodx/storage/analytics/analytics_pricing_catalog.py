"""Local pricing catalog resolution for analytics and cost reports (Layer 3)."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from synodx.policy.routing.cost_quota_policy import PRICING_CATALOG_FILENAME, CostQuotaPolicyError, load_pricing_catalog, merge_pricing_tables
from synodx.runtime.paths import resolve_project_runtime_dir
from synodx.storage.ledgers.store_locked_json import canonical_digest


def _optional_str(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _slice_effective_pricing_table(effective: Mapping) -> Mapping | None:
    for key in ("model_pricing_table", "model_pricing", "pricing_table", "pricing"):
        value = effective.get(key)
        if isinstance(value, Mapping):
            return value
    policy = effective.get("cost_quota_policy")
    if isinstance(policy, Mapping):
        for key in ("model_pricing_table", "model_pricing", "pricing"):
            value = policy.get(key)
            if isinstance(value, Mapping):
                return value
    return None


def _load_local_pricing_catalog(
    root: Path,
    *,
    global_dir: Path | None = None,
    catalog_path: str | Path | None = None,
    allowed_import_roots=(),
) -> tuple[dict | None, str, str | None]:
    """Load local pricing-catalog.json with strict directory confinement."""
    candidates: list[tuple[Path, str | Path, tuple]] = []
    if catalog_path is not None:
        candidates.append((root, catalog_path, tuple(allowed_import_roots or ())))
    else:
        try:
            runtime_dir = resolve_project_runtime_dir(root).resolve()
            candidates.append((runtime_dir, runtime_dir / PRICING_CATALOG_FILENAME, ()))
        except (OSError, ValueError):
            pass
        try:
            catalog_global = (
                Path(global_dir) if global_dir is not None else Path.home() / ".synodx"
            ).resolve()
            candidates.append((catalog_global, catalog_global / PRICING_CATALOG_FILENAME, ()))
        except (OSError, ValueError):
            pass

    for base_root, candidate, allowed in candidates:
        if catalog_path is None:
            try:
                if not Path(candidate).is_file():
                    continue
            except OSError:
                continue
        try:
            loaded = load_pricing_catalog(base_root, candidate, allowed_import_roots=allowed)
        except (CostQuotaPolicyError, OSError, ValueError) as exc:
            code = getattr(exc, "code", None) or "pricing_catalog_invalid"
            return None, "load_error", str(code)
        if loaded is None:
            return None, "not_configured", None
        return loaded, "loaded", None
    return None, "not_configured", None


def _merge_validated_pricing_sources(
    inline_table: Mapping | None,
    policy_table: Mapping | None,
    catalog_table: Mapping | None,
) -> tuple[dict, bool, str | None]:
    """Validate each source independently and merge high-to-low priority."""
    valid_sources: list[Mapping] = []
    catalog_failed = False
    catalog_error: str | None = None
    for candidate in (inline_table, policy_table, catalog_table):
        if candidate is None:
            continue
        try:
            merge_pricing_tables(candidate)
        except (CostQuotaPolicyError, ValueError) as exc:
            if candidate is catalog_table:
                catalog_failed = True
                catalog_error = str(getattr(exc, "code", None) or "pricing_catalog_invalid")
            continue
        valid_sources.append(candidate)
    if not valid_sources:
        return {}, catalog_failed, catalog_error
    return merge_pricing_tables(*valid_sources), catalog_failed, catalog_error


def resolve_local_pricing_context(
    project_root: str | Path,
    *,
    effective: Mapping | None = None,
    global_config_path: str | Path | None = None,
    project_config_path: str | Path | None = None,
    policy_file: Mapping | None = None,
    catalog_path: str | Path | None = None,
) -> dict:
    """Resolve merged local pricing table with strict global_dir isolation."""
    del project_config_path
    root = Path(project_root)
    global_dir = Path(global_config_path).parent if global_config_path is not None else None
    if policy_file is None:
        from synodx.storage.ledgers.store_cost_quota_ledger import load_cost_quota_policy_file
        try:
            policy_file = load_cost_quota_policy_file(root, global_dir=global_dir)
        except (OSError, ValueError):
            policy_file = None
    policy = policy_file.get("policy") if isinstance(policy_file, Mapping) else None
    policy_table = (
        policy.get("model_pricing_table")
        if isinstance(policy, Mapping) and isinstance(policy.get("model_pricing_table"), Mapping)
        else None
    )
    inline_table = _slice_effective_pricing_table(effective) if isinstance(effective, Mapping) else None
    allowed_roots = (effective.get("allowed_import_roots") or ()) if isinstance(effective, Mapping) else ()
    effective_catalog_path = (
        _optional_str(effective.get("pricing_catalog_path"))
        if catalog_path is None and isinstance(effective, Mapping)
        else catalog_path
    )
    catalog_table, catalog_status, catalog_error = _load_local_pricing_catalog(
        root,
        global_dir=global_dir,
        catalog_path=effective_catalog_path,
        allowed_import_roots=allowed_roots,
    )
    merged, merge_cat_failed, merge_cat_err = _merge_validated_pricing_sources(
        inline_table, policy_table, catalog_table
    )
    if merge_cat_failed:
        catalog_status = "load_error"
        catalog_error = merge_cat_err
    allow_prior_fallback = catalog_status != "load_error"
    digest = (
        canonical_digest(catalog_table)
        if catalog_status == "loaded" and isinstance(catalog_table, Mapping)
        else None
    )
    return {
        "pricing_table": merged,
        "pricing_catalog_status": catalog_status,
        "pricing_catalog_error": catalog_error,
        "allow_prior_fallback": allow_prior_fallback,
        "pricing_catalog_digest": digest,
    }


def _load_slice_pricing_context(
    project_root,
    *,
    global_config_path: str | Path | None = None,
    project_config_path: str | Path | None = None,
) -> tuple[Mapping | None, Mapping | None, bool]:
    """Fail-safe load of merged local pricing table and public prior for slice stats."""
    effective: Mapping | None = None
    try:
        from synodx.policy.config.layered_config_manager import load_effective_config
        view = load_effective_config(
            Path(project_root),
            global_config_path=global_config_path,
            project_config_path=project_config_path,
        )
        candidate = view.get("effective") if isinstance(view, Mapping) else None
        if isinstance(candidate, Mapping):
            effective = candidate
    except Exception:
        effective = None
    pricing_ctx = resolve_local_pricing_context(
        project_root,
        effective=effective,
        global_config_path=global_config_path,
        project_config_path=project_config_path,
    )
    prior = None
    if isinstance(effective, Mapping) and effective.get("public_prior_path") is not None:
        try:
            from synodx.policy.routing.cost_quota_policy import load_public_prior
            prior = load_public_prior(
                Path(project_root), effective.get("public_prior_path"),
                allowed_import_roots=effective.get("allowed_import_roots") or ())
        except Exception:
            prior = None
    return pricing_ctx["pricing_table"], prior, pricing_ctx["allow_prior_fallback"]
