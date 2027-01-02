"""Layer 4: Uncommitted working-tree snapshot anchoring, diff collection, and packaged context."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path

from synodx.orchestration.dispatch.dispatch_prompt_helpers import _normalize_write_set, _packaged_fail
from synodx.policy.routing.user_selection_policy import DEFAULT_PACKAGED_CONTEXT_MAX_BYTES
from synodx.runtime.execution.replay_seam import require_replay_seam_or_none
from synodx.runtime.paths import reject_reparse_chain


def resolve_head_commit(project_root: Path) -> str:
    """Resolve current Git HEAD 40-char commit SHA fail-closed."""
    seam = require_replay_seam_or_none("io.git.working_tree_diff")
    if seam is not None and seam.mode == "no_subprocess_isolated_fs":
        ex = seam.intercept_local_git("rev_parse_head", root=project_root)
        sha = str(ex.head_commit or "").strip().lower() if ex is not None else ""
        if re.fullmatch(r'[0-9a-f]{40}', sha) is None:
            raise ValueError('working_tree_head_unavailable')
        return sha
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
            files.append({
                'path': rel, 'status': 'present', 'bytes': len(raw),
                'mode': f_mode, 'sha256': hashlib.sha256(raw).hexdigest(),
            })
        elif not target.exists():
            files.append({
                'path': rel, 'status': 'deleted', 'bytes': 0,
                'mode': None, 'sha256': None,
            })
        else:
            raise ValueError('packaged_context_unsupported_object')
    canonical = json.dumps(
        {'head_commit': head_sha, 'files': files},
        sort_keys=True, separators=(',', ':'), ensure_ascii=True,
    ).encode('utf-8')
    full_sha = hashlib.sha256(canonical).hexdigest()
    return {
        'mode': 'working_tree', 'head_commit': head_sha, 'code_anchor': full_sha[:40],
        'working_tree_sha256': full_sha, 'file_count': len(files),
        'write_set': [row['path'] for row in files], 'files': files,
    }


def _untracked_unified_diff(rel: str, text: str) -> bytes:
    lines = text.splitlines()
    hdr = (
        f'diff --git a/{rel} b/{rel}\nnew file mode 100644\n'
        f'--- /dev/null\n+++ b/{rel}\n@@ -0,0 +1,{len(lines)} @@\n'
    )
    return (hdr + ''.join(f'+{line}\n' for line in lines)).encode('utf-8')


def _collect_working_tree_diff(root: Path, norm_ws: list[str],
                               present_texts: Mapping[str, str],
                               remaining_bytes: int) -> tuple[bytes | None, str | None]:
    seam = require_replay_seam_or_none("io.git.working_tree_diff")
    if seam is not None and seam.mode == "no_subprocess_isolated_fs":
        ex = seam.intercept_local_git("working_tree_diff", root=root)
        diff_bytes = bytes(ex.diff_bytes) if ex is not None else b""
        if len(diff_bytes) > remaining_bytes:
            return None, 'packaged_context_exceeds_byte_limit'
        return diff_bytes, None
    ht = subprocess.run(
        ['git', '-C', str(root), '--literal-pathspecs', 'ls-tree', '-r', '-z',
         '--name-only', 'HEAD', '--', *norm_ws], capture_output=True, check=False)
    lf = subprocess.run(
        ['git', '-C', str(root), '--literal-pathspecs', 'ls-files', '-z',
         '--', *norm_ws], capture_output=True, check=False)
    if ht.returncode != 0 or lf.returncode != 0:
        return None, 'packaged_context_unsupported_object'
    try:
        in_head_or_index = {
            raw.decode('utf-8') for out in (ht.stdout, lf.stdout)
            for raw in out.split(b'\x00') if raw
        }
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


def summarize_diff_attachment_budget(project_root: Path,
                                     write_set: Sequence[str] | None,
                                     *, max_bytes: int = 1048576) -> dict:
    """Measure working-tree diff attachment budget fail-closed without silent truncation."""
    root = Path(project_root).resolve()
    norm_ws, bad_ws = _normalize_write_set(write_set)
    if not norm_ws:
        return {
            'ok': False, 'overflow': False, 'unsupported_object': True,
            'reason': 'packaged_context_unsupported_object',
            'bytes': 0, 'max_bytes': int(max_bytes), 'offending_paths': bad_ws or [],
        }
    present_texts: dict[str, str] = {}
    for rel in norm_ws:
        target = root / rel
        try:
            reject_reparse_chain(target)
        except ValueError:
            return {
                'ok': False, 'overflow': False, 'unsupported_object': True,
                'reason': 'packaged_context_unsupported_object',
                'bytes': 0, 'max_bytes': int(max_bytes), 'offending_paths': [rel],
            }
        if not target.exists():
            continue
        if not target.is_file():
            return {
                'ok': False, 'overflow': False, 'unsupported_object': True,
                'reason': 'packaged_context_unsupported_object',
                'bytes': 0, 'max_bytes': int(max_bytes), 'offending_paths': [rel],
            }
        raw = target.read_bytes()
        if b'\x00' in raw:
            return {
                'ok': False, 'overflow': False, 'unsupported_object': True,
                'reason': 'packaged_context_unsupported_object',
                'bytes': 0, 'max_bytes': int(max_bytes), 'offending_paths': [rel],
            }
        try:
            present_texts[rel] = raw.decode('utf-8')
        except UnicodeDecodeError:
            return {
                'ok': False, 'overflow': False, 'unsupported_object': True,
                'reason': 'packaged_context_unsupported_object',
                'bytes': 0, 'max_bytes': int(max_bytes), 'offending_paths': [rel],
            }
    diff_bytes, diff_err = _collect_working_tree_diff(root, norm_ws, present_texts, int(max_bytes))
    if diff_bytes is None:
        return {
            'ok': False,
            'overflow': diff_err == 'packaged_context_exceeds_byte_limit',
            'unsupported_object': diff_err == 'packaged_context_unsupported_object',
            'reason': diff_err or 'packaged_context_unsupported_object',
            'bytes': 0, 'max_bytes': int(max_bytes),
        }
    return {
        'ok': True, 'overflow': False, 'unsupported_object': False, 'reason': None,
        'bytes': len(diff_bytes), 'max_bytes': int(max_bytes), 'diff_bytes': diff_bytes,
    }


def write_working_tree_diff_attachment_detail(
    project_root: Path, staging_dir: Path,
    write_set: Sequence[str] | None,
    *, max_bytes: int = 1048576,
) -> tuple[Path | None, str | None]:
    """Materialize unified working-tree diff file or return fail-closed error code."""
    budget = summarize_diff_attachment_budget(project_root, write_set, max_bytes=max_bytes)
    if not budget.get('ok'):
        return None, str(budget.get('reason') or 'packaged_context_unsupported_object')
    diff_bytes = budget.get('diff_bytes')
    if not diff_bytes:
        return None, 'working_tree_diff_empty'
    staging_dir.mkdir(parents=True, exist_ok=True)
    out = staging_dir / 'working-tree-advisory.diff'
    out.write_bytes(diff_bytes)
    return out, None


def write_working_tree_diff_attachment(project_root: Path, staging_dir: Path,
                                       write_set: Sequence[str] | None,
                                       *, max_bytes: int = 1048576) -> Path | None:
    """Materialize a unified working-tree diff file for packaged-only advisory seats."""
    out, _err = write_working_tree_diff_attachment_detail(
        project_root, staging_dir, write_set, max_bytes=max_bytes,
    )
    return out


def plan_advisory_diff_attachments(
    project_root: Path,
    run_dir: Path,
    write_set: Sequence[str] | None,
    *,
    cand_roles: Sequence[str],
    decoupled_roles: frozenset[str] | set[str],
    caller_roles: Sequence[str],
    require_advisory: bool,
) -> tuple[tuple[str, ...], Path | None, dict[str, str], list[dict]]:
    """Materialize diff attachment for decoupled advisors; hold required or skip optional on failure."""
    diff_att, diff_err = (
        write_working_tree_diff_attachment_detail(project_root, run_dir, write_set)
        if decoupled_roles else (None, None)
    )
    active: list[str] = []
    blocked_holds: dict[str, str] = {}
    warnings: list[dict] = []
    caller_set = set(caller_roles)
    for role in cand_roles:
        if role in decoupled_roles and diff_att is None:
            reason = diff_err or 'packaged_context_unsupported_object'
            if role in caller_set or require_advisory:
                active.append(role)
                blocked_holds[role] = reason
            else:
                warnings.append({'role': role, 'status': 'skipped', 'reason': reason})
            continue
        active.append(role)
    return tuple(active), diff_att, blocked_holds, warnings


def review_context_options(args):
    if getattr(args, "_review_delta", None):
        return {"review_delta": args._review_delta}
    return {"stage_review": True} if getattr(args, "_stage_review", False) else {}


def build_working_tree_packaged_context(
    project_root: Path | str,
    *,
    write_set: Sequence[str] | None,
    code_anchor: str | None = None,
    max_bytes: int = DEFAULT_PACKAGED_CONTEXT_MAX_BYTES,
    max_files: int = 20,
    stage_review: bool = False,
    review_delta: Mapping | None = None,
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
    compact_allowed = stage_review or bool(review_delta)
    if review_delta:
        if review_delta.get("target") != anchor_sha:
            return _packaged_fail("audit_code_anchor_mismatch")
        if set(review_delta.get("removed", ())) & set(anchor["write_set"]):
            return _packaged_fail("invalid_incremental_scope")
        norm_ws = list(review_delta["changed"])
        if not norm_ws or not set(norm_ws) <= set(anchor["write_set"]):
            return _packaged_fail("invalid_incremental_scope")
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
        if snapshot_bytes > max_bytes and not compact_allowed:
            return _packaged_fail('packaged_context_exceeds_byte_limit', overflow=True)
        present_texts[rel] = text
        blob_blocks.append(({
            'kind': 'working_tree_blob', 'path': rel, 'code_anchor': anchor_sha,
            'sha256': hashlib.sha256(raw).hexdigest(), 'bytes': len(raw),
        }, text))
    diff_bytes, diff_err = _collect_working_tree_diff(
        root, norm_ws, present_texts, max_bytes if compact_allowed else max_bytes - snapshot_bytes)
    if diff_bytes is None:
        return _packaged_fail(
            diff_err or 'packaged_context_unsupported_object',
            overflow=(diff_err == 'packaged_context_exceeds_byte_limit'),
            unsupported_object=(diff_err == 'packaged_context_unsupported_object'))
    return _review_blocks(anchor, norm_ws, diff_bytes, snapshot_bytes, blob_blocks,
                          deleted_paths, max_bytes, review_delta)


def _review_blocks(anchor, norm_ws, diff_bytes, snapshot_bytes, blob_blocks, deleted_paths,
                   max_bytes, review_delta):
    anchor_sha = anchor['code_anchor']
    diff_rec = {
        'kind': 'working_tree_diff',
        'path': f"working-tree-diff:{anchor['head_commit'][:12]}..{anchor_sha[:12]}",
        'code_anchor': anchor_sha, 'base_commit': anchor['head_commit'], 'write_set': list(norm_ws),
        'sha256': hashlib.sha256(diff_bytes).hexdigest(), 'bytes': len(diff_bytes),
    }
    coverage = 'write_set_scoped'
    manifest_bytes = 0
    if review_delta or snapshot_bytes + len(diff_bytes) > max_bytes:
        manifest = json.dumps(dict(files=anchor["files"], revision=review_delta), ensure_ascii=False,
                              sort_keys=True, separators=(",", ":"))
        raw = manifest.encode("utf8")
        if snapshot_bytes + len(diff_bytes) + len(raw) > max_bytes:
            if not diff_bytes or b"GIT binary patch" in diff_bytes or b"Binary files " in diff_bytes:
                return _packaged_fail("stage_diff_incomplete", overflow=True)
            blob_blocks = []
            snapshot_bytes = 0
        if snapshot_bytes + len(raw) + len(diff_bytes) > max_bytes:
            return _packaged_fail("packaged_context_exceeds_byte_limit", overflow=True)
        blob_blocks.append((dict(kind="review_manifest", path="review-manifest.json", code_anchor=anchor_sha,
                                 bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest()), manifest))
        manifest_bytes = len(raw)
        coverage = "incremental_files" if review_delta else "complete_diff_and_manifest"
    blocks = [(diff_rec, diff_bytes.decode('utf-8')), *blob_blocks]
    total_bytes = sum(len(text.encode("utf8")) for _, text in blocks)
    if total_bytes > max_bytes:
        return _packaged_fail("packaged_context_exceeds_byte_limit", overflow=True)
    return {
        'ok': True, 'overflow': False, 'unsupported_object': False, 'reason': None,
        'blocks': blocks, 'materials': [rec for rec, _ in blocks],
        'summary': {
            'mode': 'working_tree_packaged', 'code_anchor': anchor_sha,
            'base_commit': anchor['head_commit'],
            'working_tree_sha256': anchor['working_tree_sha256'],
            'file_count': anchor['file_count'], 'deleted_paths': deleted_paths,
            **({"removed_from_scope": review_delta.get("removed", [])} if review_delta else {}),
            'diff_bytes': len(diff_bytes), 'snapshot_bytes': snapshot_bytes,
            'manifest_bytes': manifest_bytes, 'total_bytes': total_bytes,
            'context_completeness': coverage,
        },
    }
