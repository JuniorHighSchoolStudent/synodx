"""Layer 2: pure ``handoff-pack/1`` builder, sanitizer, and validator.

Zero filesystem IO, no Layer >= 3 imports. Strips closed raw-reasoning blocks
and fails closed if any stray unclosed raw-reasoning tag remains.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence

from synodx.policy.quorum.role_handshake_policy import (
    RoleHandshakePolicyError,
    validate_artifact_refs,
)
from synodx.runtime.io_primitives import HEX40_ANY_RE, is_hex64

HANDOFF_PACK_SCHEMA = "handoff-pack/1"
HANDOFF_PACK_KINDS = frozenset({
    "handoff_continuation",
    "review_request",
    "session_summary",
})
MAX_HANDOFF_PACK_TEXT_BYTES = 16384
MAX_HANDOFF_PROMPT_BYTES = 8192

_THINK_OPEN = "<" + "think"
_THINK_CLOSE = "</" + "think>"
_CLOSED_THINK_RE = re.compile(r"<think\b[^>]*>.*?</think>", re.IGNORECASE | re.DOTALL)
_STRAY_THINK_RE = re.compile(r"</?think\b", re.IGNORECASE)
_PREDICATE_KINDS = frozenset({
    "command_exit_zero",
    "file_sha256",
    "receipt_approved",
    "json_field_equals",
    "manual_owner_check",
})


def strip_closed_think_blocks(text: str, field_name: str = "text", *,
                            max_bytes: int = MAX_HANDOFF_PACK_TEXT_BYTES) -> str:
    """Strip closed raw-reasoning blocks; reject any stray unclosed reasoning tag."""
    if not isinstance(text, str):
        raise RoleHandshakePolicyError(f"invalid_{field_name}")
    cleaned = _CLOSED_THINK_RE.sub("", text).strip()
    if _STRAY_THINK_RE.search(cleaned):
        raise RoleHandshakePolicyError("handshake_raw_cot_forbidden", field_name)
    if len(cleaned.encode("utf-8")) > max_bytes:
        raise RoleHandshakePolicyError(f"{field_name}_too_large")
    return cleaned


def normalize_stage_exit_predicates(raw: Sequence[Mapping] | None) -> list[dict]:
    """Validate structured machine-verifiable stage exit predicates."""
    if raw is None:
        return []
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        raise RoleHandshakePolicyError("invalid_stage_exit_predicates")
    out: list[dict] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, Mapping):
            raise RoleHandshakePolicyError("invalid_stage_exit_predicates")
        pid = str(item.get("id") or "").strip()
        kind = str(item.get("kind") or "").strip()
        target = str(item.get("target") or "").strip()
        if not pid or pid in seen or kind not in _PREDICATE_KINDS or not target:
            raise RoleHandshakePolicyError("invalid_stage_exit_predicates")
        seen.add(pid)
        out.append({
            "id": pid,
            "kind": kind,
            "target": target,
            "expected": item.get("expected"),
        })
    return out


def _clean_str_list(raw: Sequence[str] | None, *, lower: bool = False) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        raise RoleHandshakePolicyError("invalid_handoff_pack_list")
    seen: set[str] = set()
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            raise RoleHandshakePolicyError("invalid_handoff_pack_list")
        val = item.strip()
        if lower:
            val = val.lower()
        if val and val not in seen:
            seen.add(val)
            out.append(val)
    return out


def _canonical_pack_digest(body: Mapping) -> str:
    raw = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def render_handoff_prompt_markdown(pack: Mapping) -> str:
    """Render concise boundary-only continuation prompt preserving intra-task freedom."""
    ws = ", ".join(pack.get("write_set") or ()) or "(readonly)"
    tainted = ", ".join(pack.get("tainted_author_families") or ()) or "none"
    header = "\n".join([
        f"# SynodX Continuation Handoff `{pack['handshake_id']}`",
        "",
        f"- **Kind**: `{pack['kind']}`",
        f"- **Project**: `{pack['project_id']}`",
        f"- **Baseline Commit**: `{pack['baseline_commit']}`",
        f"- **Target Role**: `{pack['to_role']}`",
        f"- **Write Set**: `{ws}`",
        f"- **Tainted Author Families**: `{tainted}`",
        f"- **Pack SHA-256**: `{pack['pack_digest']}`",
        "",
        "## Goal & Stage Summary",
        "",
    ])
    tail_lines = ["", "## Machine-Verifiable Stage Exit Predicates"]
    preds = pack.get("stage_exit_predicates") or ()
    if preds:
        for pred in preds:
            tail_lines.append(
                f"- `{pred['id']}` (`{pred['kind']}`): `{pred['target']}` -> `{pred.get('expected')}`"
            )
    else:
        tail_lines.append("- (none declared)")
    refs = pack.get("artifact_refs") or ()
    if refs:
        tail_lines.extend(["", "## Artifact References"])
        for ref in refs:
            tail_lines.append(f"- `{ref['path']}` (`sha256:{str(ref['sha256'])[:16]}...`)")
    tail_lines.extend([
        "",
        "## Intra-Task Autonomy",
        "Stay within the declared `write_set` and meet the exit predicates above; internal exploration and implementation steps remain autonomous.",
    ])
    footer = "\n" + "\n".join(tail_lines).strip() + "\n"
    budget = MAX_HANDOFF_PROMPT_BYTES - len(header.encode("utf-8")) - len(footer.encode("utf-8")) - 8
    summary_text = str(pack["summary"])
    if budget < 32:
        raise RoleHandshakePolicyError("handoff_prompt_too_large")
    encoded_sum = summary_text.encode("utf-8")
    if len(encoded_sum) > budget:
        summary_text = encoded_sum[:budget].decode("utf-8", errors="ignore").rstrip() + "\n..."
    text = header + summary_text + footer
    return text


def build_handoff_pack_payload(
    *,
    handshake_id: str,
    project_id: str,
    kind: str,
    baseline_commit: str,
    to_role: str,
    summary: str,
    write_set: Sequence[str] | None = None,
    tainted_author_families: Sequence[str] | None = None,
    artifact_refs: Sequence[Mapping] | None = None,
    stage_exit_predicates: Sequence[Mapping] | None = None,
    trellis_pin: Mapping | None = None,
    created_at: int = 0,
    domain_role_binding: Mapping | None = None,
) -> dict:
    """Validate and construct a canonical ``handoff-pack/1`` payload with digest."""
    if kind not in HANDOFF_PACK_KINDS:
        raise RoleHandshakePolicyError("invalid_handoff_pack_kind")
    commit = str(baseline_commit or "").strip().lower()
    if not HEX40_ANY_RE.fullmatch(commit) or commit == "0" * 40:
        raise RoleHandshakePolicyError("invalid_baseline_commit")
    hid = str(handshake_id or "").strip()
    pid = str(project_id or "").strip()
    role = str(to_role or "").strip()
    if not hid or not pid or not role:
        raise RoleHandshakePolicyError("invalid_handoff_pack_identity")
    clean_summary = strip_closed_think_blocks(summary, "handoff_summary")
    if not clean_summary:
        raise RoleHandshakePolicyError("empty_handoff_summary")
    refs = validate_artifact_refs(artifact_refs)
    for ref in refs:
        if not is_hex64(ref.get("sha256"), allow_upper=True):
            raise RoleHandshakePolicyError("invalid_artifact_sha256")
    ws = _clean_str_list(write_set)
    if kind in ("session_summary", "review_request") and ws:
        raise RoleHandshakePolicyError("readonly_handoff_cannot_claim_writeset")
    body = {
        "schema": HANDOFF_PACK_SCHEMA,
        "handshake_id": hid,
        "project_id": pid,
        "kind": kind,
        "baseline_commit": commit,
        "to_role": role,
        "summary": clean_summary,
        "write_set": ws,
        "tainted_author_families": _clean_str_list(tainted_author_families, lower=True),
        "artifact_refs": refs,
        "stage_exit_predicates": normalize_stage_exit_predicates(stage_exit_predicates),
        "trellis_pin": dict(trellis_pin) if isinstance(trellis_pin, Mapping) else None,
        "created_at": int(created_at),
    }
    if isinstance(domain_role_binding, Mapping):
        body["domain_role_binding"] = dict(domain_role_binding)
    body["pack_digest"] = _canonical_pack_digest(body)
    body["handoff_prompt_markdown"] = render_handoff_prompt_markdown(body)
    return body
