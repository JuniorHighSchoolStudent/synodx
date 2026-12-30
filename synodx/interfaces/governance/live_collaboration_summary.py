"""Layer 6: Read-only zero-create multi-agent collaboration summary from runtime ledgers."""

from __future__ import annotations

import json
import time
from collections.abc import Mapping
from pathlib import Path

from synodx.orchestration.projects.project_collab_inbox_reader import classify_collab_ledger_error
from synodx.policy.quorum.role_handshake_policy import (
    TERMINAL_HANDSHAKE_STATES,
    apply_atomic_expiry_check,
)
from synodx.runtime.paths import resolve_project_runtime_dir
from synodx.storage.ledgers.store_role_handshakes import load_handshake_ledger
from synodx.storage.ledgers.store_session_thread_ledger import (
    load_session_ledger,
    locked_session_ledger,
)


def _read_matrix_families_and_pools(rt_dir: Path) -> tuple[set[str], set[str]]:
    m_path = rt_dir / "project-capability-matrix.json"
    families, pools = set(), set()
    if not m_path.is_file():
        return families, pools
    try:
        doc = json.loads(m_path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, ValueError):
        return families, pools
    if not isinstance(doc, Mapping):
        return families, pools
    for row in (doc.get("models") or {}).values():
        if not isinstance(row, Mapping) or row.get("available") is False:
            continue
        pool = str(row.get("pool") or "").strip()
        fam = str(row.get("origin_family") or "").strip().lower()
        if pool:
            pools.add(pool)
        if fam and fam not in ("unknown", "local-runtime", "configured-pool"):
            families.add(fam)
    return families, pools


def _summarize_sessions_dimension(
    s_path: Path, families: set[str], pools: set[str], ledger_alerts: list[dict],
) -> dict:
    active_sess, sup_sess, arch_sess, pending_res = 0, 0, 0, 0
    by_mode: dict[str, int] = {}
    if s_path.is_file():
        try:
            with locked_session_ledger(s_path):
                s_doc = load_session_ledger(s_path)
            arch_sess = len(s_doc.get("archived_sessions") or {})
            for item in (s_doc.get("rotation_reservations") or {}).values():
                if isinstance(item, Mapping) and item.get("consumed") is not True:
                    pending_res += 1
            for rec in (s_doc.get("sessions") or {}).values():
                if not isinstance(rec, Mapping):
                    continue
                pool = str(rec.get("pool") or "").strip()
                fam = str(rec.get("declared_family") or "").strip().lower()
                if pool:
                    pools.add(pool)
                if fam and fam != "unknown":
                    families.add(fam)
                if rec.get("status") == "superseded" or rec.get("pending_rotation_intent") is not None:
                    sup_sess += 1
                else:
                    active_sess += 1
                    mode = str(rec.get("interaction_mode") or "unspecified")
                    by_mode[mode] = by_mode.get(mode, 0) + 1
        except Exception as err:
            ledger_alerts.append({
                "code": "collab_ledger_error",
                "ledger": "session",
                "reason": classify_collab_ledger_error(err),
            })
    return {
        "active_count": active_sess,
        "superseded_count": sup_sess,
        "archived_count": arch_sess,
        "pending_relay_reservations": pending_res,
        "by_interaction_mode": by_mode,
    }


def _summarize_handshakes_dimension(h_path: Path, ledger_alerts: list[dict]) -> dict:
    total_hs, active_hs, attn_hs, held_claims, fenced_claims, leases, arch_hs = 0, 0, 0, 0, 0, 0, 0
    now_int = int(time.time())
    if h_path.is_file():
        try:
            h_doc = load_handshake_ledger(h_path)
            arch_hs = len(h_doc.get("archived_handshakes") or {})
            leases = len(h_doc.get("scheduler_leases") or {})
            for raw_rec in (h_doc.get("handshakes") or {}).values():
                if not isinstance(raw_rec, Mapping):
                    continue
                total_hs += 1
                rec = dict(raw_rec)
                apply_atomic_expiry_check(rec, now_int)
                st, occ = rec.get("state"), rec.get("claim_occupancy")
                if st not in TERMINAL_HANDSHAKE_STATES:
                    active_hs += 1
                if occ == "held":
                    held_claims += 1
                elif occ == "fenced_stop_unproven":
                    fenced_claims += 1
                if st in ("input_required", "delivered") or occ == "fenced_stop_unproven":
                    attn_hs += 1
        except Exception as err:
            ledger_alerts.append({
                "code": "collab_ledger_error",
                "ledger": "handshake",
                "reason": classify_collab_ledger_error(err),
            })
    return {
        "total_live": total_hs,
        "active_count": active_hs,
        "needs_attention_count": attn_hs,
        "held_write_claims": held_claims,
        "fenced_stop_unproven_claims": fenced_claims,
        "active_scheduler_leases": leases,
        "archived_count": arch_hs,
    }


def summarize_live_multi_agent_collaboration(project_root: Path | str) -> dict:
    """Derive live Desktop session & handshake status without creating any files."""
    root = Path(project_root)
    rt_dir = resolve_project_runtime_dir(root)
    s_path, h_path = rt_dir / "session-ledger.json", rt_dir / "handshakes" / "ledger.json"
    m_path = rt_dir / "project-capability-matrix.json"
    if not (s_path.is_file() or h_path.is_file() or m_path.is_file()):
        return {"status": "unknown", "source": "auto_ssot_derived"}
    families, pools = _read_matrix_families_and_pools(rt_dir)
    ledger_alerts: list[dict] = []
    sess_view = _summarize_sessions_dimension(s_path, families, pools, ledger_alerts)
    hs_view = _summarize_handshakes_dimension(h_path, ledger_alerts)
    from synodx.orchestration.sessions.session_chain_service import summarize_session_chains
    chain_view = summarize_session_chains(root)
    has_live = (
        sess_view["active_count"] > 0
        or hs_view["active_count"] > 0
        or sess_view["pending_relay_reservations"] > 0
        or chain_view.get("hold_count", 0) > 0
    )
    status = "degraded" if ledger_alerts else ("active" if has_live else "ready")
    return {
        "status": status,
        "source": "auto_ssot_derived",
        "ledger_alerts": ledger_alerts,
        "origin_family_count": len(families),
        "origin_families": sorted(families),
        "backend_pool_count": len(pools),
        "pools": sorted(pools),
        "desktop_sessions": sess_view,
        "handshakes": hs_view,
        "session_chains": chain_view,
    }
