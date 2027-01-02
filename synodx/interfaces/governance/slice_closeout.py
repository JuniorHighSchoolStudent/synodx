"""Atomic slice closeout and doc-code-bindings refresh (Layer 6 governance)."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tempfile
from collections.abc import Mapping
from pathlib import Path

from synodx.interfaces.governance.collaboration_doc_governance import DocGovernanceError
from synodx.interfaces.governance.doc_hygiene_auditor import (
    discover_default_doc_governance_policy_path,
)
from synodx.interfaces.governance.doc_truth_auditor import (
    audit_repository_roadmap_items,
    compute_code_binding_digest,
    extract_markdown_headings,
    slugify_gfm_heading,
)
from synodx.interfaces.governance.post_merge_projection_hook import sync_live_status_projection
from synodx.runtime import paths
from synodx.storage.ledgers.store_handshake_events import publish_handshake_event_best_effort
from synodx.telemetry.gc.worktree_reclaim import post_closeout_runtime_cleanup

BINDINGS_REFRESH_SCHEMA = 'doc-code-bindings-refresh/1'
SLICE_CLOSEOUT_SCHEMA = 'slice-closeout-receipt/1'
_ALLOWED_CHANGELOG_SECTIONS = frozenset({
    'Added', 'Changed', 'Deprecated', 'Removed', 'Fixed', 'Security',
})
_UNRELEASED_RE = re.compile(r'^##\s+\[Unreleased\]\s*$')
_H2_RE = re.compile(r'^##\s+')
_H3_RE = re.compile(r'^###\s+(.+?)\s*$')


def _confined_path(root: Path, rel_or_path: str | Path, error_code: str) -> Path:
    root_resolved = Path(root).resolve()
    raw = Path(rel_or_path)
    candidate = raw if raw.is_absolute() else root_resolved / raw
    try:
        resolved = candidate.resolve(strict=False)
    except (OSError, ValueError):
        raise DocGovernanceError(error_code) from None
    if resolved == root_resolved or root_resolved not in resolved.parents:
        raise DocGovernanceError(error_code)
    paths.reject_reparse_chain(candidate)
    return candidate


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    from synodx.runtime.io_primitives import atomic_write_bytes
    target = Path(path).absolute()
    paths.reject_reparse_chain(target)
    atomic_write_bytes(target, data, prefix=target.name + '.')


def _discover_bindings_path(root: Path, bindings_path: Path | None) -> Path:
    if bindings_path is not None:
        return _confined_path(root, bindings_path, 'invalid_bindings_path')
    policy_path = discover_default_doc_governance_policy_path(root)
    if policy_path is not None:
        try:
            policy = json.loads(policy_path.read_text(encoding='utf-8-sig'))
        except (OSError, ValueError):
            policy = {}
        rel = policy.get('bindings_path') if isinstance(policy, Mapping) else None
        if isinstance(rel, str) and rel.strip():
            return _confined_path(root, rel.strip(), 'invalid_bindings_path')
    for rel in ('.synodx/doc-code-bindings.json', 'coordination/doc-code-bindings.json'):
        candidate = root / rel
        if candidate.is_file():
            return _confined_path(root, rel, 'invalid_bindings_path')
    raise DocGovernanceError('missing_bindings_manifest')


def _lf_sha256(path: Path) -> str:
    raw = path.read_bytes().replace(b'\r\n', b'\n')
    return hashlib.sha256(raw).hexdigest()


def _refresh_slot(root: Path, doc: Mapping) -> tuple[dict, bool]:
    if not isinstance(doc, Mapping) or not isinstance(doc.get('path'), str):
        raise DocGovernanceError('invalid_bindings_manifest')
    slot = str(doc.get('doc_slot') or '').strip()
    if not slot:
        raise DocGovernanceError('invalid_bindings_manifest')
    doc_path = _confined_path(root, doc['path'], 'invalid_bindings_manifest')
    if not doc_path.is_file():
        raise DocGovernanceError('missing_governed_doc', doc['path'])
    if doc_path.suffix == '.md':
        text = doc_path.read_text(encoding='utf-8', errors='strict')
        slugs = extract_markdown_headings(text)
        required = doc.get('required_headings') or ()
        missing = [h for h in required if slugify_gfm_heading(h) not in slugs]
        if missing:
            raise DocGovernanceError('missing_required_heading', f'{slot}:{missing[0]}')
    new_doc_sha = _lf_sha256(doc_path)
    new_code_digest = compute_code_binding_digest(root, doc.get('bound_code_paths'))
    updated = dict(doc)
    changed = (updated.get('doc_sha256') != new_doc_sha
               or updated.get('bound_code_digest') != new_code_digest)
    updated['doc_sha256'] = new_doc_sha
    updated['bound_code_digest'] = new_code_digest
    return updated, changed


def refresh_doc_code_bindings(root: Path, *, bindings_path: Path | None = None, dry_run: bool = False) -> dict:
    """Recompute normalized LF doc_sha256 and bound_code_digest for all slots."""
    root = Path(root).resolve()
    target = _discover_bindings_path(root, bindings_path)
    if not target.is_file():
        raise DocGovernanceError('missing_bindings_manifest')
    try:
        manifest = json.loads(target.read_text(encoding='utf-8-sig'))
    except (OSError, ValueError):
        raise DocGovernanceError('invalid_bindings_manifest') from None
    if (not isinstance(manifest, dict)
            or manifest.get('schema') != 'governed-doc-code-bindings/1'
            or not isinstance(manifest.get('documents'), list)
            or not manifest['documents']):
        raise DocGovernanceError('invalid_bindings_manifest')
    updated_docs, updated_slots, unchanged_slots = [], [], []
    for raw_doc in manifest['documents']:
        refreshed, slot_changed = _refresh_slot(root, raw_doc)
        updated_docs.append(refreshed)
        (updated_slots if slot_changed else unchanged_slots).append(refreshed['doc_slot'])
    changed = bool(updated_slots)
    if changed and not dry_run:
        next_manifest = dict(manifest)
        next_manifest['documents'] = updated_docs
        encoded = (json.dumps(next_manifest, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
        _atomic_write_bytes(target, encoded)
    return {'schema': BINDINGS_REFRESH_SCHEMA, 'status': 'ok', 'dry_run': bool(dry_run),
            'bindings_path': target.relative_to(root).as_posix(), 'changed': changed,
            'updated_slots': updated_slots, 'unchanged_slots': unchanged_slots, 'total_slots': len(updated_docs)}


def _normalize_bullet(text: str, error_code: str) -> str:
    if not isinstance(text, str) or not text.strip() or '\n' in text or '\r' in text:
        raise DocGovernanceError(error_code)
    clean = text.strip()
    return clean if clean.startswith('- ') else f'- {clean}'


def _insert_changelog_bullet(text: str, section: str, bullet: str) -> tuple[str, bool]:
    lines = text.splitlines()
    if any(line.strip() == bullet.strip() for line in lines):
        return text, False
    unreleased_idx = next(
        (idx for idx, line in enumerate(lines) if _UNRELEASED_RE.match(line)), None)
    if unreleased_idx is None:
        raise DocGovernanceError('changelog_missing_unreleased')
    end_idx = next(
        (idx for idx in range(unreleased_idx + 1, len(lines)) if _H2_RE.match(lines[idx])),
        len(lines))
    sec_idx = None
    for idx in range(unreleased_idx + 1, end_idx):
        match = _H3_RE.match(lines[idx])
        if match and match.group(1).strip() == section:
            sec_idx = idx
            break
    if sec_idx is not None:
        insert_at = sec_idx + 1
        while insert_at < end_idx and lines[insert_at].strip() == '':
            insert_at += 1
        lines.insert(insert_at, bullet)
    else:
        block = ['', f'### {section}', '', bullet]
        insert_at = end_idx
        while insert_at > unreleased_idx + 1 and lines[insert_at - 1].strip() == '':
            insert_at -= 1
        lines[insert_at:insert_at] = block
    return '\n'.join(lines) + '\n', True


def update_changelog_unreleased(
    root: Path,
    *,
    entry: str,
    section: str = 'Changed',
    changelog_path: str | Path = 'CHANGELOG.md',
    dry_run: bool = False,
) -> dict:
    """Idempotently record a Keep-a-Changelog bullet under ``## [Unreleased]``."""
    if section not in _ALLOWED_CHANGELOG_SECTIONS:
        raise DocGovernanceError('invalid_changelog_section', section)
    bullet = _normalize_bullet(entry, 'invalid_changelog_entry')
    root = Path(root).resolve()
    target = _confined_path(root, changelog_path, 'invalid_changelog_path')
    if not target.is_file():
        raise DocGovernanceError('missing_changelog')
    raw = target.read_text(encoding='utf-8-sig')
    updated, changed = _insert_changelog_bullet(raw, section, bullet)
    if changed and not dry_run:
        _atomic_write_bytes(target, updated.encode('utf-8'))
    return {
        'path': target.relative_to(root).as_posix(),
        'section': section,
        'entry': bullet,
        'changed': changed,
        'dry_run': bool(dry_run),
    }


def _insert_roadmap_note(text: str, bullet: str) -> tuple[str, bool]:
    lines = text.splitlines()
    sub_bullet = f'  {bullet}'
    if any(line.strip() == bullet.strip() for line in lines):
        return text, False
    anchor = next(
        (idx for idx, line in enumerate(lines) if '**近期主线交付**' in line), None)
    if anchor is not None:
        insert_at = anchor + 1
        while insert_at < len(lines) and lines[insert_at].startswith('  - '):
            insert_at += 1
        lines.insert(insert_at, sub_bullet)
        return '\n'.join(lines) + '\n', True
    section = next(
        (idx for idx, line in enumerate(lines) if line.strip() == '## 当前交付'), None)
    if section is None:
        raise DocGovernanceError('roadmap_missing_delivery_section')
    insert_at = section + 1
    while insert_at < len(lines) and lines[insert_at].strip() == '':
        insert_at += 1
    lines.insert(insert_at, bullet)
    return '\n'.join(lines) + '\n', True


def update_roadmap_recent_delivery(
    root: Path,
    *,
    note: str,
    roadmap_path: str | Path = 'docs/roadmap.md',
    dry_run: bool = False,
) -> dict:
    """Idempotently record a delivery summary in ``docs/roadmap.md`` and validate DAG."""
    bullet = _normalize_bullet(note, 'invalid_roadmap_note')
    root = Path(root).resolve()
    target = _confined_path(root, roadmap_path, 'invalid_roadmap_path')
    if not target.is_file():
        raise DocGovernanceError('missing_roadmap')
    original = target.read_bytes()
    updated, changed = _insert_roadmap_note(original.decode('utf-8-sig'), bullet)
    if changed and not dry_run:
        _atomic_write_bytes(target, updated.encode('utf-8'))
        try:
            audit_repository_roadmap_items(root)
        except Exception:
            _atomic_write_bytes(target, original)
            raise
    return {
        'path': target.relative_to(root).as_posix(),
        'note': bullet,
        'changed': changed,
        'dry_run': bool(dry_run),
    }


def _snapshot_files(root: Path, candidates: tuple[Path, ...]) -> dict[Path, bytes]:
    backups: dict[Path, bytes] = {}
    for item in candidates:
        if item.is_file():
            backups[item] = item.read_bytes()
    return backups


def _restore_files(backups: Mapping[Path, bytes]) -> None:
    for path, raw in backups.items():
        try:
            _atomic_write_bytes(path, raw)
        except OSError:
            pass


def _commit_and_optional_push(root: Path, message: str, *, push: bool, remote: str, dry_run: bool) -> dict:
    clean_msg = message.strip() if isinstance(message, str) else ''
    if not clean_msg:
        raise DocGovernanceError('invalid_commit_message')
    clean_remote = remote.strip() if isinstance(remote, str) and remote.strip() else 'origin'
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    br = subprocess.run(['git', '-C', str(root), 'symbolic-ref', '--short', '-q', 'HEAD'],
                        capture_output=True, text=True, env=env, check=False)
    branch = br.stdout.strip()
    if br.returncode != 0 or not branch:
        raise DocGovernanceError('closeout_detached_head')
    if dry_run:
        return {'committed': False, 'dry_run': True, 'branch': branch, 'pushed': False, 'remote': clean_remote}
    chk = subprocess.run(['git', '-C', str(root), 'diff', '--check'], capture_output=True, text=True, env=env, check=False)
    if chk.returncode != 0:
        raise DocGovernanceError('closeout_whitespace_check_failed', chk.stdout.strip() or chk.stderr.strip())
    subprocess.run(['git', '-C', str(root), 'add', '-A'], check=True, capture_output=True, env=env)
    st = subprocess.run(['git', '-C', str(root), 'status', '--porcelain'], capture_output=True, text=True, env=env, check=True)
    committed = False
    if st.stdout.strip():
        cm = subprocess.run(['git', '-C', str(root), 'commit', '--no-verify', '-m', clean_msg],
                            capture_output=True, text=True, env=env, check=False)
        if cm.returncode != 0:
            raise DocGovernanceError('closeout_git_commit_failed', cm.stderr.strip() or cm.stdout.strip())
        committed = True
    head = subprocess.check_output(['git', '-C', str(root), 'rev-parse', 'HEAD'], text=True, env=env).strip()
    if push:
        ps = subprocess.run(['git', '-C', str(root), 'push', '--no-verify', clean_remote, branch],
                            capture_output=True, text=True, env=env, check=False)
        if ps.returncode != 0:
            raise DocGovernanceError('closeout_git_push_failed', ps.stderr.strip() or ps.stdout.strip())
    return {'committed': committed, 'branch': branch, 'commit_sha': head, 'pushed': bool(push), 'remote': clean_remote if push else None}


def run_slice_closeout(
    root: Path,
    *,
    slice_id: str | None = None,
    changelog_entry: str | None = None,
    changelog_section: str = 'Changed',
    roadmap_note: str | None = None,
    refresh_bindings: bool = True,
    sync_projection: bool = True,
    run_audit: bool = True,
    commit_message: str | None = None,
    push: bool = False,
    push_remote: str = 'origin',
    bindings_path: Path | None = None,
    dry_run: bool = False,
) -> dict:
    """Atomic slice closeout: changelog + roadmap + bindings + projection + audit."""
    root = Path(root).resolve()
    targets: list[Path] = []
    if changelog_entry is not None:
        targets.append(_confined_path(root, 'CHANGELOG.md', 'invalid_changelog_path'))
    if roadmap_note is not None:
        targets.append(_confined_path(root, 'docs/roadmap.md', 'invalid_roadmap_path'))
    if refresh_bindings:
        targets.append(_discover_bindings_path(root, bindings_path))
    backups = {} if dry_run else _snapshot_files(root, tuple(targets))
    result = {
        'schema': SLICE_CLOSEOUT_SCHEMA, 'status': 'ok', 'dry_run': bool(dry_run),
        'slice_id': slice_id, 'changelog': None, 'roadmap': None,
        'bindings': None, 'projection': None, 'audit': None,
    }
    try:
        if changelog_entry is not None:
            result['changelog'] = update_changelog_unreleased(
                root, entry=changelog_entry, section=changelog_section, dry_run=dry_run)
        if roadmap_note is not None:
            result['roadmap'] = update_roadmap_recent_delivery(
                root, note=roadmap_note, dry_run=dry_run)
        if refresh_bindings:
            result['bindings'] = refresh_doc_code_bindings(
                root, bindings_path=bindings_path, dry_run=dry_run)
        if sync_projection and not dry_run:
            synced = sync_live_status_projection(root)
            proj = synced['projection']
            result['projection'] = {
                'status': synced['status'],
                'projection_json_path': synced['projection_json_path'],
                'projection_md_path': synced['projection_md_path'],
                'git_head': (proj.get('git') or {}).get('head'),
                'projection_digest': proj.get('projection_digest'),
            }
        elif sync_projection and dry_run:
            result['projection'] = {'status': 'dry_run_skipped'}
        if run_audit or commit_message is not None or push:
            from synodx.interfaces.governance.verification import run_repository_doc_audit
            audit = run_repository_doc_audit(root, bindings_path=bindings_path)
            result['audit'] = {
                'aligned': bool(audit.get('aligned')),
                'architecture_aligned': bool((audit.get('architecture') or {}).get('aligned')),
                'bindings_aligned': bool((audit.get('code_doc_bindings') or {}).get('aligned')),
                'hygiene_ok': bool((audit.get('doc_hygiene') or {}).get('ok')),
                'links_ok': bool((audit.get('links_and_assets') or audit.get('links') or {}).get('ok')),
            }
            if (commit_message is not None or push) and not result['audit']['aligned']:
                raise DocGovernanceError('closeout_audit_not_aligned')
        if commit_message is not None or push:
            if commit_message is None:
                raise DocGovernanceError('push_requires_commit_message')
            result['git'] = _commit_and_optional_push(
                root, commit_message, push=push, remote=push_remote, dry_run=dry_run)
            if sync_projection and not dry_run and result['git'].get('committed'):
                sync_live_status_projection(root)
    except Exception:
        if not dry_run:
            _restore_files(backups)
        raise
    git_res = result.get('git') if isinstance(result.get('git'), Mapping) else {}
    if not dry_run and git_res.get('committed'):
        publish_handshake_event_best_effort(
            root, event_type='slice_closeout_committed', project_id=root.name,
            state='committed', commit_sha=git_res.get('commit_sha'),
        )
        result['cleanup'] = post_closeout_runtime_cleanup(root, task_id=slice_id)
    return result
