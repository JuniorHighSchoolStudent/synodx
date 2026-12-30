"""Layer 4: Uncommitted working-tree snapshot anchoring and packaged diff context."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path

from synodx.orchestration.dispatch.dispatch_prompt_helpers import (
    _normalize_write_set,
    _packaged_fail,
)
from synodx.policy.allocator.capability_discovery_allocator import ADVISORY_ROLE_RE
from synodx.policy.routing.user_selection_policy import DEFAULT_PACKAGED_CONTEXT_MAX_BYTES
from synodx.runtime.paths import reject_reparse_chain, resolve_project_runtime_dir

_SAFE_TOKEN_RE = re.compile(r'[^A-Za-z0-9_.-]+')
_FORMAL_PASSING_VERDICTS = frozenset({'PASS', 'SUPPORT'})
_ADVISORY_COMPLETED_VERDICTS = frozenset({'PASS', 'CLEAR', 'CONCERNS'})


def _safe_slug(text: str, fallback: str) -> str:
    cleaned = _SAFE_TOKEN_RE.sub('-', str(text or '').strip()).strip('-')
    return cleaned[:64] if cleaned else fallback


def resolve_head_commit(project_root: Path) -> str:
    """Resolve current Git HEAD 40-char commit SHA fail-closed."""
    proc = subprocess.run(
        ['git', '-C', str(project_root), 'rev-parse', '--verify', 'HEAD^{commit}'],
        capture_output=True, text=True, check=False,
    )
    sha = (proc.stdout or '').strip().lower()
    if proc.returncode != 0 or re.fullmatch(r'[0-9a-f]{40}', sha) is None:
        raise ValueError('working_tree_head_unavailable')
    return sha


def compute_working_tree_anchor(project_root: Path,
                                write_set: Sequence[str] | None) -> dict:
    """Compute a deterministic 40-hex code_anchor over HEAD + write_set working-tree bytes."""
    root = Path(project_root).resolve()
    norm_ws, _bad = _normalize_write_set(write_set)
    if not norm_ws:
        raise ValueError('working_tree_write_set_required')
    head_sha = resolve_head_commit(root)
    files: list[dict] = []
    for rel in sorted(dict.fromkeys(norm_ws)):
        target = root / rel
        reject_reparse_chain(target)
        resolved = target.resolve(strict=False)
        if resolved == root or root not in resolved.parents:
            raise ValueError('invalid_writeset_path')
        if target.is_file():
            raw = target.read_bytes()
            f_mode = os.lstat(target).st_mode & 0o7777
            files.append({'path': rel, 'status': 'present', 'bytes': len(raw), 'mode': f_mode, 'sha256': hashlib.sha256(raw).hexdigest()})
        elif not target.exists():
            files.append({'path': rel, 'status': 'deleted', 'bytes': 0, 'mode': None, 'sha256': None})
        else:
            raise ValueError('packaged_context_unsupported_object')
    canonical = json.dumps({'head_commit': head_sha, 'files': files}, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode('utf-8')
    full_sha = hashlib.sha256(canonical).hexdigest()
    return {
        'mode': 'working_tree', 'head_commit': head_sha, 'code_anchor': full_sha[:40],
        'working_tree_sha256': full_sha, 'file_count': len(files),
        'write_set': [row['path'] for row in files], 'files': files,
    }


def default_working_tree_staging_paths(project_root: Path, wp_id: str,
                                       role: str, *,
                                       run_id: str | None = None) -> tuple[Path, Path]:
    """Allocate safe gitignored staging files for a working-tree audit seat."""
    base = (resolve_project_runtime_dir(Path(project_root).resolve())
            / 'self-host-audits' / _safe_slug(wp_id, 'wt-audit'))
    if isinstance(run_id, str) and run_id.strip():
        base = base / _safe_slug(run_id, 'run')
    base.mkdir(parents=True, exist_ok=True)
    role_slug = _safe_slug(role, 'seat')
    return base / f'{role_slug}-raw.md', base / f'{role_slug}-wp-receipt.json'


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


def write_working_tree_diff_attachment(project_root: Path, staging_dir: Path,
                                       write_set: Sequence[str] | None,
                                       *, max_bytes: int = 1048576) -> Path | None:
    """Materialize a unified working-tree diff file for packaged-only advisory seats."""
    root = Path(project_root).resolve()
    norm_ws, _bad = _normalize_write_set(write_set)
    if not norm_ws:
        return None
    present_texts: dict[str, str] = {}
    for rel in norm_ws:
        target = root / rel
        if target.is_file() and not target.is_symlink():
            try:
                present_texts[rel] = target.read_bytes().decode('utf-8')
            except (OSError, UnicodeDecodeError):
                continue
    diff_bytes, _err = _collect_working_tree_diff(root, norm_ws, present_texts, max_bytes)
    if not diff_bytes:
        return None
    out = staging_dir / 'working-tree-advisory.diff'
    out.write_bytes(diff_bytes)
    return out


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
    seat_args.code_anchor = str(anchor['code_anchor'])
    seat_args.write_set, seat_args._structured_write_set = list(write_set), True
    seat_args.raw_output, seat_args.wp_audit_receipt = raw_path, wp_path
    seat_args.receipt = wp_path.parent / f'{role}-dispatch-receipt.json'
    seat_args.exclude_family, seat_args.formal_seat_family = list(exclude_fams), list(formal_fams)
    return seat_args, raw_path, wp_path


def _expected_verdicts_for_role(role: str) -> tuple[str, tuple[str, ...]]:
    if ADVISORY_ROLE_RE.match(role):
        return 'ADVISORY_VERDICT: ', tuple(_ADVISORY_COMPLETED_VERDICTS)
    if role == 'REVIEW' or role.startswith('REVIEW-'):
        return 'VERDICT: ', ('PASS', 'CHANGES_REQUESTED')
    if role == 'SUP' or role.startswith('SUP-'):
        return 'VERDICT: ', ('SUPPORT', 'BLOCK')
    return 'VERDICT: ', ()


def verify_working_tree_wp_receipt(wp_path: Path, raw_path: Path, *, role: str, wp_id: str,
                                   code_anchor: str, dispatch_receipt: Mapping) -> tuple[str | None, str | None]:
    """Validate WP audit receipt cryptographic, identity, and raw-verdict bindings."""
    try:
        if not wp_path.is_file() or not raw_path.is_file():
            return None, 'wp_receipt_missing'
        payload = json.loads(wp_path.read_text(encoding='utf-8'))
        raw_bytes = raw_path.read_bytes()
        raw_sha = hashlib.sha256(raw_bytes).hexdigest()
        raw_text = raw_bytes.decode('utf-8')
    except (OSError, ValueError):
        return None, 'wp_receipt_unreadable'
    if not isinstance(payload, Mapping) or payload.get('schema') != 'wp-audit-receipt/1':
        return None, 'wp_receipt_schema_invalid'
    exec_blk = dispatch_receipt.get('execution') if isinstance(dispatch_receipt.get('execution'), Mapping) else {}
    exec_seat = exec_blk.get('executed_seat') if isinstance(exec_blk.get('executed_seat'), Mapping) else {}
    out_blk = dispatch_receipt.get('output') if isinstance(dispatch_receipt.get('output'), Mapping) else None
    wp_seat = payload.get('seat') if isinstance(payload.get('seat'), Mapping) else {}
    exp_id, exp_pool, exp_model = dispatch_receipt.get('dispatch_id'), exec_seat.get('pool'), exec_seat.get('model_id')
    exp_fam, got_fam = str(exec_seat.get('family') or '').strip().lower(), str(wp_seat.get('family') or '').strip().lower()
    out_bad = isinstance(out_blk, Mapping) and (
        ('sha256' in out_blk and out_blk.get('sha256') != raw_sha)
        or ('bytes' in out_blk and out_blk.get('bytes') != len(raw_bytes)))
    if (out_bad or payload.get('wp_id') != wp_id or payload.get('code_anchor_commit') != code_anchor
            or not isinstance(exp_id, str) or not exp_id.strip() or payload.get('dispatch_id') != exp_id
            or wp_seat.get('role') != role or not exp_pool or wp_seat.get('pool') != exp_pool
            or not exp_model or wp_seat.get('model_id') != exp_model or not exp_fam or got_fam != exp_fam
            or payload.get('raw_receipt_sha256') != raw_sha):
        return None, 'wp_receipt_binding_mismatch'
    verdict = payload.get('verdict')
    if not isinstance(verdict, str) or not (v := verdict.strip()):
        return None, 'wp_receipt_verdict_missing'
    prefix, role_allowed = _expected_verdicts_for_role(role)
    first = next((l.strip() for l in raw_text.splitlines() if l.strip()), '')
    if v not in role_allowed or first != f'{prefix}{v}':
        return None, 'wp_receipt_binding_mismatch'
    return v, None


def summarize_working_tree_seat_result(role: str, code: int, receipt: Mapping, raw_path: Path,
                                       wp_path: Path, *, wp_id: str, code_anchor: str) -> dict:
    """Verify WP receipt bindings and summarize a formal or 0-weight advisory seat."""
    exec_block = receipt.get('execution') if isinstance(receipt.get('execution'), Mapping) else {}
    seat = exec_block.get('executed_seat') if isinstance(exec_block.get('executed_seat'), Mapping) else {}
    is_adv = bool(ADVISORY_ROLE_RE.match(role))
    verdict, bind_err = (verify_working_tree_wp_receipt(
        wp_path, raw_path, role=role, wp_id=wp_id, code_anchor=code_anchor, dispatch_receipt=receipt)
        if code == 0 else (None, None))
    passed = bool(code == 0 and bind_err is None and verdict in (_ADVISORY_COMPLETED_VERDICTS if is_adv else _FORMAL_PASSING_VERDICTS))
    return {
        'role': role, 'ok': passed, 'exit_code': code, 'advisory_only': is_adv, 'voting_weight': 0 if is_adv else 1,
        'status': receipt.get('status'), 'verdict': verdict, 'pool': seat.get('pool'), 'model_id': seat.get('model_id'),
        'family': seat.get('family'), 'profile_id': seat.get('profile_id'), 'dispatch_id': receipt.get('dispatch_id'),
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


def _untracked_unified_diff(rel: str, text: str) -> bytes:
    lines = text.splitlines()
    hdr = f'diff --git a/{rel} b/{rel}\nnew file mode 100644\n--- /dev/null\n+++ b/{rel}\n@@ -0,0 +1,{len(lines)} @@\n'
    return (hdr + ''.join(f'+{line}\n' for line in lines)).encode('utf-8')


def _collect_working_tree_diff(root: Path, norm_ws: list[str],
                               present_texts: Mapping[str, str],
                               remaining_bytes: int) -> tuple[bytes | None, str | None]:
    ht = subprocess.run(['git', '-C', str(root), '--literal-pathspecs', 'ls-tree', '-r', '-z',
                         '--name-only', 'HEAD', '--', *norm_ws], capture_output=True, check=False)
    lf = subprocess.run(['git', '-C', str(root), '--literal-pathspecs', 'ls-files', '-z',
                         '--', *norm_ws], capture_output=True, check=False)
    if ht.returncode != 0 or lf.returncode != 0:
        return None, 'packaged_context_unsupported_object'
    try:
        in_head_or_index = {raw.decode('utf-8') for out in (ht.stdout, lf.stdout)
                            for raw in out.split(b'\x00') if raw}
    except UnicodeDecodeError:
        return None, 'packaged_context_unsupported_object'
    chunks: list[bytes] = []
    if in_head_or_index:
        diff_proc = subprocess.run(
            ['git', '-C', str(root), '--literal-pathspecs', '-c', 'core.quotepath=false',
             'diff', '--relative', '--no-ext-diff', '--no-textconv', '--no-color', 'HEAD', '--',
             *sorted(in_head_or_index)],
            capture_output=True, check=False,
        )
        if diff_proc.returncode != 0 or b'\x00' in diff_proc.stdout:
            return None, 'packaged_context_unsupported_object'
        try:
            diff_proc.stdout.decode('utf-8')
        except UnicodeDecodeError:
            return None, 'packaged_context_unsupported_object'
        chunks.append(diff_proc.stdout)
    for rel in norm_ws:
        if rel not in in_head_or_index and rel in present_texts:
            chunks.append(_untracked_unified_diff(rel, present_texts[rel]))
    diff_bytes = b''.join(chunks)
    if len(diff_bytes) > remaining_bytes:
        return None, 'packaged_context_exceeds_byte_limit'
    return diff_bytes, None


def build_working_tree_packaged_context(
    project_root: Path | str,
    *,
    write_set: Sequence[str] | None,
    code_anchor: str | None = None,
    max_bytes: int = DEFAULT_PACKAGED_CONTEXT_MAX_BYTES,
    max_files: int = 20,
) -> dict:
    """Build packaged diff + live file blobs for uncommitted working-tree write_set."""
    root = Path(project_root).resolve()
    norm_ws, bad_ws = _normalize_write_set(write_set)
    if not norm_ws:
        return _packaged_fail('packaged_context_unsupported_object',
                              unsupported_object=True, offending_paths=bad_ws or [])
    if len(norm_ws) > max_files:
        return _packaged_fail('packaged_context_exceeds_file_limit',
                              overflow=True, file_count=len(norm_ws))
    try:
        anchor = compute_working_tree_anchor(root, norm_ws)
    except ValueError as err:
        return _packaged_fail(str(err))
    if code_anchor is not None and code_anchor != anchor['code_anchor']:
        return _packaged_fail('audit_code_anchor_mismatch')
    anchor_sha = anchor['code_anchor']
    blob_blocks: list[tuple[dict, str]] = []
    present_texts: dict[str, str] = {}
    deleted_paths: list[str] = []
    snapshot_bytes = 0
    for rel in norm_ws:
        target = root / rel
        try:
            reject_reparse_chain(target)
        except ValueError:
            return _packaged_fail('packaged_context_unsupported_object',
                                  unsupported_object=True, offending_paths=[rel])
        if not target.exists():
            deleted_paths.append(rel)
            continue
        raw = target.read_bytes()
        if b'\x00' in raw:
            return _packaged_fail('packaged_context_unsupported_object',
                                  unsupported_object=True, offending_paths=[rel])
        try:
            text = raw.decode('utf-8')
        except UnicodeDecodeError:
            return _packaged_fail('packaged_context_unsupported_object',
                                  unsupported_object=True, offending_paths=[rel])
        snapshot_bytes += len(raw)
        if snapshot_bytes > max_bytes:
            return _packaged_fail('packaged_context_exceeds_byte_limit', overflow=True)
        present_texts[rel] = text
        blob_blocks.append(({
            'kind': 'working_tree_blob', 'path': rel, 'code_anchor': anchor_sha,
            'sha256': hashlib.sha256(raw).hexdigest(), 'bytes': len(raw),
        }, text))
    diff_bytes, diff_err = _collect_working_tree_diff(root, norm_ws, present_texts, max_bytes - snapshot_bytes)
    if diff_bytes is None:
        return _packaged_fail(diff_err or 'packaged_context_unsupported_object',
                              overflow=(diff_err == 'packaged_context_exceeds_byte_limit'),
                              unsupported_object=(diff_err == 'packaged_context_unsupported_object'))
    diff_rec = {
        'kind': 'working_tree_diff', 'path': f"working-tree-diff:{anchor['head_commit'][:12]}..{anchor_sha[:12]}",
        'code_anchor': anchor_sha, 'base_commit': anchor['head_commit'], 'write_set': list(norm_ws),
        'sha256': hashlib.sha256(diff_bytes).hexdigest(), 'bytes': len(diff_bytes),
    }
    blocks = [(diff_rec, diff_bytes.decode('utf-8')), *blob_blocks]
    return {
        'ok': True, 'overflow': False, 'unsupported_object': False, 'reason': None,
        'blocks': blocks, 'materials': [rec for rec, _ in blocks],
        'summary': {
            'mode': 'working_tree_packaged', 'code_anchor': anchor_sha, 'base_commit': anchor['head_commit'],
            'working_tree_sha256': anchor['working_tree_sha256'], 'file_count': len(norm_ws),
            'deleted_paths': deleted_paths, 'diff_bytes': len(diff_bytes), 'snapshot_bytes': snapshot_bytes,
            'total_bytes': snapshot_bytes + len(diff_bytes), 'context_completeness': 'write_set_scoped',
        },
    }
