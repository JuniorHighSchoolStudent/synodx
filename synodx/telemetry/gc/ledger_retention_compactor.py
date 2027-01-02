"""Layer 5: Transitive-fixpoint, atomic-archive, tombstone-preserving compaction for collaboration ledgers."""

from __future__ import annotations

import contextlib
import copy
import json
import math
import time
from collections.abc import Mapping
from pathlib import Path

from synodx.orchestration.sessions.desktop_session_registration import default_session_ledger_path
from synodx.orchestration.sessions.desktop_session_relay import reconcile_pending_desktop_rotations
from synodx.policy.quorum.role_handshake_policy import (
    ACTIVE_CLAIM_OCCUPANCIES,
    COMPACTED_COLLAB_ARCHIVE_REL,
    COMPACTED_COLLAB_ARCHIVE_SCHEMA,
    TERMINAL_HANDSHAKE_STATES,
    apply_atomic_expiry_check,
)
from synodx.runtime.io_primitives import atomic_write_bytes, canonical_digest, canonical_json
from synodx.runtime.paths import reject_reparse_chain, resolve_project_runtime_dir
from synodx.storage.ledgers.store_role_handshakes import (
    default_handshake_ledger_path,
    load_handshake_ledger,
    mutate_handshake_ledger,
)
from synodx.storage.ledgers.store_session_thread_ledger import (
    load_session_ledger,
    locked_session_ledger,
    save_session_ledger,
)
from synodx.telemetry.gc.ledger_retention_helpers import (
    cleanup_archived_relay_manifests,
    cleanup_orphan_runtime_temp_files,
    cleanup_orphan_worktree_projections,
    prune_stale_intents_and_messages,
)
from synodx.telemetry.gc.plan_ledger_compactor import compact_superseded_plan_reviews

COMPACTION_REPORT_SCHEMA = "collaboration-ledger-compaction/1"
_SECONDS_PER_DAY = 86400.0


class CollaborationCompactionError(ValueError):
    def __init__(self, code: str, message: str = "") -> None:
        self.code = code
        super().__init__(message or code)


def _handshake_terminal_ts(rec: Mapping) -> int | None:
    res = rec.get("resolution") if isinstance(rec.get("resolution"), Mapping) else {}
    for val in (res.get("responded_at"), rec.get("cancelled_at"), rec.get("expired_at")):
        if isinstance(val, int) and not isinstance(val, bool) and val > 0:
            return val
    return None


def _referenced_session_ids(rec: Mapping) -> set[str]:
    receiver = rec.get("bound_receiver") if isinstance(rec.get("bound_receiver"), Mapping) else {}
    out: set[str] = set()
    for val in (
        rec.get("from_session_id"), rec.get("effective_offerer_session_id"),
        rec.get("pending_offerer_successor"), receiver.get("session_id"),
        rec.get("effective_writer_session_id"), rec.get("pending_writer_successor"),
    ):
        if isinstance(val, str) and val.strip():
            out.add(val.strip())
    return out


def _compute_keep_sets_fixpoint(
    sessions: Mapping[str, dict], reservations: Mapping[str, dict],
    handshakes: Mapping[str, dict], *, now_ts: int, cutoff_sec: float,
) -> tuple[set[str], set[str]]:
    keep_hids: set[str] = set()
    for hid, rec in handshakes.items():
        term_ts = _handshake_terminal_ts(rec)
        if (rec.get("state") not in TERMINAL_HANDSHAKE_STATES
                or rec.get("claim_occupancy") in ACTIVE_CLAIM_OCCUPANCIES
                or term_ts is None
                or (now_ts - term_ts) < cutoff_sec):
            keep_hids.add(hid)

    keep_sids: set[str] = set()
    for rid, res in reservations.items():
        if isinstance(res, Mapping) and res.get("consumed") is not True:
            keep_sids.add(str(rid))
            if isinstance(res.get("from_session_id"), str):
                keep_sids.add(str(res["from_session_id"]))
    for sid, srec in sessions.items():
        sup_at = srec.get("superseded_at")
        if (srec.get("status") != "superseded"
                or srec.get("rotation_completed") is not True
                or not isinstance(sup_at, int) or isinstance(sup_at, bool)
                or (now_ts - sup_at) < cutoff_sec):
            keep_sids.add(sid)

    changed = True
    while changed:
        changed = False
        for hid in list(keep_hids):
            rec = handshakes.get(hid)
            if not isinstance(rec, Mapping):
                continue
            sup_hid = rec.get("supersedes_handshake_id")
            if isinstance(sup_hid, str) and sup_hid in handshakes and sup_hid not in keep_hids:
                keep_hids.add(sup_hid)
                changed = True
            for ref_sid in _referenced_session_ids(rec):
                if ref_sid in sessions and ref_sid not in keep_sids:
                    keep_sids.add(ref_sid)
                    changed = True
        for sid in list(keep_sids):
            srec = sessions.get(sid)
            if not isinstance(srec, Mapping):
                continue
            pact = srec.get("pending_grant_activation")
            if isinstance(pact, Mapping) and pact.get("completed") is not True:
                fsid = pact.get("from_session_id")
                if isinstance(fsid, str) and fsid in sessions and fsid not in keep_sids:
                    keep_sids.add(fsid)
                    changed = True
    return keep_hids, keep_sids


def _load_verified_archive(arch_path: Path) -> dict:
    if not arch_path.exists():
        return {"schema": COMPACTED_COLLAB_ARCHIVE_SCHEMA, "handshakes": {}, "sessions": {}}
    reject_reparse_chain(arch_path)
    try:
        loaded = json.loads(arch_path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise CollaborationCompactionError("compaction_archive_corrupt") from exc
    if (not isinstance(loaded, dict) or loaded.get("schema") != COMPACTED_COLLAB_ARCHIVE_SCHEMA
            or not isinstance(loaded.get("handshakes"), dict)
            or not isinstance(loaded.get("sessions"), dict)):
        raise CollaborationCompactionError("compaction_archive_corrupt")
    for bucket in ("handshakes", "sessions"):
        for key, entry in loaded[bucket].items():
            if (not isinstance(key, str) or not isinstance(entry, Mapping)
                    or not isinstance(entry.get("record"), Mapping)
                    or canonical_digest(entry["record"]) != entry.get("record_sha256")):
                raise CollaborationCompactionError("compaction_archive_corrupt")
    return loaded


def _verify_tombstones_against_archive(
    s_ledger: Mapping, h_ledger: Mapping, archive: Mapping, *, arch_exists: bool,
) -> None:
    arch_hs = archive.get("handshakes") if isinstance(archive, Mapping) else None
    arch_sess = archive.get("sessions") if isinstance(archive, Mapping) else None
    for ahid, ameta in sorted((h_ledger.get("archived_handshakes") or {}).items()):
        stored = (arch_hs or {}).get(ahid) if arch_exists else None
        if not isinstance(stored, Mapping) or stored.get("record_sha256") != (ameta or {}).get("archive_sha256"):
            raise CollaborationCompactionError("compaction_tombstone_archive_missing", ahid)
    for asid, ameta in sorted((s_ledger.get("archived_sessions") or {}).items()):
        stored = (arch_sess or {}).get(asid) if arch_exists else None
        if not isinstance(stored, Mapping) or stored.get("record_sha256") != (ameta or {}).get("archive_sha256"):
            raise CollaborationCompactionError("compaction_tombstone_archive_missing", asid)


def _stage_and_verify_archive(
    arch_path: Path, s_ledger: Mapping, h_ledger: Mapping,
    dropped_hs: Mapping[str, dict], dropped_sess: Mapping[str, dict], ts: int,
) -> tuple[dict[str, str], dict[str, str]]:
    arch_exists = arch_path.exists()
    archive = _load_verified_archive(arch_path)
    _verify_tombstones_against_archive(s_ledger, h_ledger, archive, arch_exists=arch_exists)
    hs_digests: dict[str, str] = {}
    sess_digests: dict[str, str] = {}
    for hid, rec in sorted(dropped_hs.items()):
        sha = canonical_digest(rec)
        prior = archive["handshakes"].get(hid)
        if isinstance(prior, Mapping) and prior.get("record_sha256") != sha:
            raise CollaborationCompactionError("compaction_archive_digest_conflict", hid)
        archive["handshakes"][hid] = {"record": copy.deepcopy(rec), "record_sha256": sha, "archived_at": ts}
        hs_digests[hid] = sha
    for sid, srec in sorted(dropped_sess.items()):
        sha = canonical_digest(srec)
        prior = archive["sessions"].get(sid)
        if isinstance(prior, Mapping) and prior.get("record_sha256") != sha:
            raise CollaborationCompactionError("compaction_archive_digest_conflict", sid)
        archive["sessions"][sid] = {"record": copy.deepcopy(srec), "record_sha256": sha, "archived_at": ts}
        sess_digests[sid] = sha
    atomic_write_bytes(arch_path, canonical_json(archive).encode("utf-8"), prefix=".collab-archive-")
    readback = _load_verified_archive(arch_path)
    for hid, sha in hs_digests.items():
        if (readback["handshakes"].get(hid) or {}).get("record_sha256") != sha:
            raise CollaborationCompactionError("compaction_archive_readback_mismatch", hid)
    for sid, sha in sess_digests.items():
        if (readback["sessions"].get(sid) or {}).get("record_sha256") != sha:
            raise CollaborationCompactionError("compaction_archive_readback_mismatch", sid)
    return hs_digests, sess_digests


def _plan_readonly_compaction(
    rt_dir: Path, s_path: Path, h_path: Path, arch_path: Path, archive: Mapping,
    retention_days: float, ts: int, cutoff_sec: float,
) -> dict:
    s_ledger = load_session_ledger(s_path) if s_path.is_file() else {"sessions": {}, "rotation_reservations": {}}
    h_ledger = load_handshake_ledger(h_path) if h_path.is_file() else {"handshakes": {}}
    _verify_tombstones_against_archive(s_ledger, h_ledger, archive, arch_exists=arch_path.exists())
    hs_copy = {k: copy.deepcopy(v) for k, v in (h_ledger.get("handshakes") or {}).items()}
    for rec in hs_copy.values():
        apply_atomic_expiry_check(rec, ts)
    keep_h, keep_s = _compute_keep_sets_fixpoint(
        s_ledger.get("sessions") or {}, s_ledger.get("rotation_reservations") or {},
        hs_copy, now_ts=ts, cutoff_sec=cutoff_sec,
    )
    dropped_i, dropped_m = prune_stale_intents_and_messages(
        copy.deepcopy(s_ledger), keep_s, now_ts=ts, cutoff_sec=cutoff_sec,
    )
    c_pids, rem_p = compact_superseded_plan_reviews(
        rt_dir, now_ts=ts, cutoff_sec=cutoff_sec, apply=False, error_cls=CollaborationCompactionError,
    )
    return {
        "schema": COMPACTION_REPORT_SCHEMA, "dry_run": True, "retention_days": float(retention_days),
        "compacted_handshake_ids": sorted(set(hs_copy) - keep_h),
        "compacted_session_ids": sorted(set(s_ledger.get("sessions") or {}) - keep_s),
        "compacted_plan_ids": c_pids,
        "retained_handshake_count": len(keep_h), "retained_session_count": len(keep_s),
        "retained_plan_count": rem_p,
        "compacted_intent_count": dropped_i, "compacted_message_count": dropped_m,
        "cleaned_relay_manifests": [],
        "cleaned_orphan_worktree_projections": cleanup_orphan_worktree_projections(rt_dir, apply=False),
        "cleaned_orphan_temp_files": cleanup_orphan_runtime_temp_files(rt_dir, now_ts=ts, apply=False),
        "archive_path": str(arch_path),
    }


def _apply_locked_compaction(
    rt_dir: Path, s_path: Path, h_path: Path, arch_path: Path, ts: int, cutoff_sec: float,
) -> tuple[list[str], list[str], int, int, list[str]]:
    with locked_session_ledger(s_path):
        s_ledger = load_session_ledger(s_path) if s_path.is_file() else {
            "schema": "session-thread-ledger/1", "sessions": {}, "links": [],
            "messages": [], "intents": [], "rotation_reservations": {}, "policy": None,
        }
        if h_path.is_file():
            reconcile_pending_desktop_rotations(s_path, s_ledger, h_path)

        def _compact_hs(h_ledger: dict):
            _verify_tombstones_against_archive(
                s_ledger, h_ledger, _load_verified_archive(arch_path), arch_exists=arch_path.exists()
            )
            for rec in h_ledger["handshakes"].values():
                apply_atomic_expiry_check(rec, ts)
            keep_h, keep_s = _compute_keep_sets_fixpoint(
                s_ledger.get("sessions") or {}, s_ledger.get("rotation_reservations") or {},
                h_ledger["handshakes"], now_ts=ts, cutoff_sec=cutoff_sec,
            )
            drop_h = {hid: h_ledger["handshakes"][hid] for hid in sorted(set(h_ledger["handshakes"]) - keep_h)}
            drop_s = {sid: s_ledger["sessions"][sid] for sid in sorted(set(s_ledger["sessions"]) - keep_s)}
            if not drop_h and not drop_s:
                return [], [], len(keep_h), len(keep_s), {}
            hs_shas, sess_shas = _stage_and_verify_archive(arch_path, s_ledger, h_ledger, drop_h, drop_s, ts)
            if drop_h:
                arch_hs = h_ledger.setdefault("archived_handshakes", {})
                for hid, rec in drop_h.items():
                    arch_hs[hid] = {
                        "handshake_id": hid, "state": rec["state"],
                        "idempotency_key": rec.get("idempotency_key"),
                        "offer_fingerprint": rec["offer_fingerprint"],
                        "archive_sha256": hs_shas[hid], "archived_at": ts,
                    }
                    h_ledger["handshakes"].pop(hid, None)
            return sorted(drop_h), sorted(drop_s), len(keep_h), len(keep_s), sess_shas

        if h_path.is_file():
            _, (c_hids, c_sids, rem_h, rem_s, sess_shas) = mutate_handshake_ledger(h_path, _compact_hs)
        else:
            _verify_tombstones_against_archive(
                s_ledger, {}, _load_verified_archive(arch_path), arch_exists=arch_path.exists()
            )
            _, keep_s = _compute_keep_sets_fixpoint(
                s_ledger.get("sessions") or {}, s_ledger.get("rotation_reservations") or {},
                {}, now_ts=ts, cutoff_sec=cutoff_sec,
            )
            drop_s = {sid: s_ledger["sessions"][sid] for sid in sorted(set(s_ledger["sessions"]) - keep_s)}
            _, sess_shas = (_stage_and_verify_archive(arch_path, s_ledger, {}, {}, drop_s, ts) if drop_s else ({}, {}))
            c_hids, c_sids, rem_h, rem_s = [], sorted(drop_s), 0, len(keep_s)

        dropped_s_records: dict[str, dict] = {}
        keep_s_live = set((s_ledger.get("sessions") or {}).keys()) - set(c_sids)
        dropped_i, dropped_m = prune_stale_intents_and_messages(
            s_ledger, keep_s_live, now_ts=ts, cutoff_sec=cutoff_sec,
        )
        if c_sids and s_path.is_file():
            arch_sess = s_ledger.setdefault("archived_sessions", {})
            for sid in c_sids:
                srec = s_ledger["sessions"].pop(sid)
                dropped_s_records[sid] = srec
                arch_sess[sid] = {
                    "session_id": sid, "project_id": srec["project_id"],
                    "status": "superseded", "superseded_by": srec.get("superseded_by"),
                    "superseded_at": srec.get("superseded_at"),
                    "archive_sha256": sess_shas[sid], "archived_at": ts,
                }
            save_session_ledger(s_path, s_ledger)
        elif (dropped_i or dropped_m) and s_path.is_file():
            save_session_ledger(s_path, s_ledger)
        cleaned = cleanup_archived_relay_manifests(rt_dir, s_ledger.get("sessions") or {}, dropped_s_records)
        orphan_wt = cleanup_orphan_worktree_projections(rt_dir, apply=True)
        return c_hids, c_sids, rem_h, rem_s, cleaned, dropped_i, dropped_m, orphan_wt


def compact_collaboration_ledgers(
    project_root: Path | str, *, retention_days: float = 7.0,
    apply: bool = False, now_ts: int | None = None,
    session_ledger_path: Path | None = None, handshake_ledger_path: Path | None = None,
) -> dict:
    """Plan or apply tombstone-preserving retention compaction across session & handshake ledgers."""
    if isinstance(retention_days, bool) or not isinstance(retention_days, (int, float)) or not math.isfinite(retention_days) or retention_days < 0:
        raise CollaborationCompactionError("invalid_retention_days")
    root = Path(project_root).resolve()
    rt_dir = resolve_project_runtime_dir(root)
    s_path = Path(session_ledger_path) if session_ledger_path is not None else default_session_ledger_path(root)
    h_path = Path(handshake_ledger_path) if handshake_ledger_path is not None else default_handshake_ledger_path(root)
    arch_path = rt_dir / COMPACTED_COLLAB_ARCHIVE_REL
    init_archive = _load_verified_archive(arch_path)
    ts = int(time.time()) if now_ts is None else int(now_ts)
    cutoff_sec = float(retention_days) * _SECONDS_PER_DAY

    if not s_path.is_file() and not h_path.is_file():
        c_pids, rem_p = compact_superseded_plan_reviews(
            rt_dir, now_ts=ts, cutoff_sec=cutoff_sec, apply=apply, error_cls=CollaborationCompactionError,
        )
        orphan_wt = cleanup_orphan_worktree_projections(rt_dir, apply=apply)
        orphan_tmp = cleanup_orphan_runtime_temp_files(rt_dir, now_ts=ts, apply=apply)
        return {
            "schema": COMPACTION_REPORT_SCHEMA, "dry_run": not apply, "retention_days": float(retention_days),
            "compacted_handshake_ids": [], "compacted_session_ids": [], "compacted_plan_ids": c_pids,
            "retained_handshake_count": 0, "retained_session_count": 0, "retained_plan_count": rem_p,
            "compacted_intent_count": 0, "compacted_message_count": 0,
            "cleaned_relay_manifests": [], "cleaned_orphan_worktree_projections": orphan_wt,
            "cleaned_orphan_temp_files": orphan_tmp,
            "archive_path": str(arch_path),
        }
    if not apply:
        return _plan_readonly_compaction(rt_dir, s_path, h_path, arch_path, init_archive, retention_days, ts, cutoff_sec)
    c_hids, c_sids, rem_h, rem_s, cleaned_manifests, dropped_i, dropped_m, orphan_wt = _apply_locked_compaction(
        rt_dir, s_path, h_path, arch_path, ts, cutoff_sec
    )
    c_pids, rem_p = compact_superseded_plan_reviews(
        rt_dir, now_ts=ts, cutoff_sec=cutoff_sec, apply=True, error_cls=CollaborationCompactionError,
    )
    orphan_tmp = cleanup_orphan_runtime_temp_files(rt_dir, now_ts=ts, apply=True)
    return {
        "schema": COMPACTION_REPORT_SCHEMA, "dry_run": False, "retention_days": float(retention_days),
        "compacted_handshake_ids": c_hids, "compacted_session_ids": c_sids, "compacted_plan_ids": c_pids,
        "retained_handshake_count": rem_h, "retained_session_count": rem_s, "retained_plan_count": rem_p,
        "compacted_intent_count": dropped_i, "compacted_message_count": dropped_m,
        "cleaned_relay_manifests": cleaned_manifests, "cleaned_orphan_worktree_projections": orphan_wt,
        "cleaned_orphan_temp_files": orphan_tmp,
        "archive_path": str(arch_path),
    }
