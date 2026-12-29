"""Semantic SSOT static governance gate (Layer 6, pure stdlib).

Mechanically enforces single authoritative ownership of shared domain
vocabularies (including function-local, union, and missing-1-item subset drift),
Hex64 regex primitives, top-level class identities, legacy upward-edge ratchet,
and frontend/backend semantic contract parity across ``synodx/`` and ``frontend/src/``.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

from synodx.interfaces.governance.legacy_upward_edges import LEGACY_UPWARD_EDGES
from synodx.policy.config.config_schema_and_merge import (
    GLOBAL_ONLY_CONFIG_FIELDS,
    PROJECT_ONLY_CONFIG_FIELDS,
)
from synodx.runtime.evidence.capability_evidence_tiers import (
    CANONICAL_AUDIT_TIERS,
    CANONICAL_EXEC_TIERS,
    CURRENT_TIER_TAXONOMY_VERSION,
)

_SKIP_DIRS = frozenset({"dashboard_static", "__pycache__"})
LEGACY_UPWARD_EDGE_CAP = 123
_HEX64_LITERALS = frozenset({
    r"^[0-9a-f]{64}$", r"^[0-9a-fA-F]{64}$", r"[0-9a-f]{64}", r"[0-9a-fA-F]{64}",
})
_HEX64_OWNER = "synodx/runtime/io_primitives.py"

CANONICAL_VOCAB_OWNERS: tuple[tuple[str, str, frozenset[str]], ...] = (
    ("token_usage_keys", "synodx/runtime/usage_vocab.py",
     frozenset({"input_tokens", "cached_input_tokens", "output_tokens", "reasoning_tokens", "total_tokens"})),
    ("pricing_rate_keys", "synodx/runtime/usage_vocab.py",
     frozenset({"input_per_1m_usd", "cached_input_per_1m_usd", "output_per_1m_usd", "reasoning_per_1m_usd"})),
    ("quota_status_rank", "synodx/runtime/usage_vocab.py",
     frozenset({"unknown", "ok", "low", "exhausted", "hard_exhausted"})),
    ("audit_verdicts", "synodx/runtime/usage_vocab.py",
     frozenset({"PASS", "SUPPORT", "CHANGES_REQUESTED", "BLOCK"})),
    ("canonical_all_tiers", "synodx/runtime/evidence/capability_evidence_tiers.py",
     frozenset({"tier_s1", "tier_s2", "tier_s3", "tier_e1", "tier_e2", "tier_e3"})),
    ("review_categories", "synodx/runtime/provenance_vocab.py",
     frozenset({"candidate_source", "input_bundle", "delivery", "verification"})),
    ("launchable_artifacts", "synodx/runtime/provenance_vocab.py",
     frozenset({"agent_artifact", "config", "entry", "executable", "package"})),
    ("store_envelope_keys", "synodx/runtime/provenance_vocab.py",
     frozenset({"schema", "idempotency_key", "request_digest", "store_revision", "record_digest", "document"})),
    ("permission_sets", "synodx/policy/config/skill_binding_policy.py",
     frozenset({"readonly", "workspace_write", "network_write", "full_write"})),
    ("quorum_shortage_strategies", "synodx/policy/allocator/allocator_shortage_policy.py",
     frozenset({"strict_hold", "advisory_plus_1r1s", "advisory_plus_2r1s_degraded"})),
    ("p1_objective_policy_keys", "synodx/policy/allocator/allocator_shortage_policy.py",
     frozenset({"cost_tolerance_ratio", "cost_tolerance_abs", "advisory_paid_cost_cap_ratio",
                "deficit_decay_half_life_sec", "deficit_clamp_max"})),
    ("unknown_family_sentinels", "synodx/policy/config/model_family_generation.py",
     frozenset({"", "unknown", "local-runtime", "configured-pool"})),
    ("lesson_states", "synodx/policy/lifecycle/bootstrap_eval_metrics.py",
     frozenset({"observation", "draft", "verified", "active", "retired", "superseded"})),
    ("plan_sealed_states", "synodx/policy/plan_review/plan_review_policy_primitives.py",
     frozenset({"r2_cross", "approved", "changes_requested", "superseded", "gc_archived"})),
    ("turn_active_states", "synodx/orchestration/mobile/mobile_task_turn_store.py",
     frozenset({"queued", "awaiting_approval", "running"})),
    ("turn_checkpoint_terminal_states", "synodx/orchestration/mobile/mobile_task_turn_store.py",
     frozenset({"completed", "failed", "cancelled", "timed_out"})),
    ("voice_sources", "synodx/orchestration/scheduler/voice_input_intake.py",
     frozenset({"keyboard_dictation", "browser_web_speech", "local_stt", "manual_transcript"})),
    ("fanout_result_confirmations", "synodx/orchestration/scheduler/project_fanout_service.py",
     frozenset({"awaiting_confirmation", "confirmed", "expired", "cancelled",
                "aborted_drift_compensated", "aborted_drift_partial_running"})),
    ("default_retest_reasons", "synodx/orchestration/dispatch/dispatch_probe.py",
     frozenset({"missing", "expired", "stale", "expiry_unknown", "config_changed"})),
    ("proxy_headers", "synodx/policy/lifecycle/device_pairing_policy.py",
     frozenset({"X-Forwarded-For", "X-Real-IP", "X-Forwarded-Proto",
                "X-Forwarded-Host", "Forwarded", "CF-Connecting-IP"})),
    ("priority_aliases", "synodx/orchestration/scheduler/scheduler_hub_helpers.py",
     frozenset({"P0", "P1", "P2", "P3"})),
)

_VOCAB_BY_MEMBERS: dict[frozenset[str], tuple[str, str]] = {
    members: (vocab_id, owner) for vocab_id, owner, members in CANONICAL_VOCAB_OWNERS
}
_VOCAB_ALLOWED_OVERRIDES: dict[str, frozenset[str]] = {
    "p1_objective_policy_keys": frozenset({"synodx/policy/routing/selection_policy_primitives.py"}),
    "token_usage_keys": frozenset({"synodx/runtime/discovery/runtime_usage_parsers.py"}),
    "*": frozenset({"synodx/interfaces/governance/semantic_ssot_gate.py"}),
}


def _iter_synodx_py(root: Path) -> list[Path]:
    package = root / "synodx"
    if not package.is_dir():
        return []
    files = [
        path for path in package.rglob("*.py")
        if not any(part.startswith(".") or part in _SKIP_DIRS
                   for part in path.relative_to(package).parts[:-1])
    ]
    return sorted(files, key=lambda p: p.relative_to(package).as_posix())


def _is_const_literal(node: ast.AST) -> bool:
    if isinstance(node, ast.Constant):
        return True
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
        return isinstance(node.operand, ast.Constant)
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return all(_is_const_literal(elt) for elt in node.elts)
    return False


def _extract_string_members(node: ast.AST, *, min_len: int = 3) -> frozenset[str] | None:
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        left = _extract_string_members(node.left, min_len=1)
        right = _extract_string_members(node.right, min_len=1)
        if left is not None and right is not None:
            merged = left | right
            return merged if len(merged) >= min_len else None
        return None
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
        if node.func.id in ("frozenset", "set", "tuple", "list", "MappingProxyType"):
            return _extract_string_members(node.args[0], min_len=min_len) if len(node.args) == 1 else None
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        if len(node.elts) < min_len:
            return None
        items = [elt.value for elt in node.elts
                 if isinstance(elt, ast.Constant) and isinstance(elt.value, str)]
        return frozenset(items) if len(items) == len(node.elts) else None
    if isinstance(node, ast.Dict) and len(node.keys) >= min_len:
        # Ignore runtime payload dicts whose values are dynamic expressions.
        if not all(v is not None and _is_const_literal(v) for v in node.values):
            return None
        keys = [k.value for k in node.keys
                if isinstance(k, ast.Constant) and isinstance(k.value, str)]
        return frozenset(keys) if len(keys) == len(node.keys) else None
    return None


def _match_canonical_vocab(members: frozenset[str]) -> tuple[str, str, str] | None:
    exact = _VOCAB_BY_MEMBERS.get(members)
    if exact is not None:
        return "duplicate_canonical_vocabulary", exact[0], exact[1]
    if len(members) >= 3:
        for vocab_id, owner, canonical in CANONICAL_VOCAB_OWNERS:
            if len(canonical) >= 4 and len(members) == len(canonical) - 1 and members < canonical:
                return "subset_canonical_vocabulary", vocab_id, owner
    return None


def _is_hex64_compile(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call) or not node.args:
        return False
    func = node.func
    if not (isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name)
            and func.value.id == "re" and func.attr == "compile"):
        return False
    arg0 = node.args[0]
    return isinstance(arg0, ast.Constant) and isinstance(arg0.value, str) and arg0.value in _HEX64_LITERALS


def _audit_python_ssot(root: Path) -> list[dict]:
    violations: list[dict] = []
    class_owners: dict[str, list[str]] = {}
    global_exempt = _VOCAB_ALLOWED_OVERRIDES["*"]
    for path in _iter_synodx_py(root):
        rel = path.relative_to(root).as_posix()
        try:
            tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=rel)
        except (OSError, UnicodeError, SyntaxError):
            continue
        for top in tree.body:
            if isinstance(top, ast.ClassDef):
                class_owners.setdefault(top.name, []).append(f"{rel}:{top.lineno}")
        if rel in global_exempt:
            continue
        for node in ast.walk(tree):
            if not isinstance(node, (ast.Assign, ast.AnnAssign)) or node.value is None:
                continue
            names = (
                [t.id for t in node.targets if isinstance(t, ast.Name)]
                if isinstance(node, ast.Assign)
                else ([node.target.id] if isinstance(node.target, ast.Name) else [])
            )
            if rel != _HEX64_OWNER and _is_hex64_compile(node.value):
                violations.append({
                    "code": "duplicate_hex64_regex", "path": rel,
                    "line": node.lineno, "symbol": names[0] if names else "<expr>",
                    "owner": _HEX64_OWNER,
                })
            members = _extract_string_members(node.value)
            hit = _match_canonical_vocab(members) if members is not None else None
            if hit is not None:
                code, vocab_id, owner = hit
                if rel != owner and rel not in _VOCAB_ALLOWED_OVERRIDES.get(vocab_id, frozenset()):
                    violations.append({
                        "code": code, "vocabulary": vocab_id, "path": rel,
                        "line": node.lineno, "symbol": names[0] if names else "<expr>",
                        "owner": owner,
                    })
    for cls_name, locs in sorted(class_owners.items()):
        if len(locs) > 1:
            violations.append({
                "code": "duplicate_class_definition", "symbol": cls_name, "locations": locs,
            })
    return violations


def _parse_ts_string_array(text: str, const_name: str) -> tuple[str, ...] | None:
    match = re.search(rf"export\s+const\s+{re.escape(const_name)}\s*=\s*\[(.*?)\]", text, re.S)
    return tuple(re.findall(r"'([^']+)'", match.group(1))) if match else None


def _parse_ts_string_set(text: str, const_name: str) -> frozenset[str] | None:
    match = re.search(rf"export\s+const\s+{re.escape(const_name)}\s*=\s*new\s+Set\(\[(.*?)\]\)", text, re.S)
    return frozenset(re.findall(r"'([^']+)'", match.group(1))) if match else None


def _normalize_api_route(raw: str) -> str:
    return re.sub(r"\$\{[^}]+\}", "{param}", raw.strip()).rstrip("/") or "/"


def _route_matches_backend(norm: str, be_exact: set[str], be_prefixes: set[str]) -> bool:
    if norm in be_exact:
        return True
    if "/{param}" in norm:
        prefix = norm.split("/{param}", 1)[0]
        if prefix in be_prefixes:
            return True
        if any(route.startswith(prefix + "/") and route.count("/") == norm.count("/") for route in be_exact):
            return True
    return False


def _audit_frontend_api_routes(root: Path) -> list[dict]:
    fe_src, be_dir = root / "frontend" / "src", root / "synodx" / "interfaces"
    if not fe_src.is_dir() or not be_dir.is_dir():
        return []
    be_exact, be_prefixes = set(), set()
    be_rx = re.compile(r"""['"](/api/v1/[^'"\s}]+)['"]""")
    prefix_rx = re.compile(r"""startswith\(\s*['"](/api/v1/[^'"\s}]+)['"]""")
    for py_path in be_dir.rglob("*.py"):
        if "__pycache__" in py_path.parts:
            continue
        text = py_path.read_text(encoding="utf-8", errors="ignore")
        for match in be_rx.finditer(text):
            raw = match.group(1)
            stripped = raw.rstrip("/")
            be_exact.add(stripped)
            if raw.endswith("/"):
                be_prefixes.add(stripped)
        for match in prefix_rx.finditer(text):
            be_prefixes.add(match.group(1).rstrip("/"))
    fe_rx = re.compile(r"""['"`](/api/v1/[^'"`\s?]+)['"`]""")
    violations: list[dict] = []
    for ts_path in sorted(fe_src.rglob("*.ts*")):
        rel = ts_path.relative_to(root).as_posix()
        text = ts_path.read_text(encoding="utf-8", errors="ignore")
        for match in fe_rx.finditer(text):
            norm = _normalize_api_route(match.group(1))
            if not _route_matches_backend(norm, be_exact, be_prefixes):
                violations.append({"code": "frontend_unknown_api_route", "path": rel, "route": norm})
    return violations


def audit_frontend_backend_ssot(root: Path) -> list[dict]:
    """Verify frontend TypeScript taxonomy/config constants match Python SSOT."""
    fe_src = root / "frontend" / "src"
    if not fe_src.is_dir():
        return []
    tier_ts = fe_src / "lib" / "tierTaxonomy.ts"
    if not tier_ts.is_file():
        return [{"code": "frontend_ssot_file_missing", "path": "frontend/src/lib/tierTaxonomy.ts"}]
    text = tier_ts.read_text(encoding="utf-8-sig")
    violations: list[dict] = []
    ver_match = re.search(r"export\s+const\s+TIER_TAXONOMY_VERSION\s*=\s*(\d+)", text)
    if not ver_match or int(ver_match.group(1)) != CURRENT_TIER_TAXONOMY_VERSION:
        violations.append({
            "code": "frontend_backend_ssot_drift", "symbol": "TIER_TAXONOMY_VERSION",
            "expected": CURRENT_TIER_TAXONOMY_VERSION,
            "actual": int(ver_match.group(1)) if ver_match else None,
        })
    checks = (
        ("CANONICAL_AUDIT_TIERS", _parse_ts_string_array(text, "CANONICAL_AUDIT_TIERS"), CANONICAL_AUDIT_TIERS),
        ("CANONICAL_EXEC_TIERS", _parse_ts_string_array(text, "CANONICAL_EXEC_TIERS"), CANONICAL_EXEC_TIERS),
        ("GLOBAL_ONLY_CONFIG_FIELDS", _parse_ts_string_set(text, "GLOBAL_ONLY_CONFIG_FIELDS"), GLOBAL_ONLY_CONFIG_FIELDS),
        ("PROJECT_ONLY_CONFIG_FIELDS", _parse_ts_string_set(text, "PROJECT_ONLY_CONFIG_FIELDS"), PROJECT_ONLY_CONFIG_FIELDS),
    )
    for symbol, actual, expected in checks:
        if actual != expected:
            violations.append({
                "code": "frontend_backend_ssot_drift", "symbol": symbol,
                "missing_in_frontend": sorted(set(expected) - set(actual or ())),
                "extra_in_frontend": sorted(set(actual or ()) - set(expected)),
            })
    violations.extend(_audit_frontend_api_routes(root))
    return violations


def _audit_legacy_upward_ratchet(root: Path) -> list[dict]:
    """Enforce shrink-only ceiling and zero missing files in LEGACY_UPWARD_EDGES."""
    if not (root / "synodx" / "interfaces" / "governance" / "legacy_upward_edges.py").is_file():
        return []
    violations: list[dict] = []
    if len(LEGACY_UPWARD_EDGES) > LEGACY_UPWARD_EDGE_CAP:
        violations.append({
            "code": "legacy_upward_edge_count_grew",
            "actual": len(LEGACY_UPWARD_EDGES), "cap": LEGACY_UPWARD_EDGE_CAP,
        })
    for src, dst in sorted(LEGACY_UPWARD_EDGES):
        if not (root / src).is_file() or not (root / dst).is_file():
            violations.append({"code": "stale_legacy_upward_edge", "importer": src, "imported": dst})
    return violations


def audit_semantic_ssot(root: Path) -> dict:
    """Run all semantic SSOT static checks; fail closed on any violation."""
    root = Path(root)
    violations = (
        _audit_python_ssot(root)
        + audit_frontend_backend_ssot(root)
        + _audit_legacy_upward_ratchet(root)
    )
    return {
        "ok": not violations,
        "checked_vocabularies": len(CANONICAL_VOCAB_OWNERS),
        "legacy_upward_edge_count": len(LEGACY_UPWARD_EDGES),
        "legacy_upward_edge_cap": LEGACY_UPWARD_EDGE_CAP,
        "violations": violations,
    }
