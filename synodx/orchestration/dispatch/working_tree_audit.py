"""Layer 4: Uncommitted working-tree snapshot anchoring and packaged diff context."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
from collections.abc import Mapping, Sequence
from pathlib import Path

from synodx.orchestration.dispatch.working_tree_diff import (
    _collect_working_tree_diff,
    _untracked_unified_diff,
    build_working_tree_packaged_context,
    compute_working_tree_anchor,
    plan_advisory_diff_attachments,
    resolve_head_commit,
    summarize_diff_attachment_budget,
    write_working_tree_diff_attachment,
    write_working_tree_diff_attachment_detail,
)
from synodx.orchestration.dispatch.dispatch_executor_profile import snapshots_content_differ
from synodx.policy.allocator.capability_discovery_allocator import ADVISORY_ROLE_RE
from synodx.policy.plan_review.working_tree_quorum_rules import (
    is_passing_verdict_for_role, validate_wp_receipt_payload, working_tree_logical_audit_id, working_tree_wave_id,
)
from synodx.runtime.git_metric_diff import verify_metric_sync_evidence_live
from synodx.runtime.io_primitives import atomic_write_bytes
from synodx.runtime.paths import is_reparse_point, reject_reparse_chain, resolve_project_runtime_dir
from synodx.storage.ledgers.store_project_capability_matrix import encode_model_key

_SAFE_TOKEN_RE = re.compile(r'[^A-Za-z0-9_.-]+')


def _safe_slug(text: str, fallback: str) -> str:
    cleaned = _SAFE_TOKEN_RE.sub('-', str(text or '').strip()).strip('-')
    return cleaned[:64] if cleaned else fallback


def canonical_working_tree_run_dir(project_root: Path, wp_id: str, *, run_id: str | None = None) -> Path:
    """Compute canonical staging run directory without creating directories."""
    base = resolve_project_runtime_dir(Path(project_root).resolve()) / 'self-host-audits' / _safe_slug(wp_id, 'wt-audit')
    return (base / _safe_slug(run_id, 'run')) if isinstance(run_id, str) and run_id.strip() else base


def canonical_working_tree_staging_paths(project_root: Path, wp_id: str, role: str, *, run_id: str | None = None) -> tuple[Path, Path]:
    base = canonical_working_tree_run_dir(project_root, wp_id, run_id=run_id)
    slug = _safe_slug(role, 'seat')
    return base / f'{slug}-raw.md', base / f'{slug}-wp-receipt.json'


def default_working_tree_staging_paths(project_root: Path, wp_id: str, role: str, *, run_id: str | None = None) -> tuple[Path, Path]:
    raw_p, wp_p = canonical_working_tree_staging_paths(project_root, wp_id, role, run_id=run_id)
    raw_p.parent.mkdir(parents=True, exist_ok=True)
    return raw_p, wp_p


def write_working_tree_run_plan(project_root: Path, staging_dir: Path, payload: Mapping) -> tuple[Path, str]:
    rt_dir = resolve_project_runtime_dir(Path(project_root).resolve()).resolve()
    staging_dir.mkdir(parents=True, exist_ok=True)
    reject_reparse_chain(staging_dir)
    if is_reparse_point(staging_dir) or not staging_dir.resolve().is_relative_to(rt_dir):
        raise ValueError('working_tree_run_plan_outside_runtime')
    target = staging_dir / 'run-plan.json'
    if target.exists() or target.is_symlink():
        raise ValueError('working_tree_run_plan_collision')
    raw = (json.dumps(dict(payload), sort_keys=True, separators=(',', ':'), ensure_ascii=False) + '\n').encode('utf-8')
    atomic_write_bytes(target, raw, prefix='.run-plan.json.')
    return target, hashlib.sha256(raw).hexdigest()


def write_role_bound_audit_prompt(staging_raw_path: Path, role: str,
                                  base_prompt: str, *,
                                  anchor: Mapping | None = None) -> Path:
    """Write a per-seat prompt header binding role, first-line verdict, and snapshot."""
    if ADVISORY_ROLE_RE.fullmatch(role):
        verdict_rule = '"ADVISORY_VERDICT: PASS", "ADVISORY_VERDICT: CLEAR", or "ADVISORY_VERDICT: CONCERNS"'
    elif role == 'SUP' or role.startswith('SUP-'):
        verdict_rule = '"VERDICT: SUPPORT" or "VERDICT: BLOCK"'
    else:
        verdict_rule = '"VERDICT: PASS" or "VERDICT: CHANGES_REQUESTED"'
    anchor_lines = ''
    if isinstance(anchor, Mapping) and anchor.get('write_set'):
        ws = list(anchor['write_set'])
        anchor_lines = (
            f"- Working-Tree Snapshot: HEAD `{anchor.get('head_commit')}` -> Anchor `{anchor.get('code_anchor')}`\n"
            f"- Scoped Write-Set ({len(ws)} files): `{', '.join(ws)}`\n"
        )
    header = (
        f'[SYNODX SEAT BINDING]\n'
        f'- Assigned Audit Seat Role: `{role}`\n'
        f'- MANDATORY FIRST LINE: Your VERY FIRST non-empty output line MUST be exact: {verdict_rule} '
        f'(do NOT output verdict keywords belonging to another role).\n'
        f'- BLOCKER BAR (SEMANTIC CLOSEOUT): Vote `CHANGES_REQUESTED` / `BLOCK` ONLY for defects reachable on '
        f'real user/production paths (functional failure, data corruption, permission/isolation bypass, or '
        f'governance gate violation) within the scoped feature. List synthetic/theoretical corner cases or '
        f'out-of-scope refactors as non-blocking notes under `PASS` / `SUPPORT`; do NOT block closeout on '
        f'unbounded corner-case expansion.\n'
        f'{anchor_lines}\n'
    )
    target = staging_raw_path.parent / f'{staging_raw_path.stem}-prompt.md'
    target.write_text(header + base_prompt, encoding='utf-8')
    return target


def validate_explicit_working_tree_anchor(raw_anchor, computed_anchor: str,
                                          raw_base_commit=None, head_commit: str | None = None) -> None:
    """Fail-closed when caller supplies an explicit --code-anchor or --base-commit that mismatches."""
    if raw_anchor is not None:
        if not isinstance(raw_anchor, str) or not (ca := raw_anchor.strip().lower()):
            raise ValueError('invalid_code_anchor')
        if ca != str(computed_anchor).strip().lower():
            raise ValueError('audit_code_anchor_mismatch')
    if raw_base_commit is not None and head_commit is not None:
        if not isinstance(raw_base_commit, str) or re.fullmatch(r'[0-9a-f]{40}', (bc := raw_base_commit.strip().lower())) is None:
            raise ValueError('invalid_base_commit')
        if bc != str(head_commit).strip().lower():
            raise ValueError('audit_base_commit_mismatch')


def _snapshot_readable(snapshot) -> bool:
    return (
        isinstance(snapshot, Mapping)
        and snapshot.get('ok') is True
        and isinstance(snapshot.get('entries'), Mapping)
    )


def classify_working_tree_drift(before_anchor, after_anchor, repo_before, repo_after) -> str | None:
    """Classify batch-level working-tree drift; fail closed when evidence is unavailable."""
    if not isinstance(before_anchor, Mapping) or not isinstance(after_anchor, Mapping):
        return 'snapshot_unavailable'
    if not _snapshot_readable(repo_before) or not _snapshot_readable(repo_after):
        return 'snapshot_unavailable'
    before_head = before_anchor.get('head_commit')
    after_head = after_anchor.get('head_commit')
    if not (isinstance(before_head, str) and before_head.strip()
            and isinstance(after_head, str) and after_head.strip()):
        return 'snapshot_unavailable'
    if before_head != after_head or repo_before.get('head_sha') != repo_after.get('head_sha'):
        return 'head_changed'
    if (before_anchor.get('working_tree_sha256') != after_anchor.get('working_tree_sha256')
            or before_anchor.get('code_anchor') != after_anchor.get('code_anchor')
            or tuple(before_anchor.get('write_set') or ()) != tuple(after_anchor.get('write_set') or ())
            or before_anchor.get('files') != after_anchor.get('files')):
        return 'write_set_changed'
    if snapshots_content_differ(repo_before, repo_after):
        return 'outside_write_set_changed'
    return None


def build_working_tree_seat_args(args, root: Path, wp_id: str, slice_id: str,
                                 run_id: str, anchor: Mapping,
                                 write_set: list[str], role: str,
                                 base_prompt: str, exclude_fams: list[str],
                                 formal_fams: list[str],
                                 locked_pool: str | None = None) -> tuple[object, Path, Path]:
    """Construct isolated per-seat CLI namespace and gitignored staging paths."""
    validate_explicit_working_tree_anchor(
        getattr(args, 'code_anchor', None), str(anchor['code_anchor']),
        getattr(args, 'base_commit', None), anchor.get('head_commit'))
    raw_path, wp_path = default_working_tree_staging_paths(root, wp_id, role, run_id=run_id)
    seat_args = copy.copy(args)
    seat_args.task_file = write_role_bound_audit_prompt(raw_path, role, base_prompt, anchor=anchor)
    seat_args.working_tree, seat_args.working_tree_audit = True, False
    seat_args.audit_exec_seat, seat_args.audit_seat_pool = role, locked_pool
    seat_args._auto_preallocated_pool = bool(locked_pool)
    seat_args.wp_id, seat_args.slice_id = wp_id, slice_id
    seat_args.wave_id = working_tree_wave_id(run_id)
    seat_args.logical_audit_id = working_tree_logical_audit_id(run_id, role)
    seat_args.code_anchor = str(anchor['code_anchor'])
    seat_args.write_set, seat_args._structured_write_set = list(write_set), True
    seat_args.raw_output, seat_args.wp_audit_receipt = raw_path, wp_path
    seat_args.receipt = wp_path.parent / f'{role}-dispatch-receipt.json'
    seat_args.exclude_family, seat_args.formal_seat_family = list(exclude_fams), list(formal_fams)
    return seat_args, raw_path, wp_path


def _verify_working_tree_wp_receipt_detail(
    wp_path: Path, raw_path: Path, *, role: str, wp_id: str, code_anchor: str,
    dispatch_receipt: Mapping, slice_id: str | None = None, run_id: str | None = None,
) -> tuple[dict | None, str | None]:
    try:
        if not wp_path.is_file() or not raw_path.is_file():
            return None, 'wp_receipt_missing'
        wp_bytes, raw_bytes = wp_path.read_bytes(), raw_path.read_bytes()
        payload, raw_text = json.loads(wp_bytes.decode('utf-8')), raw_bytes.decode('utf-8')
    except (OSError, ValueError):
        return None, 'wp_receipt_unreadable'
    exec_blk = dispatch_receipt.get('execution') if isinstance(dispatch_receipt.get('execution'), Mapping) else {}
    exec_seat = exec_blk.get('executed_seat') if isinstance(exec_blk.get('executed_seat'), Mapping) else {}
    exp_id, exp_pool, exp_model = dispatch_receipt.get('dispatch_id'), str(exec_seat.get('pool') or '').strip(), str(exec_seat.get('model_id') or '').strip()
    if not isinstance(exp_id, str) or not exp_id.strip() or not exp_pool or not exp_model:
        return None, 'wp_receipt_binding_mismatch'
    meta, err = validate_wp_receipt_payload(
        payload, raw_text=raw_text, raw_sha=hashlib.sha256(raw_bytes).hexdigest(), raw_len=len(raw_bytes),
        role=role, code_anchor=code_anchor, expected_pool=exp_pool, expected_model=exp_model,
        expected_family=str(exec_seat.get('family') or ''), expected_profile_id=encode_model_key(exp_pool, exp_model),
        expected_wp_id=wp_id, expected_slice_id=slice_id, expected_dispatch_id=exp_id,
        expected_wave_id=(working_tree_wave_id(run_id) if run_id else None),
        expected_logical_audit_id=(working_tree_logical_audit_id(run_id, role) if run_id else None),
        output_block=dispatch_receipt.get('output') if isinstance(dispatch_receipt.get('output'), Mapping) else None,
        exec_seat=exec_seat, dispatch_receipt=dispatch_receipt, strict_mode=bool(run_id),
    )
    return ({**meta, 'wp_receipt_sha256': hashlib.sha256(wp_bytes).hexdigest()}, None) if (err is None and meta is not None) else (None, err or 'wp_receipt_binding_mismatch')


def verify_working_tree_wp_receipt(wp_path: Path, raw_path: Path, *, role: str, wp_id: str, code_anchor: str, dispatch_receipt: Mapping) -> tuple[str | None, str | None]:
    meta, err = _verify_working_tree_wp_receipt_detail(wp_path, raw_path, role=role, wp_id=wp_id, code_anchor=code_anchor, dispatch_receipt=dispatch_receipt)
    return (meta['verdict'], None) if meta is not None else (None, err)


def summarize_working_tree_seat_result(role: str, code: int, receipt: Mapping, raw_path: Path, wp_path: Path, *,
                                       wp_id: str, code_anchor: str, slice_id: str | None = None, run_id: str | None = None) -> dict:
    exec_block = receipt.get('execution') if isinstance(receipt.get('execution'), Mapping) else {}
    seat = exec_block.get('executed_seat') if isinstance(exec_block.get('executed_seat'), Mapping) else {}
    is_adv = bool(ADVISORY_ROLE_RE.fullmatch(role))
    meta, bind_err = (_verify_working_tree_wp_receipt_detail(wp_path, raw_path, role=role, wp_id=wp_id, code_anchor=code_anchor, dispatch_receipt=receipt, slice_id=slice_id, run_id=run_id) if code == 0 else (None, None))
    verdict = meta['verdict'] if meta else None
    raw_ps = receipt.get('process_spawned') if isinstance(receipt, Mapping) else None
    process_spawned = raw_ps if isinstance(raw_ps, bool) else (True if code == 0 else None)
    return {
        'role': role, 'ok': bool(code == 0 and bind_err is None and verdict and is_passing_verdict_for_role(role, verdict)),
        'exit_code': code, 'advisory_only': is_adv, 'voting_weight': 0 if is_adv else 1, 'status': receipt.get('status'),
        'process_spawned': process_spawned,
        'verdict': verdict, 'pool': seat.get('pool'), 'model_id': seat.get('model_id'), 'family': seat.get('family'),
        'profile_id': meta['profile_id'] if meta else seat.get('profile_id'), 'tier': meta['tier'] if meta else None,
        'tier_taxonomy_version': meta['tier_taxonomy_version'] if meta else None, 'wp_receipt_sha256': meta['wp_receipt_sha256'] if meta else None,
        'dispatch_id': receipt.get('dispatch_id'), 'wave_id': working_tree_wave_id(run_id) if run_id else None,
        'logical_audit_id': working_tree_logical_audit_id(run_id, role) if run_id else None,
        'duration_ms': exec_block.get('duration_ms'), 'error_code': receipt.get('code') or exec_block.get('error_code') or bind_err,
        'raw_output_path': str(raw_path), 'wp_audit_receipt_path': str(wp_path),
    }


def reject_working_tree_output_collision(project_root: Path, write_set: Sequence[str], *output_paths) -> None:
    root = Path(project_root).resolve()
    ws_norms = {os.path.normcase(str((root / rel).resolve(strict=False))) for rel in write_set if rel}
    for out in output_paths:
        if out is None or (isinstance(out, str) and not out.strip()):
            continue
        p = Path(out)
        cands = (p.resolve(strict=False), (root / p).resolve(strict=False)) if not p.is_absolute() else (p.resolve(strict=False),)
        for cand in cands:
            cn = os.path.normcase(str(cand))
            if any(cn == wn or cn.startswith(wn + os.sep) or wn.startswith(cn + os.sep) for wn in ws_norms):
                err = ValueError('working_tree_output_collides_with_writeset')
                setattr(err, 'suppress_receipt_write', True)
                raise err


def freeze_working_tree_run_plan(
    root: Path, wp_id: str, slice_id: str, run_id: str, code_anchor: str,
    scope_res: Mapping, authors: list[str], active_roles: tuple[str, ...],
    shortage_meta: Mapping, *, anchor: Mapping | None = None,
) -> dict:
    """Freeze immutable run-plan metadata for a working-tree audit quorum."""
    formal_roles = [r for r in active_roles if not ADVISORY_ROLE_RE.fullmatch(r)]
    ev_map = scope_res.get('metric_sync_evidence') if isinstance(scope_res, Mapping) else None
    exempt_paths = list(scope_res.get('metric_sync_exempt_paths') or ()) if isinstance(scope_res, Mapping) else []
    if isinstance(ev_map, Mapping) and ev_map:
        if not verify_metric_sync_evidence_live(root, ev_map, anchor=anchor):
            raise ValueError('working_tree_metric_sync_drifted')
    payload = {
        'schema': 'working-tree-audit-run-plan/1', 'wp_id': wp_id, 'slice_id': slice_id,
        'run_id': run_id, 'wave_id': working_tree_wave_id(run_id), 'code_anchor': code_anchor,
        'review_scope': scope_res['effective_scope'], 'author_families': list(authors),
        'required_formal_roles': formal_roles, 'dispatched_roles': list(active_roles),
        'logical_audit_ids': {r: working_tree_logical_audit_id(run_id, r) for r in active_roles},
        'shortage_triggered': bool(shortage_meta.get('triggered')),
        'shortage_strategy': shortage_meta.get('strategy') if shortage_meta.get('triggered') else None,
    }
    if isinstance(ev_map, Mapping) and ev_map:
        payload['metric_sync_exempt_paths'] = sorted(exempt_paths)
        payload['metric_sync_evidence'] = dict(ev_map)
    rp_path, rp_sha = write_working_tree_run_plan(
        root, canonical_working_tree_run_dir(root, wp_id, run_id=run_id), payload)
    return {'run_plan_path': str(rp_path), 'run_plan_sha256': rp_sha, 'required_formal_roles': formal_roles}


def build_working_tree_audit_receipt(
    *, schema: str, tier_taxonomy_version: int, status: str, all_ok: bool,
    scope_res: Mapping, rp_info: Mapping, shortage_meta: Mapping, root: Path,
    wp_id: str, slice_id: str, run_id: str, matrix_auto_synced: bool,
    overflow_rerouted: bool, promo_detail: Mapping, authors: list[str],
    distinct_formal: list[str], family_collision: bool, anchor_before: Mapping,
    drifted: bool, seat_rows: list[dict],
    advisory_warnings: Sequence[Mapping] | None = None,
    drift_reason: str | None = None,
) -> dict:
    rec = {
        'schema': schema, 'tier_taxonomy_version': tier_taxonomy_version,
        'status': status, 'all_passed': all_ok,
        'review_scope': scope_res['effective_scope'],
        'requested_review_scope': scope_res['requested_scope'],
        'review_depth': scope_res['review_depth'],
        'min_formal_seats': int(scope_res['min_formal_seats']),
        'routine_code_review_mode': str(scope_res.get('routine_code_review_mode') or 'formal'),
        'advisory_only_fastpath': bool(
            scope_res.get('routine_code_review_mode') == 'advisory_only'
            and not rp_info['required_formal_roles']
        ),
        'formal_quorum_satisfied': bool(all_ok and rp_info['required_formal_roles']),
        'prevent_routine_s1_spillover': bool(scope_res.get('prevent_routine_s1_spillover')),
        'escalated_from_routine': bool(scope_res['escalated_from_routine']),
        'escalated_to_major': bool(scope_res['escalated_to_major']),
        'escalation_reason': scope_res['escalation_reason'],
        'effective_audit_role_min_tiers': dict(scope_res['effective_audit_role_min_tiers']),
        'required_formal_roles': rp_info['required_formal_roles'],
        'shortage_triggered': bool(shortage_meta.get('triggered')),
        'shortage_strategy': shortage_meta.get('strategy') if shortage_meta.get('triggered') else None,
        'run_plan_path': rp_info['run_plan_path'], 'run_plan_sha256': rp_info['run_plan_sha256'],
        'project_root': str(root), 'wp_id': wp_id, 'slice_id': slice_id, 'run_id': run_id,
        'matrix_auto_synced': matrix_auto_synced,
        'overflow_rerouted_to_readonly_repo': overflow_rerouted,
        'overflow_promotion_detail': dict(promo_detail),
        'author_families': authors, 'distinct_formal_families': distinct_formal,
        'family_collision': family_collision, 'working_tree_anchor': anchor_before,
        'working_tree_drifted': drifted, 'drift_reason': drift_reason, 'seats': seat_rows,
    }
    ev_map = scope_res.get('metric_sync_evidence') if isinstance(scope_res, Mapping) else None
    if isinstance(ev_map, Mapping) and ev_map:
        rec['metric_sync_exempt_paths'] = sorted(scope_res.get('metric_sync_exempt_paths') or ())
        rec['metric_sync_evidence'] = dict(ev_map)
    if advisory_warnings:
        rec['advisory_warnings'] = [dict(w) for w in advisory_warnings]
    return rec


def resolve_working_tree_audit_status(
    seat_rows: Sequence[Mapping], *, drifted: bool, family_collision: bool, all_ok: bool,
) -> str:
    """Resolve canonical working-tree receipt status from seat rows and drift/collision flags."""
    if drifted:
        return 'working_tree_drifted'
    if family_collision:
        return 'quorum_family_collision'
    if all_ok:
        return 'passed'
    if any(
        (row.get('verdict') and not row.get('ok'))
        or str(row.get('verdict') or '').strip().upper() == 'CONCERNS'
        for row in seat_rows
    ):
        return 'changes_requested'
    if any(row.get('status') == 'hold' for row in seat_rows):
        return 'hold'
    return 'failed'


def build_parallel_prealloc_plan(
    sel: object,
    formal_roles: tuple[str, ...],
    explicit_adv: tuple[str, ...],
    *,
    adv_ro: bool,
) -> tuple[dict[str, dict] | None, dict]:
    """Validate select_seats output into a disjoint parallel preallocation plan."""
    if not isinstance(sel, Mapping) or sel.get('ok') is not True:
        return None, {}
    plan = {
        str(s['role']): {
            'pool': str(s['pool']), 'model': str(s.get('model') or s['model_id']),
            'family': str(s.get('family') or '').strip().lower(), 'is_advisory': False,
        }
        for s in (sel.get('audit_seats') or ())
        if isinstance(s, Mapping) and s.get('role') in formal_roles
    }
    fams = [v['family'] for v in plan.values() if v['family']]
    qsr = sel.get('quorum_shortage_resolution') if isinstance(sel, Mapping) else None
    shortage_triggered = isinstance(qsr, Mapping) and qsr.get('triggered') is True
    adv_rows = [s for s in (sel.get('advisory_seats') or ())
                if isinstance(s, Mapping) and s.get('role')]
    req_adv = (shortage_triggered
               and qsr.get('strategy') in ('advisory_plus_1r1s', 'advisory_plus_2r1s_degraded'))
    shortage_ok = shortage_triggered and len(plan) >= 2 and (not req_adv or bool(adv_rows))
    if adv_rows:
        qsr_reqs = (qsr.get('audit_role_requirements') if isinstance(qsr, Mapping) else None) or {}
        for s in adv_rows:
            r_name = str(s['role'])
            r_ta = 'readonly_repo' if adv_ro else (qsr_reqs.get(r_name) or {}).get('required_tool_access', 'any')
            plan[r_name] = {
                'pool': str(s['pool']), 'model': str(s.get('model') or s['model_id']),
                'family': str(s.get('family') or '').strip().lower(),
                'is_advisory': True, 'required_tool_access': r_ta,
            }
    ok_plan = (plan if len(fams) == len(set(fams))
               and all(r in plan for r in explicit_adv)
               and (len([v for v in plan.values() if not v.get('is_advisory')]) == len(formal_roles)
                    or shortage_ok) else None)
    shortage_meta = (
        {'triggered': True, 'strategy': qsr.get('strategy'), 'resolution': dict(qsr)}
        if shortage_ok and isinstance(qsr, Mapping) else {}
    )
    return ok_plan, shortage_meta
