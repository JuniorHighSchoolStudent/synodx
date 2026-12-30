"""Layer 2: pure ``completeness-manifest/1``, ``principle-quality-audit/1``, and ``lookback-report/1`` contracts.

Stdlib only, zero filesystem/network IO, zero Layer >= 3 imports.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence

from synodx.runtime.io_primitives import HEX40_ANY_RE, is_hex64

LOOKBACK_PLUGIN_ID = "builtin.long_horizon_lookback"
COMPLETENESS_MANIFEST_SCHEMA = "completeness-manifest/1"
PRINCIPLE_QUALITY_AUDIT_SCHEMA = "principle-quality-audit/1"
LOOKBACK_REPORT_SCHEMA = "lookback-report/1"

EXIT_PASS = 0
EXIT_DRIFT = 1
EXIT_UNVERIFIED = 2
EXIT_ERROR = 3

VALID_STATUSES = frozenset({"pass", "drift", "unverified"})
VALID_MODES = frozenset({"fast", "full"})


def canonical_manifest_digest(manifest: Mapping | None) -> str:
    if not isinstance(manifest, Mapping):
        return ""
    raw = json.dumps(manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def evaluate_dogfood_proof_binding(
    *,
    capability_id: str,
    artifact_anchor_commit: str | None,
    proof_anchor_commit: str | None,
    head_commit: str | None,
    is_ancestor_with_empty_diff: bool,
    tree_sha_artifact: str | None,
    tree_sha_proof: str | None,
    tree_sha_live: str | None,
    bootstrap_first_run: bool = False,
) -> dict:
    """Validate 3-way ``code_anchor_commit`` + ``scoped_tree_sha256`` dogfood proof binding."""
    if bootstrap_first_run and capability_id == "lookback_self_report":
        return {
            "capability_id": capability_id,
            "status": "bootstrap_first_run",
            "verified": True,
            "reason": "non_circular_first_run",
        }
    if not proof_anchor_commit or not artifact_anchor_commit:
        return {
            "capability_id": capability_id,
            "status": "unverified_no_dogfood_proof",
            "verified": False,
            "reason": "missing_dogfood_proof",
        }
    a_sha = str(artifact_anchor_commit).strip().lower()
    p_sha = str(proof_anchor_commit).strip().lower()
    h_sha = str(head_commit or "").strip().lower()
    if not (HEX40_ANY_RE.fullmatch(a_sha) and HEX40_ANY_RE.fullmatch(p_sha) and HEX40_ANY_RE.fullmatch(h_sha)):
        return {
            "capability_id": capability_id,
            "status": "drift",
            "verified": False,
            "reason": "invalid_commit_anchor",
        }
    if a_sha != p_sha:
        return {
            "capability_id": capability_id,
            "status": "drift",
            "verified": False,
            "reason": "artifact_proof_commit_mismatch",
        }
    if p_sha != h_sha and not is_ancestor_with_empty_diff:
        return {
            "capability_id": capability_id,
            "status": "drift",
            "verified": False,
            "reason": "stale_commit_anchor_with_diff",
        }
    if not (is_hex64(tree_sha_artifact) and is_hex64(tree_sha_proof) and is_hex64(tree_sha_live)):
        return {
            "capability_id": capability_id,
            "status": "unverified_no_dogfood_proof",
            "verified": False,
            "reason": "missing_scoped_tree_sha256",
        }
    if not (tree_sha_artifact == tree_sha_proof == tree_sha_live):
        return {
            "capability_id": capability_id,
            "status": "drift",
            "verified": False,
            "reason": "scoped_tree_sha256_mismatch",
        }
    return {
        "capability_id": capability_id,
        "status": "verified",
        "verified": True,
        "code_anchor_commit": p_sha,
        "scoped_tree_sha256": tree_sha_live,
    }


def make_stable_finding_id(axis: str, code: str, target: str) -> str:
    seed = f"{axis}:{code}:{target}".encode("utf-8")
    return f"LB-{axis.upper()}-{hashlib.sha256(seed).hexdigest()[:10]}"


def dedup_lookback_findings(findings: Sequence[Mapping]) -> list[dict]:
    seen: set[str] = set()
    out: list[dict] = []
    for raw in findings:
        if not isinstance(raw, Mapping):
            continue
        fid = str(raw.get("finding_id") or make_stable_finding_id(
            str(raw.get("axis") or "a1"),
            str(raw.get("code") or "drift"),
            str(raw.get("target") or ""),
        ))
        if fid in seen:
            continue
        seen.add(fid)
        out.append({**dict(raw), "finding_id": fid})
    return sorted(out, key=lambda row: row["finding_id"])


def summarize_principle_quality(
    *,
    thin_hard_kernel: str,
    pluggable_soft_plugins: str,
    intra_task_freedom: str,
    details: Mapping | None = None,
) -> dict:
    dims = {
        "thin_hard_kernel": thin_hard_kernel if thin_hard_kernel in VALID_STATUSES else "unverified",
        "pluggable_soft_plugins": pluggable_soft_plugins if pluggable_soft_plugins in VALID_STATUSES else "unverified",
        "intra_task_freedom": intra_task_freedom if intra_task_freedom in VALID_STATUSES else "unverified",
    }
    overall = (
        "drift" if "drift" in dims.values()
        else ("unverified" if "unverified" in dims.values() else "pass")
    )
    return {
        "schema": PRINCIPLE_QUALITY_AUDIT_SCHEMA,
        "overall": overall,
        **dims,
        "details": dict(details or {}),
    }


def compute_lookback_exit(axes: Mapping, principle_audit: Mapping, *, mode: str) -> tuple[str, int]:
    """Compute canonical overall status & CLI exit code (0=pass, 1=drift, 2=unverified)."""
    statuses = [str(principle_audit.get("overall") or "unverified")]
    for key, val in axes.items():
        if mode == "fast" and key in ("axis3_domain_review", "axis4_blackbox_drills"):
            continue
        if isinstance(val, Mapping):
            statuses.append(str(val.get("status") or "unverified"))
    if "drift" in statuses:
        return "drift", EXIT_DRIFT
    if "unverified" in statuses:
        return "unverified", EXIT_UNVERIFIED
    return "pass", EXIT_PASS
