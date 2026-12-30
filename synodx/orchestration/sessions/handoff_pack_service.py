"""Layer 4: atomic ``handoff-pack/1`` persistence, verification, and rotation replay."""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Mapping, Sequence
from pathlib import Path

from synodx.orchestration.sessions.handshake_evidence_verifier import (
    resolve_live_git_head,
    verify_disk_artifacts,
)
from synodx.policy.config.layered_config_manager import load_effective_config
from synodx.policy.quorum.handoff_pack_policy import (
    HANDOFF_PACK_SCHEMA,
    build_handoff_pack_payload,
)
from synodx.policy.quorum.role_handshake_policy import (
    RoleHandshakePolicyError,
    validate_artifact_refs,
)
from synodx.runtime.paths import reject_reparse_chain, resolve_project_runtime_dir
from synodx.storage.ledgers.store_locked_json import atomic_write_json


def handoff_pack_path(project_root: Path | str, handshake_id: str) -> Path:
    """Return canonical runtime pack path ``<runtime_dir>/handshakes/packs/<hid>.json``."""
    hid = str(handshake_id or "").strip()
    if not hid or "/" in hid or "\\" in hid or ".." in hid:
        raise RoleHandshakePolicyError("invalid_handoff_pack_identity")
    return resolve_project_runtime_dir(Path(project_root)) / "handshakes" / "packs" / f"{hid}.json"


def _write_and_digest(path: Path, payload: dict) -> str:
    try:
        reject_reparse_chain(path.parent)
    except (OSError, ValueError) as exc:
        raise RoleHandshakePolicyError("unsafe_handoff_pack_path") from exc
    atomic_write_json(path, payload, prefix=".hpack-", indent=2, sort_keys=True, trailing_newline=True)
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _derive_pack_hid(project_id: str, kind: str, baseline_commit: str,
                     to_role: str, write_set: Sequence[str],
                     idempotency_key: str | None, summary: str) -> str:
    key = (idempotency_key if isinstance(idempotency_key, str) and idempotency_key.strip()
           else hashlib.sha256(summary.encode("utf-8")).hexdigest())
    canonical = json.dumps({
        "project_id": project_id, "kind": kind, "baseline_commit": baseline_commit,
        "to_role": str(to_role or "").strip(),
        "write_set": sorted(dict.fromkeys(write_set)),
        "key": key,
    }, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return f"hs-pack-{hashlib.sha256(canonical.encode('utf-8')).hexdigest()[:12]}"


def emit_handoff_pack(
    project_root: Path | str,
    *,
    kind: str = "handoff_continuation",
    to_role: str = "implementer",
    summary: str,
    write_set: Sequence[str] | None = None,
    tainted_author_families: Sequence[str] | None = None,
    artifact_refs: Sequence[Mapping] | None = None,
    stage_exit_predicates: Sequence[Mapping] | None = None,
    trellis_pin: Mapping | None = None,
    handshake_id: str | None = None,
    idempotency_key: str | None = None,
    baseline_commit: str | None = None,
    domain_role_binding: Mapping | None = None,
    now_ts: int | None = None,
    global_config_path: Path | None = None,
    project_config_path: Path | None = None,
) -> dict:
    """Validate, persist atomically, and return a ``handoff-pack/1`` document."""
    root = Path(project_root).resolve()
    eff = load_effective_config(
        root, global_config_path=global_config_path,
        project_config_path=project_config_path)["effective"]
    ws = [p for p in (write_set or ()) if isinstance(p, str) and p.strip()]
    if kind == "handoff_continuation" and ws and str(eff.get("mode")) == "observe":
        raise RoleHandshakePolicyError("project_observe_only")
    head = (str(baseline_commit).strip().lower()
            if isinstance(baseline_commit, str) and baseline_commit.strip()
            else resolve_live_git_head(root))
    checked_refs = verify_disk_artifacts(root, validate_artifact_refs(artifact_refs))
    pid = str(eff["project_id"])
    hid = (str(handshake_id).strip() if isinstance(handshake_id, str) and handshake_id.strip()
           else _derive_pack_hid(pid, kind, head, to_role, ws, idempotency_key, summary))
    ts = int(time.time()) if now_ts is None else int(now_ts)
    pack = build_handoff_pack_payload(
        handshake_id=hid, project_id=pid, kind=kind, baseline_commit=head,
        to_role=to_role, summary=summary, write_set=ws,
        tainted_author_families=tainted_author_families, artifact_refs=checked_refs,
        stage_exit_predicates=stage_exit_predicates, trellis_pin=trellis_pin,
        created_at=ts, domain_role_binding=domain_role_binding,
    )
    target = handoff_pack_path(root, hid)
    file_sha = _write_and_digest(target, pack)
    return {
        **pack,
        "pack_path": str(target),
        "pack_file_sha256": file_sha,
    }


def freeze_rotation_handoff_pack_specs(
    project_root: Path | str,
    *,
    effective_config: Mapping,
    rotation_id: str,
    project_id: str,
    head_commit: str,
    summary: str,
    artifact_refs: Sequence[Mapping],
    claim_to_relay_hid: Mapping[str, str],
    h_ledger: Mapping | None,
    created_at: int,
) -> list[dict]:
    """Build deterministic frozen pack specs embedded inside ``pending_rotation_intent``."""
    lh = effective_config.get("long_horizon_policy") or {}
    if lh.get("auto_emit_handoff_pack_on_rotate") is not True:
        return []
    root = Path(project_root)
    specs: list[dict] = []
    if not claim_to_relay_hid:
        hid = f"hs-rot-sum-{rotation_id[-8:]}"
        pack = build_handoff_pack_payload(
            handshake_id=hid, project_id=project_id, kind="session_summary",
            baseline_commit=head_commit, to_role="coordinator",
            summary=summary, write_set=[], tainted_author_families=[],
            artifact_refs=list(artifact_refs), stage_exit_predicates=[],
            created_at=created_at,
        )
        specs.append({
            "handshake_id": hid,
            "pack": pack,
            "expected_file_sha256": hashlib.sha256(
                (json.dumps(pack, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")
            ).hexdigest(),
        })
        return specs
    handshakes = (h_ledger or {}).get("handshakes") or {}
    for old_hid, new_hid in sorted(claim_to_relay_hid.items()):
        rec = handshakes.get(old_hid) if isinstance(handshakes, Mapping) else None
        is_review = isinstance(rec, Mapping) and rec.get("kind") == "review_request"
        kind = "review_request" if is_review else "handoff_continuation"
        ws = [] if is_review else list((rec or {}).get("write_set") or ())
        role = str((rec or {}).get("to_role") or "implementer")
        tainted = list((rec or {}).get("tainted_author_families") or ())
        pack = build_handoff_pack_payload(
            handshake_id=str(new_hid), project_id=project_id, kind=kind,
            baseline_commit=head_commit, to_role=role, summary=summary,
            write_set=ws, tainted_author_families=tainted,
            artifact_refs=list(artifact_refs), stage_exit_predicates=[],
            trellis_pin=(rec or {}).get("trellis_pin"), created_at=created_at,
        )
        expected = hashlib.sha256(
            (json.dumps(pack, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")
        ).hexdigest()
        specs.append({
            "handshake_id": str(new_hid),
            "pack": pack,
            "expected_file_sha256": expected,
        })
    return specs


def attach_rotation_pack_specs(project_root: Path | str, eff: Mapping, h_path: Path, intent: dict,
                               *, summary: str, artifact_refs: Sequence[Mapping]) -> None:
    """Populate ``intent['handoff_pack_specs']`` when policy enables auto-emit."""
    from synodx.storage.ledgers.store_role_handshakes import load_handshake_ledger
    h_doc = load_handshake_ledger(h_path) if h_path.is_file() else {}
    intent["handoff_pack_specs"] = freeze_rotation_handoff_pack_specs(
        project_root, effective_config=eff, rotation_id=str(intent["rotation_id"]),
        project_id=str(eff["project_id"]), head_commit=str(intent.get("head_commit") or ""),
        summary=summary, artifact_refs=artifact_refs,
        claim_to_relay_hid=intent.get("claim_to_relay_hid") or {},
        h_ledger=h_doc, created_at=int(intent["created_at"]),
    )


def verify_rotation_packs_for_records(h_path: Path, pend_rot: Sequence[dict]) -> None:
    """Verify/rebuild frozen packs directly under ``h_path.parent / 'packs'``."""
    packs_dir = h_path.parent / "packs"
    for s_rec in pend_rot:
        intent = s_rec["pending_rotation_intent"]
        if intent.get("handoff_pack_specs"):
            s_rec["handoff_pack_digests"] = _verify_or_rebuild_in_dir(packs_dir, intent)


def _verify_or_rebuild_in_dir(packs_dir: Path, intent: Mapping) -> list[dict]:
    specs = intent.get("handoff_pack_specs") or ()
    verified: list[dict] = []
    for spec in specs:
        if not isinstance(spec, Mapping):
            continue
        hid = str(spec.get("handshake_id") or "")
        pack = spec.get("pack")
        expected_sha = str(spec.get("expected_file_sha256") or "")
        if not hid or "/" in hid or "\\" in hid or ".." in hid:
            raise RoleHandshakePolicyError("invalid_handoff_pack_identity")
        if not isinstance(pack, Mapping) or pack.get("schema") != HANDOFF_PACK_SCHEMA:
            raise RoleHandshakePolicyError("handoff_pack_spec_invalid")
        target = packs_dir / f"{hid}.json"
        if target.is_file():
            actual_sha = hashlib.sha256(target.read_bytes()).hexdigest()
            if expected_sha and actual_sha != expected_sha:
                raise RoleHandshakePolicyError("handoff_pack_digest_mismatch")
        else:
            actual_sha = _write_and_digest(target, dict(pack))
            if expected_sha and actual_sha != expected_sha:
                raise RoleHandshakePolicyError("handoff_pack_digest_mismatch")
        verified.append({"handshake_id": hid, "path": str(target), "sha256": actual_sha})
    return verified


def verify_or_rebuild_rotation_packs(project_root: Path | str, intent: Mapping) -> list[dict]:
    """Verify frozen rotation handoff packs on disk, rebuilding missing files deterministically."""
    packs_dir = resolve_project_runtime_dir(Path(project_root)) / "handshakes" / "packs"
    return _verify_or_rebuild_in_dir(packs_dir, intent)


def recover_handoff_pack_ref(
    project_root: Path | str,
    *,
    expected_handshake_id: str | None,
    operation_key: str,
    project_id: str,
    to_role: str,
    baseline_commit: str | None,
    write_set: Sequence[str],
    fallback_ts: int,
) -> dict | None:
    """Verify and reconstruct a committed ``handoff-pack/1`` reference directly from disk."""
    hid = str(expected_handshake_id or "").strip()
    if not hid:
        return None
    try:
        target = handoff_pack_path(project_root, hid)
    except ValueError:
        return None
    import stat as _stat
    try:
        st = target.stat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as exc:
        raise RoleHandshakePolicyError("handoff_pack_unreadable") from exc
    if not _stat.S_ISREG(st.st_mode):
        return None
    try:
        raw = target.read_bytes()
    except OSError as exc:
        raise RoleHandshakePolicyError("handoff_pack_unreadable") from exc
    try:
        pack = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeError, ValueError):
        return None
    exp_ws = sorted(dict.fromkeys(p for p in write_set if isinstance(p, str) and p.strip()))
    act_ws = sorted(dict.fromkeys(p for p in (pack.get("write_set") or ()) if isinstance(p, str) and p.strip())) if isinstance(pack, Mapping) else None
    if (not isinstance(pack, Mapping) or pack.get("schema") != HANDOFF_PACK_SCHEMA
            or pack.get("handshake_id") != hid or pack.get("project_id") != project_id
            or pack.get("to_role") != to_role or pack.get("baseline_commit") != baseline_commit
            or act_ws != exp_ws):
        return None
    return {
        "operation_key": operation_key, "handshake_id": hid,
        "pack_path": str(target), "pack_file_sha256": hashlib.sha256(raw).hexdigest(),
        "committed_at": int(pack.get("created_at") or fallback_ts),
    }
