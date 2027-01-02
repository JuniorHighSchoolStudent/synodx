"""Layer 2: pure ``completeness-manifest/1``, ``principle-quality-audit/1``, and ``lookback-report/1`` contracts.

Stdlib only, zero filesystem/network IO, zero Layer >= 3 imports.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections.abc import Mapping, Sequence
from pathlib import PureWindowsPath

from synodx.runtime.io_primitives import HEX40_ANY_RE, is_hex64

LOOKBACK_PLUGIN_ID = "builtin.long_horizon_lookback"
COMPLETENESS_MANIFEST_SCHEMA = "completeness-manifest/1"
PRINCIPLE_QUALITY_AUDIT_SCHEMA = "principle-quality-audit/1"
LOOKBACK_REPORT_SCHEMA = "lookback-report/1"
LOOKBACK_TRIGGER_SCHEMA = "lookback-trigger/1"
LOOKBACK_REMEDIATION_DRAFT_SCHEMA = "lookback-remediation-draft/1"
DOGFOOD_PROOF_LEDGER_SCHEMA = "lookback-dogfood-proofs/1"
ALLOWED_PROOF_ARTIFACT_SCHEMAS = frozenset({"working-tree-audit-receipt/1"})

EXIT_PASS = 0
EXIT_DRIFT = 1
EXIT_UNVERIFIED = 2
EXIT_ERROR = 3

VALID_STATUSES = frozenset({"pass", "drift", "unverified"})
VALID_MODES = frozenset({"fast", "full"})
CAPABILITY_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,80}$")
_RESERVED_WIN_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)
_MISSING = object()
_ALLOWED_MANIFEST_KEYS = frozenset({"schema", "scoped_paths", "domains", "wired_symbol_checks", "capabilities", "dogfood_proofs", "trace_guard_matrix"})
_ALLOWED_DOMAIN_KEYS = frozenset({"domain_id", "scoped_paths", "cross_cutting_paths", "milestone_slice_threshold", "pipelines"})
_ALLOWED_PIPELINE_KEYS = frozenset({"id", "producers", "store", "consumers", "ui_surfaces"})
_ALLOWED_SYMBOL_CHECK_KEYS = frozenset({"id", "symbol", "defined_in", "expected_consumer_dirs", "min_consumers"})
_ALLOWED_CAPABILITY_KEYS = frozenset({"capability_id", "scoped_paths"})
_ALLOWED_PROOF_KEYS = frozenset({
    "capability_id", "code_anchor_commit", "artifact_code_anchor_commit",
    "scoped_tree_sha256", "artifact_scoped_tree_sha256",
    "artifact_schema", "artifact_path", "artifact_digest", "audited_write_set", "task_id",
})


def is_int_in_range(val: object, lo: int, hi: int | None = None) -> bool:
    return not isinstance(val, bool) and isinstance(val, int) and val >= lo and (hi is None or val <= hi)


def is_valid_lookback_id(val: object) -> bool:
    return isinstance(val, str) and bool(CAPABILITY_ID_RE.fullmatch(val))


def is_safe_rel_posix_path(path: object) -> bool:
    """Pure Layer 2 relative POSIX path check (rejecting traversal, drives, control chars, Win reserved)."""
    if not isinstance(path, str) or not path or path[0] == "/" or path[-1] == "/":
        return False
    if "\\" in path or ":" in path or any(unicodedata.category(ch) == "Cc" for ch in path):
        return False
    for seg in path.split("/"):
        if not seg or seg in (".", "..") or seg != seg.strip() or seg.endswith(".") or "~" in seg:
            return False
        if seg.split(".", 1)[0].strip().upper() in _RESERVED_WIN_NAMES or PureWindowsPath(seg).is_reserved():
            return False
    return True


def paths_overlap_casefold(path_a: str, path_b: str) -> bool:
    if not (is_safe_rel_posix_path(path_a) and is_safe_rel_posix_path(path_b)):
        raise ValueError("invalid_rel_posix_path")
    fa, fb = path_a.casefold(), path_b.casefold()
    return fa == fb or fa.startswith(fb + "/") or fb.startswith(fa + "/")


def writesets_overlap_casefold(ws_a: Sequence[str], ws_b: Sequence[str]) -> bool:
    left = normalize_disjoint_rel_paths(ws_a)
    right = normalize_disjoint_rel_paths(ws_b)
    return any(paths_overlap_casefold(a, b) for a in left for b in right)


def path_covered_by_writeset(path: str, cover_set: Sequence[str]) -> bool:
    if not is_safe_rel_posix_path(path):
        raise ValueError("invalid_rel_posix_path")
    norm_cover = normalize_disjoint_rel_paths(cover_set)
    p_cf = path.casefold()
    return any(p_cf == w.casefold() or p_cf.startswith(w.casefold() + "/") for w in norm_cover)


def normalize_disjoint_rel_paths(paths: object) -> list[str]:
    if not isinstance(paths, (list, tuple, set, frozenset)):
        raise ValueError("invalid_path_container")
    valid: list[str] = []
    for item in paths:
        if not is_safe_rel_posix_path(item):
            raise ValueError("invalid_rel_posix_path")
        valid.append(item)
    ordered = sorted(valid, key=lambda p: (p.count("/"), p.casefold(), p))
    kept: list[str] = []
    for path in ordered:
        p_cf = path.casefold()
        if not any(p_cf == r.casefold() or p_cf.startswith(r.casefold() + "/") for r in kept):
            kept.append(path)
    return kept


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
        return {"capability_id": capability_id, "status": "bootstrap_first_run",
                "verified": True, "reason": "non_circular_first_run"}
    if not proof_anchor_commit or not artifact_anchor_commit:
        return {"capability_id": capability_id, "status": "unverified_no_dogfood_proof",
                "verified": False, "reason": "missing_dogfood_proof"}
    a_sha = str(artifact_anchor_commit).strip().lower()
    p_sha = str(proof_anchor_commit).strip().lower()
    h_sha = str(head_commit or "").strip().lower()
    if not (HEX40_ANY_RE.fullmatch(a_sha) and HEX40_ANY_RE.fullmatch(p_sha) and HEX40_ANY_RE.fullmatch(h_sha)):
        return {"capability_id": capability_id, "status": "drift", "verified": False, "reason": "invalid_commit_anchor"}
    if a_sha != p_sha:
        return {"capability_id": capability_id, "status": "drift", "verified": False, "reason": "artifact_proof_commit_mismatch"}
    if p_sha != h_sha and not is_ancestor_with_empty_diff:
        return {"capability_id": capability_id, "status": "drift", "verified": False, "reason": "stale_commit_anchor_with_diff"}
    if not (is_hex64(tree_sha_artifact) and is_hex64(tree_sha_proof) and is_hex64(tree_sha_live)):
        return {"capability_id": capability_id, "status": "unverified_no_dogfood_proof",
                "verified": False, "reason": "missing_scoped_tree_sha256"}
    if not (tree_sha_artifact == tree_sha_proof == tree_sha_live):
        return {"capability_id": capability_id, "status": "drift", "verified": False, "reason": "scoped_tree_sha256_mismatch"}
    return {"capability_id": capability_id, "status": "verified", "verified": True,
            "code_anchor_commit": p_sha, "scoped_tree_sha256": tree_sha_live}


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
            str(raw.get("axis") or "a1"), str(raw.get("code") or "drift"), str(raw.get("target") or "")))
        if fid in seen:
            continue
        seen.add(fid)
        out.append({**dict(raw), "finding_id": fid})
    return sorted(out, key=lambda row: row["finding_id"])


def summarize_principle_quality(
    *, thin_hard_kernel: str, pluggable_soft_plugins: str, intra_task_freedom: str, details: Mapping | None = None,
) -> dict:
    dims = {
        "thin_hard_kernel": thin_hard_kernel if thin_hard_kernel in VALID_STATUSES else "unverified",
        "pluggable_soft_plugins": pluggable_soft_plugins if pluggable_soft_plugins in VALID_STATUSES else "unverified",
        "intra_task_freedom": intra_task_freedom if intra_task_freedom in VALID_STATUSES else "unverified",
    }
    overall = "drift" if "drift" in dims.values() else ("unverified" if "unverified" in dims.values() else "pass")
    return {"schema": PRINCIPLE_QUALITY_AUDIT_SCHEMA, "overall": overall, **dims, "details": dict(details or {})}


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


def _m_find(findings: list[dict], code: str, target: str, detail: str) -> None:
    findings.append({"axis": "a1", "severity": "Major", "code": code, "target": target, "detail": detail})


def _check_unknown_keys(mapping: Mapping, allowed: frozenset[str], prefix: str, findings: list[dict]) -> None:
    for key in sorted(str(k) for k in mapping.keys()):
        if key not in allowed:
            _m_find(findings, "manifest_unknown_field", f"{prefix}:{key}", f"unknown field {key}")


def _validate_path_list(raw_val: object, field_path: str, findings: list[dict]) -> list[str]:
    if raw_val is _MISSING:
        return []
    if not isinstance(raw_val, list):
        _m_find(findings, "manifest_invalid_container", field_path, "expected JSON array of paths")
        return []
    clean: list[str] = []
    for idx, item in enumerate(raw_val):
        if is_safe_rel_posix_path(item):
            if item not in clean:
                clean.append(item)
        else:
            _m_find(findings, "manifest_unsafe_path", f"{field_path}[{idx}]", f"unsafe path: {item!r}")
    return clean


def _iter_named_entities(
    raw_list: object, section: str, id_field: str, allowed_keys: frozenset[str],
    bad_id_code: str, findings: list[dict],
) -> list[tuple[str, Mapping]]:
    """Validate list container, dict items, unique valid IDs, and allowed keys for a manifest section."""
    if raw_list is _MISSING:
        return []
    if not isinstance(raw_list, list):
        _m_find(findings, "manifest_invalid_container", section, "expected list")
        return []
    seen: set[str] = set()
    accepted: list[tuple[str, Mapping]] = []
    for idx, item in enumerate(raw_list):
        if not isinstance(item, Mapping):
            _m_find(findings, "manifest_invalid_entity", f"{section}[{idx}]", "expected object")
            continue
        eid = item.get(id_field)
        if not is_valid_lookback_id(eid):
            _m_find(findings, bad_id_code, f"{section}[{idx}]", f"invalid {id_field}")
            continue
        if eid in seen:
            _m_find(findings, "manifest_duplicate_id", f"{section}:{eid}", f"duplicate {id_field}")
            continue
        seen.add(eid)
        _check_unknown_keys(item, allowed_keys, f"{section}:{eid}", findings)
        accepted.append((eid, item))
    return accepted


def _validate_domains(raw_domains: object, findings: list[dict]) -> list[dict]:
    out: list[dict] = []
    for did, dom in _iter_named_entities(
        raw_domains, "domains", "domain_id", _ALLOWED_DOMAIN_KEYS, "manifest_invalid_entity", findings,
    ):
        entry: dict = {
            "domain_id": did,
            "scoped_paths": _validate_path_list(dom.get("scoped_paths", _MISSING), f"domains:{did}:scoped_paths", findings),
            "cross_cutting_paths": _validate_path_list(dom.get("cross_cutting_paths", _MISSING), f"domains:{did}:cross_cutting_paths", findings),
        }
        if "milestone_slice_threshold" in dom:
            thr = dom["milestone_slice_threshold"]
            if is_int_in_range(thr, 1, 50):
                entry["milestone_slice_threshold"] = thr
            else:
                _m_find(findings, "manifest_invalid_threshold", f"domains:{did}:milestone_slice_threshold", "must be int 1..50")
        pipes: list[dict] = []
        for pid, pipe in _iter_named_entities(
            dom.get("pipelines", _MISSING), f"domains:{did}:pipelines", "id", _ALLOWED_PIPELINE_KEYS, "manifest_invalid_entity", findings,
        ):
            p_obj: dict = {"id": pid}
            total_nodes = 0
            for stage in ("producers", "store", "consumers", "ui_surfaces"):
                nodes = _validate_path_list(pipe.get(stage, _MISSING), f"domains:{did}:pipelines:{pid}:{stage}", findings)
                p_obj[stage] = nodes
                total_nodes += len(nodes)
            if total_nodes == 0:
                _m_find(findings, "manifest_invalid_entity", f"domains:{did}:pipelines:{pid}", "pipeline has no valid nodes")
                continue
            pipes.append(p_obj)
        entry["pipelines"] = pipes
        out.append(entry)
    return out


def _validate_symbol_checks(raw_checks: object, findings: list[dict]) -> list[dict]:
    out: list[dict] = []
    for cid, item in _iter_named_entities(
        raw_checks, "wired_symbol_checks", "id", _ALLOWED_SYMBOL_CHECK_KEYS, "manifest_invalid_symbol_check", findings,
    ):
        sym, def_in = item.get("symbol"), item.get("defined_in")
        dirs = _validate_path_list(item.get("expected_consumer_dirs", _MISSING), f"wired_symbol_checks:{cid}:expected_consumer_dirs", findings)
        if not (isinstance(sym, str) and sym.isidentifier()) or not (is_safe_rel_posix_path(def_in) and str(def_in).endswith(".py")) or not dirs:
            _m_find(findings, "manifest_invalid_symbol_check", f"wired_symbol_checks:{cid}", "invalid symbol/defined_in/dirs")
            continue
        entry: dict = {"id": cid, "symbol": sym, "defined_in": def_in, "expected_consumer_dirs": dirs}
        if "min_consumers" in item:
            mc = item["min_consumers"]
            if is_int_in_range(mc, 1):
                entry["min_consumers"] = mc
            else:
                _m_find(findings, "manifest_invalid_threshold", f"wired_symbol_checks:{cid}:min_consumers", "must be int >= 1")
        out.append(entry)
    return out


def _validate_capabilities_and_proofs(raw_caps: object, raw_proofs: object, findings: list[dict]) -> tuple[list[dict], list[dict]]:
    caps: list[dict] = []
    cap_map: dict[str, list[str]] = {}
    dirty_caps: set[str] = set()
    for cid, item in _iter_named_entities(
        raw_caps, "capabilities", "capability_id", _ALLOWED_CAPABILITY_KEYS, "manifest_invalid_capability", findings,
    ):
        before = len(findings)
        sp = _validate_path_list(item.get("scoped_paths", _MISSING), f"capabilities:{cid}:scoped_paths", findings)
        if len(findings) > before:
            dirty_caps.add(cid)
        if not sp:
            _m_find(findings, "manifest_invalid_capability", f"capabilities:{cid}", "empty scoped_paths")
            continue
        cap_map[cid] = sp
        caps.append({"capability_id": cid, "scoped_paths": sp})
    proofs: list[dict] = []
    for cid, prf in _iter_named_entities(
        raw_proofs, "dogfood_proofs", "capability_id", _ALLOWED_PROOF_KEYS, "manifest_invalid_dogfood_proof", findings,
    ):
        if cid not in cap_map:
            _m_find(findings, "manifest_invalid_dogfood_proof", f"dogfood_proofs:{cid}", "undeclared capability_id")
            continue
        sch, ap, ad = prf.get("artifact_schema"), prf.get("artifact_path"), prf.get("artifact_digest")
        c1, c2 = prf.get("code_anchor_commit"), prf.get("artifact_code_anchor_commit")
        t1, t2 = prf.get("scoped_tree_sha256"), prf.get("artifact_scoped_tree_sha256")
        before_aws = len(findings)
        aws = _validate_path_list(prf.get("audited_write_set", _MISSING), f"dogfood_proofs:{cid}:audited_write_set", findings)
        aws_dirty = len(findings) > before_aws
        ok = (
            cid not in dirty_caps and not aws_dirty
            and ("task_id" not in prf or is_valid_lookback_id(prf["task_id"]))
            and isinstance(sch, str) and sch in ALLOWED_PROOF_ARTIFACT_SCHEMAS
            and is_safe_rel_posix_path(ap) and isinstance(ad, str) and is_hex64(ad.strip().lower())
            and isinstance(c1, str) and isinstance(c2, str)
            and bool(HEX40_ANY_RE.fullmatch(c1.strip().lower())) and c1.strip().lower() == c2.strip().lower()
            and isinstance(t1, str) and isinstance(t2, str)
            and is_hex64(t1.strip().lower()) and t1.strip().lower() == t2.strip().lower()
            and bool(aws) and all(path_covered_by_writeset(p, aws) for p in cap_map[cid])
        )
        if not ok:
            _m_find(findings, "manifest_invalid_dogfood_proof", f"dogfood_proofs:{cid}", "proof missing receipt/anchor/scope coverage")
            continue
        proofs.append({
            **({"task_id": prf["task_id"]} if "task_id" in prf else {}),
            "capability_id": cid, "artifact_schema": sch, "artifact_path": ap,
            "artifact_digest": ad.strip().lower(), "code_anchor_commit": c1.strip().lower(),
            "artifact_code_anchor_commit": c2.strip().lower(), "scoped_tree_sha256": t1.strip().lower(),
            "artifact_scoped_tree_sha256": t2.strip().lower(), "audited_write_set": aws,
        })
    return caps, proofs


def validate_completeness_manifest(raw: Mapping | None) -> tuple[dict, list[dict]]:
    """Validate and sanitize ``completeness-manifest/1`` without leaking unsafe paths or invalid fields."""
    empty = {"schema": COMPLETENESS_MANIFEST_SCHEMA, "scoped_paths": [], "domains": [],
             "wired_symbol_checks": [], "capabilities": [], "dogfood_proofs": []}
    if not isinstance(raw, Mapping) or raw.get("corrupt") is True or raw.get("schema") != COMPLETENESS_MANIFEST_SCHEMA:
        return empty, dedup_lookback_findings([{"axis": "a1", "severity": "Major",
                                                "code": "manifest_invalid_or_corrupt", "target": "manifest",
                                                "detail": "invalid or corrupt completeness-manifest/1"}])
    findings: list[dict] = []
    _check_unknown_keys(raw, _ALLOWED_MANIFEST_KEYS, "manifest", findings)
    scoped = _validate_path_list(raw.get("scoped_paths", _MISSING), "scoped_paths", findings)
    domains = _validate_domains(raw.get("domains", _MISSING), findings)
    sym_checks = _validate_symbol_checks(raw.get("wired_symbol_checks", _MISSING), findings)
    caps, proofs = _validate_capabilities_and_proofs(
        raw.get("capabilities", _MISSING), raw.get("dogfood_proofs", _MISSING), findings,
    )
    norm = {"schema": COMPLETENESS_MANIFEST_SCHEMA, "scoped_paths": scoped, "domains": domains,
            "wired_symbol_checks": sym_checks, "capabilities": caps, "dogfood_proofs": proofs}
    if "trace_guard_matrix" in raw:
        raw_tgm = raw.get("trace_guard_matrix")
        if isinstance(raw_tgm, list) and all(isinstance(item, Mapping) for item in raw_tgm):
            norm["trace_guard_matrix"] = [dict(item) for item in raw_tgm]
        else:
            _m_find(findings, "manifest_invalid_field", "trace_guard_matrix", "trace_guard_matrix must be a list of objects")
    return norm, dedup_lookback_findings(findings)


def find_unverified_manifest_capabilities(normalized_manifest: Mapping) -> list[str]:
    """Return sorted declared capability IDs lacking a valid proof entry."""
    caps = {c["capability_id"] for c in (normalized_manifest.get("capabilities") or ())
            if isinstance(c, Mapping) and is_valid_lookback_id(c.get("capability_id"))}
    proved = {p["capability_id"] for p in (normalized_manifest.get("dogfood_proofs") or ())
              if isinstance(p, Mapping) and is_valid_lookback_id(p.get("capability_id"))}
    return sorted(caps - proved)
