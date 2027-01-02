"""Layer 5: Verified archive and tombstone compaction for aged superseded plan reviews."""

from __future__ import annotations

import copy
import json
from collections.abc import Mapping
from pathlib import Path

from synodx.runtime.io_primitives import atomic_write_bytes, canonical_digest, canonical_json
from synodx.runtime.paths import reject_reparse_chain
from synodx.storage.ledgers.store_plan_cross_review import (
    load_plan_review_ledger,
    mutate_plan_review_ledger,
)

COMPACTED_PLAN_ARCHIVE_REL = "compacted-plan-reviews-archive.json"
COMPACTED_PLAN_ARCHIVE_SCHEMA = "compacted-plan-reviews-archive/1"
_ACTIVE_OPEN_PLAN_STATES = frozenset({"frozen", "r1_blind", "r2_cross"})


def _load_verified_plan_archive(arch_path: Path, error_cls) -> dict:
    if not arch_path.exists():
        return {"schema": COMPACTED_PLAN_ARCHIVE_SCHEMA, "plans": {}}
    reject_reparse_chain(arch_path)
    try:
        loaded = json.loads(arch_path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise error_cls("compaction_plan_archive_corrupt") from exc
    if (not isinstance(loaded, dict)
            or loaded.get("schema") != COMPACTED_PLAN_ARCHIVE_SCHEMA
            or not isinstance(loaded.get("plans"), dict)):
        raise error_cls("compaction_plan_archive_corrupt")
    for pid, entry in loaded["plans"].items():
        if (not isinstance(pid, str) or not isinstance(entry, Mapping)
                or not isinstance(entry.get("record"), Mapping)
                or canonical_digest(entry["record"]) != entry.get("record_sha256")):
            raise error_cls("compaction_plan_archive_corrupt")
    return loaded


def _verify_plan_tombstones(
    p_ledger: Mapping, archive: Mapping, *, arch_exists: bool, error_cls,
) -> None:
    arch_plans = archive.get("plans") if isinstance(archive, Mapping) else None
    for apid, ameta in sorted((p_ledger.get("archived_plans") or {}).items()):
        stored = (arch_plans or {}).get(apid) if arch_exists else None
        if not isinstance(stored, Mapping) or stored.get("record_sha256") != (ameta or {}).get("archive_sha256"):
            raise error_cls("compaction_plan_tombstone_archive_missing", apid)


def _compute_keep_plan_ids(plans: Mapping[str, dict], *, now_ts: int, cutoff_sec: float) -> set[str]:
    keep: set[str] = set()
    active_heads: set[str] = set()
    for pid, rec in plans.items():
        if not isinstance(rec, Mapping):
            continue
        state = str(rec.get("state") or "")
        sup_at = rec.get("superseded_at")
        if (state != "superseded"
                or not isinstance(sup_at, int) or isinstance(sup_at, bool)
                or (now_ts - sup_at) < cutoff_sec):
            keep.add(pid)
        if state in _ACTIVE_OPEN_PLAN_STATES or (
            state == "changes_requested"
            and rec.get("superseded_by") is None
            and isinstance(rec.get("finalized_at"), int)
            and (now_ts - int(rec["finalized_at"])) < cutoff_sec
        ):
            active_heads.add(pid)

    stack = list(active_heads)
    while stack:
        cur = stack.pop()
        rec = plans.get(cur)
        parent = rec.get("supersedes") if isinstance(rec, Mapping) else None
        if isinstance(parent, str) and parent in plans and parent not in keep:
            keep.add(parent)
            stack.append(parent)
    return keep


def _stage_and_verify_plan_archive(
    arch_path: Path, p_ledger: Mapping, dropped: Mapping[str, dict], ts: int, error_cls,
) -> dict[str, str]:
    arch_exists = arch_path.exists()
    archive = _load_verified_plan_archive(arch_path, error_cls)
    _verify_plan_tombstones(p_ledger, archive, arch_exists=arch_exists, error_cls=error_cls)
    digests: dict[str, str] = {}
    for pid, rec in sorted(dropped.items()):
        sha = canonical_digest(rec)
        prior = archive["plans"].get(pid)
        if isinstance(prior, Mapping) and prior.get("record_sha256") != sha:
            raise error_cls("compaction_plan_archive_digest_conflict", pid)
        archive["plans"][pid] = {"record": copy.deepcopy(rec), "record_sha256": sha, "archived_at": ts}
        digests[pid] = sha
    atomic_write_bytes(arch_path, canonical_json(archive).encode("utf-8"), prefix=".plan-archive-")
    readback = _load_verified_plan_archive(arch_path, error_cls)
    for pid, sha in digests.items():
        if (readback["plans"].get(pid) or {}).get("record_sha256") != sha:
            raise error_cls("compaction_plan_archive_readback_mismatch", pid)
    return digests


def compact_superseded_plan_reviews(
    rt_dir: Path, *, now_ts: int, cutoff_sec: float, apply: bool, error_cls,
    plan_ledger_path: Path | None = None,
) -> tuple[list[str], int]:
    """Plan or apply tombstone-preserving compaction for aged superseded plan review records."""
    p_path = Path(plan_ledger_path) if plan_ledger_path is not None else (rt_dir / "plan-cross-review-ledger.json")
    arch_path = rt_dir / COMPACTED_PLAN_ARCHIVE_REL
    init_arch = _load_verified_plan_archive(arch_path, error_cls)
    if not p_path.is_file():
        return [], 0
    if not apply:
        p_ledger = load_plan_review_ledger(p_path)
        _verify_plan_tombstones(p_ledger, init_arch, arch_exists=arch_path.exists(), error_cls=error_cls)
        plans = p_ledger.get("plans") or {}
        keep = _compute_keep_plan_ids(plans, now_ts=now_ts, cutoff_sec=cutoff_sec)
        return sorted(set(plans) - keep), len(keep)

    def _mutate(p_ledger: dict):
        _verify_plan_tombstones(
            p_ledger, _load_verified_plan_archive(arch_path, error_cls),
            arch_exists=arch_path.exists(), error_cls=error_cls,
        )
        plans = p_ledger.get("plans") or {}
        keep = _compute_keep_plan_ids(plans, now_ts=now_ts, cutoff_sec=cutoff_sec)
        dropped = {pid: plans[pid] for pid in sorted(set(plans) - keep)}
        if not dropped:
            return [], len(keep)
        digests = _stage_and_verify_plan_archive(arch_path, p_ledger, dropped, now_ts, error_cls)
        tombstones = p_ledger.setdefault("archived_plans", {})
        receipts = p_ledger.get("receipts") if isinstance(p_ledger.get("receipts"), dict) else {}
        for pid, rec in dropped.items():
            anchor = rec.get("anchor") if isinstance(rec.get("anchor"), Mapping) else {}
            tombstones[pid] = {
                "plan_id": pid,
                "state": "superseded",
                "plan_sha256": anchor.get("plan_sha256"),
                "superseded_by": rec.get("superseded_by"),
                "superseded_at": rec.get("superseded_at"),
                "task_id": rec.get("task_id"),
                "archive_sha256": digests[pid],
                "archived_at": now_ts,
            }
            plans.pop(pid, None)
            receipts.pop(pid, None)
        return sorted(dropped), len(keep)

    _, (compacted_ids, retained_count) = mutate_plan_review_ledger(p_path, _mutate)
    return compacted_ids, retained_count
