"""Layer 5: read-only 5-axis ``builtin.long_horizon_lookback`` engine & fast Axis 1 probe."""

from __future__ import annotations

import hashlib
import json
import subprocess
import tempfile
import time
from collections.abc import Mapping, Sequence
from pathlib import Path

from synodx.runtime.execution.process_env_policy import runtime_timeout
from synodx.policy.config.layered_config_manager import load_effective_config
from synodx.policy.lifecycle.lookback_contract_policy import (
    COMPLETENESS_MANIFEST_SCHEMA,
    EXIT_PASS,
    LOOKBACK_PLUGIN_ID,
    LOOKBACK_REPORT_SCHEMA,
    VALID_MODES,
    canonical_manifest_digest,
    compute_lookback_exit,
    dedup_lookback_findings,
    evaluate_dogfood_proof_binding,
    make_stable_finding_id,
    summarize_principle_quality,
)
from synodx.runtime.paths import reject_reparse_chain, resolve_project_runtime_dir
from synodx.storage.ledgers.store_locked_json import atomic_write_json

def resolve_lookback_plugin_state(effective_config: Mapping | None, *, in_flight_attempts: int = 0) -> str:
    cfg = effective_config if isinstance(effective_config, Mapping) else {}
    p_cfg = (cfg.get("plugin_configs") or {}).get(LOOKBACK_PLUGIN_ID) if isinstance(cfg.get("plugin_configs"), Mapping) else None
    explicitly_off = isinstance(p_cfg, Mapping) and p_cfg.get("enabled") is False
    enabled = cfg.get("enabled_plugins") or ()
    if not explicitly_off and isinstance(enabled, (list, tuple, set, frozenset)) and LOOKBACK_PLUGIN_ID in enabled:
        return "enabled"
    return "draining" if int(in_flight_attempts or 0) > 0 else "disabled"


def compute_scoped_tree_sha256(project_root: Path | str, rel_paths: Sequence[str] = ()) -> str:
    """Deterministic SHA-256 over regular files under ``rel_paths`` (read-only)."""
    root = Path(project_root).resolve()
    hasher = hashlib.sha256()
    targets: list[Path] = []
    if rel_paths:
        for rel in sorted({str(p).strip().replace("\\", "/") for p in rel_paths if str(p).strip()}):
            cand = root / rel
            if cand.is_file():
                targets.append(cand)
            elif cand.is_dir():
                targets.extend(sorted(p for p in cand.rglob("*") if p.is_file()))
    else:
        for top in ("synodx", "pyproject.toml"):
            cand = root / top
            if cand.is_file():
                targets.append(cand)
            elif cand.is_dir():
                targets.extend(sorted(
                    p for p in cand.rglob("*.py")
                    if "__pycache__" not in p.parts and "dashboard_static" not in p.parts
                ))
    for path in sorted(targets, key=lambda p: p.relative_to(root).as_posix()):
        try:
            reject_reparse_chain(path)
            rel_posix = path.relative_to(root).as_posix()
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            hasher.update(f"{rel_posix}:{digest}\n".encode("utf-8"))
        except (OSError, ValueError):
            continue
    return hasher.hexdigest()


def _git_out(root: Path, *args: str) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), *args],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=runtime_timeout("GIT_INSPECT"), check=False)
        return proc.returncode, proc.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return 1, ""


def _check_kernel_purity(root: Path, *, host_tokens: Sequence[str] = ()) -> tuple[str, list[dict]]:
    findings: list[dict] = []
    pyproject = root / "pyproject.toml"
    is_synodx_repo = (root / "synodx" / "interfaces" / "governance" / "arch_layer_catalog.py").is_file()
    if pyproject.is_file() and is_synodx_repo:
        text = pyproject.read_text(encoding="utf-8", errors="replace")
        if "dependencies = []" not in text:
            findings.append({
                "axis": "a1", "severity": "Blocker", "code": "runtime_dependencies_nonempty",
                "target": "pyproject.toml", "detail": "dependencies must remain []",
            })
    tokens = tuple(t.strip().lower() for t in host_tokens if isinstance(t, str) and t.strip())
    if tokens:
        for layer_dir in ("runtime", "policy", "storage", "orchestration", "telemetry"):
            sub = root / "synodx" / layer_dir
            if not sub.is_dir():
                continue
            for py in sorted(sub.rglob("*.py")):
                if py.name == Path(__file__).name:
                    continue
                body = py.read_text(encoding="utf-8", errors="replace").lower()
                for tok in tokens:
                    if tok in body:
                        findings.append({
                            "axis": "a1", "severity": "Major", "code": "kernel_host_coupling",
                            "target": py.relative_to(root).as_posix(),
                            "detail": f"found host-specific token {tok}",
                        })
    return ("drift" if findings else "pass"), findings


def run_fast_three_principles_check(
    project_root: Path | str,
    *,
    effective_config: Mapping | None = None,
    host_tokens: Sequence[str] = (),
) -> dict:
    """Fast millisecond deterministic Axis 1 probe for the three architectural principles."""
    root = Path(project_root).resolve()
    kernel_status, findings = _check_kernel_purity(root, host_tokens=host_tokens)
    plugin_status = "pass"
    try:
        from synodx.telemetry.bootstrap.domain_role_pack_plugin import load_domain_role_pack
        disabled_cfg = {"enabled_plugins": [], "plugin_configs": {}}
        probe = load_domain_role_pack(root, disabled_cfg)
        if probe.get("state") != "disabled" or probe.get("active") is not False:
            plugin_status = "drift"
            findings.append({
                "axis": "a1", "severity": "Major", "code": "soft_plugin_disabled_probe_failed",
                "target": "domain_roles.pack", "detail": str(probe.get("state")),
            })
    except Exception as exc:
        plugin_status = "drift"
        findings.append({
            "axis": "a1", "severity": "Major", "code": "soft_plugin_import_error",
            "target": "domain_roles.pack", "detail": str(exc),
        })
    lh = (effective_config or {}).get("long_horizon_policy") or {}
    scope = str(lh.get("lookback_trigger_scope") or "milestone_and_long_horizon")
    freedom_status = "pass" if scope != "always" else "drift"
    if freedom_status == "drift":
        findings.append({
            "axis": "a1", "severity": "Major", "code": "intra_task_lookback_scope_always",
            "target": "long_horizon_policy.lookback_trigger_scope",
            "detail": "lookback_trigger_scope=always may block daily single-WP slices",
        })
    audit = summarize_principle_quality(
        thin_hard_kernel=kernel_status,
        pluggable_soft_plugins=plugin_status,
        intra_task_freedom=freedom_status,
        details={"lookback_trigger_scope": scope, "finding_count": len(findings)},
    )
    return {"principle_audit": audit, "findings": findings}


def _axis2_runtime_reconciliation(root: Path, effective: Mapping) -> tuple[dict, list[dict]]:
    rt_dir = resolve_project_runtime_dir(root)
    findings: list[dict] = []
    checked = 0
    corrupt = 0
    for rel in ("project-config.json", "plan-cross-review-ledger.json",
                "handshakes/ledger.json", "handshakes/session-chains.json"):
        target = rt_dir / rel
        if not target.is_file():
            continue
        checked += 1
        try:
            json.loads(target.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeError, ValueError):
            corrupt += 1
            findings.append({
                "axis": "a2", "severity": "Major", "code": "runtime_ledger_corrupt",
                "target": rel, "detail": "failed to parse JSON",
            })
    status = "drift" if corrupt > 0 else ("pass" if checked > 0 else "unverified")
    return {
        "status": status, "checked_ledgers": checked, "corrupt_count": corrupt,
        "effective_mode": str(effective.get("mode") or "observe"),
    }, findings


def _axis4_blackbox_drills(
    root: Path,
    *,
    effective: Mapping | None = None,
    trace_fixtures_dir: Path | None = None,
    in_flight_attempts: int = 0,
) -> tuple[dict, list[dict]]:
    from synodx.telemetry.bootstrap.lookback_trace_drills import (
        LookbackTraceDrillError,
        run_lookback_trace_functional_drills,
    )
    findings: list[dict] = []
    micro_drills = 0
    try:
        from synodx.policy.config.owner_elevation_guard import (
            OwnerElevationError,
            verify_owner_active_elevation,
        )
        micro_drills += 1
        try:
            verify_owner_active_elevation(root, {"auth_source": "loopback_session"}, project_id="drill")
            findings.append({
                "axis": "a4", "severity": "Blocker", "code": "spoofed_auth_source_accepted",
                "target": "owner_elevation_guard", "detail": "must reject caller auth_source",
            })
        except OwnerElevationError:
            pass
        from synodx.telemetry.bootstrap.domain_role_pack_plugin import resolve_domain_role_plugin_state
        micro_drills += 1
        if resolve_domain_role_plugin_state({"enabled_plugins": []}, in_flight_attempts=1) != "draining":
            findings.append({
                "axis": "a4", "severity": "Major", "code": "plugin_draining_drill_failed",
                "target": "domain_roles.pack", "detail": "expected draining with in_flight_attempts=1",
            })
    except Exception as exc:
        findings.append({
            "axis": "a4", "severity": "Major", "code": "blackbox_drill_error",
            "target": "axis4", "detail": str(exc),
        })
    try:
        trace_summary, trace_findings = run_lookback_trace_functional_drills(
            root, effective_config=effective, trace_fixtures_dir=trace_fixtures_dir,
            in_flight_attempts=in_flight_attempts,
        )
        findings.extend(trace_findings)
    except LookbackTraceDrillError:
        raise
    except Exception as exc:
        trace_summary = {"trace_drills_state": "error", "fixtures_run": 0}
        findings.append({
            "axis": "a4", "severity": "Major", "code": "trace_functional_dry_run_error",
            "target": "axis4.trace_drills", "detail": str(exc),
        })
    total_drills = micro_drills + int(trace_summary.get("fixtures_run") or 0)
    return {
        "status": "drift" if findings else "pass",
        "drills_run": total_drills,
        "trace_functional_dry_run": trace_summary,
    }, findings


def _axis5_dogfood_proofs(root, effective, manifest, head_commit, *, bootstrap_first_run):
    if manifest.get("capabilities") or manifest.get("dogfood_proofs"):
        from synodx.telemetry.bootstrap.committed_audit_proof import evaluate_task_manifest
        return evaluate_task_manifest(root, effective, manifest, head_commit)
    live = compute_scoped_tree_sha256(root, manifest.get("scoped_paths") or ())
    results = []
    if bootstrap_first_run and not manifest.get("corrupt"):
        results.append(evaluate_dogfood_proof_binding(
            capability_id="lookback_self_report", artifact_anchor_commit=None,
            proof_anchor_commit=None, head_commit=head_commit,
            is_ancestor_with_empty_diff=False, tree_sha_artifact=None,
            tree_sha_proof=None, tree_sha_live=live, bootstrap_first_run=True,
        ))
    verified = sum(row["verified"] for row in results)
    return dict(status="pass" if verified else "unverified", scoped_tree_sha256=live,
                proof_count=len(results), verified_count=verified, proofs=results), []


def _load_manifest(root: Path, manifest_path: Path | None) -> dict:
    if manifest_path is not None:
        target = Path(manifest_path)
    else:
        cand = root / ".synodx" / "completeness-manifest.json"
        if not cand.exists():
            from synodx.runtime.paths import resolve_git_common_dir
            common = resolve_git_common_dir(root)
            if common and common.name == ".git":
                cand = common.parent / ".synodx" / "completeness-manifest.json"
        reject_reparse_chain(cand)
        if not cand.is_file():
            return {"schema": COMPLETENESS_MANIFEST_SCHEMA, "scoped_paths": [], "dogfood_proofs": []}
        target = cand
    if not target.is_file():
        return {"schema": COMPLETENESS_MANIFEST_SCHEMA, "scoped_paths": [], "dogfood_proofs": []}
    try:
        doc = json.loads(target.read_text(encoding="utf-8-sig"))
        return doc if isinstance(doc, dict) else {"schema": COMPLETENESS_MANIFEST_SCHEMA}
    except (OSError, UnicodeError, ValueError):
        return {"schema": COMPLETENESS_MANIFEST_SCHEMA, "corrupt": True}


def run_long_horizon_lookback(
    project_root: Path | str,
    *,
    mode: str = "fast",
    manifest_path: Path | None = None,
    global_config_path: Path | None = None,
    project_config_path: Path | None = None,
    owner_key_path: Path | None = None,
    bootstrap_first_run: bool = False,
    audit_receipts: Sequence[str | Path] = (),
    trace_fixtures_dir: Path | None = None,
    in_flight_attempts: int = 0,
    write_report: bool = True,
) -> dict:
    """Execute read-only 5-axis lookback audit and optionally persist ``lookback-report/1``."""
    chosen_mode = str(mode or "fast").strip().lower()
    if chosen_mode not in VALID_MODES:
        chosen_mode = "fast"
    root = Path(project_root).resolve()
    eff_view = load_effective_config(
        root, global_config_path=global_config_path,
        project_config_path=project_config_path, owner_key_path=owner_key_path)
    effective = eff_view["effective"]
    _rc, head_commit = _git_out(root, "rev-parse", "HEAD")
    # Explicit receipts are the only input to this branch, including in repositories
    # with a default manifest. Never read or report a digest for that implicit file.
    if audit_receipts and (manifest_path is not None or bootstrap_first_run):
        raise ValueError("audit_receipt_cannot_mix_with_manifest_or_bootstrap")
    manifest = {} if audit_receipts else _load_manifest(root, manifest_path)
    a1 = run_fast_three_principles_check(root, effective_config=effective)
    a2, f2 = _axis2_runtime_reconciliation(root, effective)
    axes: dict[str, dict] = {
        "axis1_contracts_and_principles": {"status": a1["principle_audit"]["overall"], "finding_count": len(a1["findings"])},
        "axis2_runtime_reconciliation": a2,
    }
    all_findings = list(a1["findings"]) + list(f2)
    if chosen_mode == "full":
        from synodx.telemetry.bootstrap.domain_role_pack_plugin import load_domain_role_pack
        role_state = load_domain_role_pack(root, effective)
        axes["axis3_domain_review"] = {
            "status": "pass" if role_state.get("state") in ("disabled", "enabled") else "unverified",
            "domain_role_plugin_state": role_state.get("state"),
            "role_pack_active": bool(role_state.get("active")),
        }
        a4, f4 = _axis4_blackbox_drills(
            root, effective=effective, trace_fixtures_dir=trace_fixtures_dir,
            in_flight_attempts=in_flight_attempts,
        )
        axes["axis4_blackbox_drills"] = a4
        all_findings.extend(f4)
    elif trace_fixtures_dir is not None:
        a4, f4 = _axis4_blackbox_drills(
            root, effective=effective, trace_fixtures_dir=trace_fixtures_dir,
            in_flight_attempts=in_flight_attempts,
        )
        axes["axis4_blackbox_drills"] = a4
        all_findings.extend(f4)
    if audit_receipts:
        from synodx.telemetry.bootstrap.committed_audit_proof import evaluate_audit_receipt_axis
        a5, f5 = evaluate_audit_receipt_axis(root, effective, audit_receipts, head_commit)
    else:
        a5, f5 = _axis5_dogfood_proofs(root, effective, manifest, head_commit,
                                      bootstrap_first_run=bootstrap_first_run)
    axes["axis5_dogfood_proof"] = a5
    all_findings.extend(f5)
    overall, exit_code = compute_lookback_exit(axes, a1["principle_audit"], mode=chosen_mode)
    report = {
        "schema": LOOKBACK_REPORT_SCHEMA,
        "plugin_id": LOOKBACK_PLUGIN_ID,
        "project_id": str(effective.get("project_id") or root.name),
        "mode": chosen_mode,
        "status": overall,
        "exit_code": exit_code,
        "code_anchor_commit": head_commit or None,
        "manifest_digest": None if audit_receipts else canonical_manifest_digest(manifest),
        "generated_at": int(time.time()),
        "principle_alignment": a1["principle_audit"],
        "axes": axes,
        "findings": dedup_lookback_findings(all_findings),
        "bootstrap_first_run": bool(bootstrap_first_run),
    }
    if write_report:
        out_path = resolve_project_runtime_dir(root) / "lookback" / "latest-report.json"
        atomic_write_json(out_path, report, prefix=".lookback-", indent=2, sort_keys=True, trailing_newline=True)
        report["report_path"] = str(out_path)
    return report


def load_latest_lookback_report(project_root: Path | str) -> dict | None:
    """Zero-create read of the latest persisted ``lookback-report/1`` for Dashboard projection."""
    path = resolve_project_runtime_dir(Path(project_root)) / "lookback" / "latest-report.json"
    if not path.is_file():
        return None
    try:
        doc = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, ValueError):
        return {"status": "corrupt", "schema": LOOKBACK_REPORT_SCHEMA}
    return doc if isinstance(doc, dict) else None
