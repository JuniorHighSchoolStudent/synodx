"""Audit documentation links, headings, coverage, and code bindings."""

import hashlib
import json
import re
import xml.etree.ElementTree as ET
from collections.abc import Mapping, Sequence
from pathlib import Path
from urllib.parse import unquote
from synodx.interfaces.governance.collaboration_doc_governance import DocGovernanceError

from synodx.interfaces.governance.doc_truth_bindings import (
    _BINDING_TEXT_FIELDS,
    _HREF_RE,
    _LINK_RE,
    _SCHEME_RE,
    _SRC_RE,
    _TEXT_DOC_SUFFIXES,
    extract_markdown_headings,
    slugify_gfm_heading,
    strip_markdown_code,
    extract_roadmap_items_from_markdown,
    has_repository_roadmap_files,
)
from synodx.interfaces.governance.doc_truth_links import (
    _anchor_ok,
    _has_symlink_component,
    _is_confined_path,
    _iter_files,
    compute_code_binding_digest,
    audit_repository_roadmap_items,
    load_repository_roadmap_items,
)

from synodx.interfaces.governance import (
    doc_truth_bindings as _doc_truth_bindings,
    doc_truth_links as _doc_truth_links,
)
from synodx.runtime.facade_bridge import install_facade_bridge


def _prompt_bytes_match_receipt(md_path: Path, prompt: Mapping) -> bool:
    sha = prompt.get('sha256')
    if not (isinstance(sha, str) and len(sha) == 64
            and all(c in '0123456789abcdef' for c in sha)):
        return False
    if 'bytes' in prompt and type(prompt['bytes']) is not int:
        return False
    try:
        raw = md_path.read_bytes()
    except OSError:
        return False
    lf = raw.replace(b'\r\n', b'\n')
    crlf = lf.replace(b'\n', b'\r\n')
    candidates = []
    for item in (raw, lf, crlf):
        if item not in candidates:
            candidates.append(item)
    for item in candidates:
        if hashlib.sha256(item).hexdigest() != sha:
            continue
        if 'bytes' not in prompt or len(item) == prompt['bytes']:
            return True
    return False


def _is_receipt_locked_evidence_prompt(root: Path, md_path: Path) -> bool:
    try:
        parts = md_path.relative_to(root).parts
    except ValueError:
        return False
    if (len(parts) != 5 or parts[0] != 'coordination' or parts[1] != 'requests'
            or parts[3] != 'evidence' or not parts[4].endswith('-task.md')):
        return False
    stem = parts[4][:-len('-task.md')]
    if not stem:
        return False
    if _has_symlink_component(root, md_path):
        return False
    receipt_path = md_path.with_name(f'{stem}-dispatch.json')
    if not receipt_path.exists() or not receipt_path.is_file():
        return False
    if _has_symlink_component(root, receipt_path):
        return False
    try:
        data = json.loads(receipt_path.read_text(encoding='utf-8-sig'))
    except (OSError, ValueError, UnicodeDecodeError):
        return False
    if not isinstance(data, dict) or data.get('schema') != 'dispatch-receipt/1':
        return False
    prompt = data.get('prompt')
    if not isinstance(prompt, dict):
        return False
    task_file = prompt.get('task_file')
    if not isinstance(task_file, str) or not task_file:
        return False
    normalized = task_file.replace('\\', '/')
    if normalized != '/'.join(parts):
        return False
    try:
        return _prompt_bytes_match_receipt(md_path, prompt)
    except (OSError, ValueError, UnicodeDecodeError):
        return False


def _md_refs(md_path, text, cache, allow_abs_worktree_links=False,
             fallback_base_dir=None, repo_root=None):
    links = anchors = 0
    failures = []
    for match in _LINK_RE.finditer(strip_markdown_code(text)):
        raw = match.group(1).strip()
        if _SCHEME_RE.match(raw):
            continue
        path_part, _, frag = raw.strip('<>').partition('#')
        path_part, frag = unquote(path_part), unquote(frag)
        if allow_abs_worktree_links and (path_part.startswith('/')
                                         or re.match(r'^[a-zA-Z]:[\\/]', path_part)):
            continue
        links += 1
        target = md_path if not path_part else (md_path.parent / path_part).resolve(strict=False)
        if not target.exists():
            alt = None
            if path_part and fallback_base_dir is not None and repo_root is not None:
                candidate = (fallback_base_dir / path_part).resolve(strict=False)
                if _is_confined_path(repo_root, candidate) and candidate.exists():
                    alt = candidate
            if alt is None:
                failures.append(f'missing_link_target:{md_path.name}->{raw}')
                continue
            target = alt
        if frag:
            anchors += 1
            if not _anchor_ok(target, frag, cache):
                failures.append(f'missing_link_anchor:{md_path.name}->{raw}')
    return links, anchors, failures


def _html_refs(html_path, text, cache):
    checked = anchors = 0
    failures = []
    for regex in (_HREF_RE, _SRC_RE):
        for match in regex.finditer(text):
            ref = match.group(1).strip()
            if _SCHEME_RE.match(ref) or ref.startswith('//'):
                continue
            checked += 1
            path_part, _, frag = ref.partition('#')
            path_part, frag = unquote(path_part), unquote(frag)
            if not path_part:
                if frag:
                    anchors += 1
                    lowered = text.lower()
                    if f'id="{frag.lower()}"' not in lowered and f"id='{frag.lower()}'" not in lowered:
                        failures.append(f'missing_html_id:{html_path.name}->{ref}')
                continue
            target = (html_path.parent / path_part).resolve(strict=False)
            if not target.exists():
                failures.append(f'missing_html_target:{html_path.name}->{ref}')
                continue
            if frag:
                anchors += 1
                if not _anchor_ok(target, frag, cache):
                    failures.append(f'missing_html_anchor:{html_path.name}->{ref}')
    return checked, anchors, failures


def _design_ref_failures(root, ref, cache):
    path_part, _, frag = str(ref).strip().partition('#')
    path_part, frag = unquote(path_part), unquote(frag)
    target = (root / path_part).resolve(strict=False)
    if not target.is_file():
        return [f'missing_design_ref:{ref}']
    if frag and not _anchor_ok(target, frag, cache):
        return [f'missing_design_ref_anchor:{ref}']
    return []


def _is_frozen_audit_receipt(root, path):
    try:
        parts = path.relative_to(root).parts
    except ValueError:
        return False
    if len(parts) != 4 or parts[0] != 'coordination' or parts[1] != 'requests':
        return False
    name = parts[3]
    return name.startswith('audit-') and name.endswith('.md')


def audit_links_anchors_and_assets(root, *, design_refs=()):
    root = Path(root).resolve()
    cache, failures = {}, []
    md_cnt = anc_cnt = html_cnt = svg_cnt = 0
    for md_path in _iter_files(root, '.md'):
        allow_abs = _is_frozen_audit_receipt(root, md_path)
        fallback_base = (md_path.parent.parent
                         if _is_receipt_locked_evidence_prompt(root, md_path) else None)
        text = md_path.read_text(encoding='utf-8', errors='replace')
        checked, anchors, bad = _md_refs(
            md_path, text, cache, allow_abs_worktree_links=allow_abs,
            fallback_base_dir=fallback_base, repo_root=root)
        md_cnt, anc_cnt, failures = md_cnt + checked, anc_cnt + anchors, failures + bad
    for html_path in _iter_files(root, '.html'):
        checked, anchors, bad = _html_refs(html_path, html_path.read_text(encoding='utf-8', errors='replace'), cache)
        html_cnt, anc_cnt, failures = html_cnt + checked, anc_cnt + anchors, failures + bad
    for svg_path in _iter_files(root, '.svg'):
        svg_cnt += 1
        try:
            ET.parse(svg_path)
        except ET.ParseError as exc:
            failures.append(f'invalid_svg:{svg_path.name}:{exc}')
    for ref in design_refs:
        failures.extend(_design_ref_failures(root, ref, cache))
    return {'ok': not failures, 'markdown_links_checked': md_cnt, 'anchors_checked': anc_cnt,
            'html_refs_checked': html_cnt, 'svgs_parsed': svg_cnt,
            'design_refs_checked': len(design_refs), 'failures': failures}


def audit_cli_doc_coverage(root, cli_subcommands, *, doc_rel_path='README.md'):
    doc_path = Path(root) / doc_rel_path
    if not doc_path.is_file():
        raise DocGovernanceError('missing_navigation_doc', doc_rel_path)
    text = doc_path.read_text(encoding='utf-8', errors='replace')
    documented, undocumented = [], []
    for cmd in cli_subcommands:
        if f'`{cmd}`' in text or f'synodx {cmd}' in text:
            documented.append(cmd)
        else:
            undocumented.append(cmd)
    return {'ok': not undocumented, 'documented': documented, 'undocumented': undocumented}


def _validate_binding(doc):
    if not isinstance(doc, Mapping):
        raise DocGovernanceError('invalid_bindings_manifest')
    if any(not isinstance(doc.get(key), str) or not doc[key].strip() for key in _BINDING_TEXT_FIELDS):
        raise DocGovernanceError('invalid_bindings_manifest')
    for key in ('required_headings', 'bound_code_paths'):
        value = doc.get(key)
        if not isinstance(value, Sequence) or isinstance(value, (str, bytes)) or any(
                not isinstance(item, str) for item in value):
            raise DocGovernanceError('invalid_bindings_manifest')
    return doc


def _doc_sha256_matches(doc_path, data, expected_sha):
    if hashlib.sha256(data).hexdigest() == expected_sha:
        return True
    if doc_path.suffix.lower() in _TEXT_DOC_SUFFIXES:
        lf_data = data.replace(b'\r\n', b'\n')
        crlf_data = lf_data.replace(b'\n', b'\r\n')
        if hashlib.sha256(lf_data).hexdigest() == expected_sha:
            return True
        if hashlib.sha256(crlf_data).hexdigest() == expected_sha:
            return True
    return False


def _binding_violations(root, doc):
    slot = doc['doc_slot']
    doc_path = root / doc['path']
    if not doc_path.is_file():
        return [{'doc_slot': slot, 'code': 'missing_governed_doc'}]
    violations = []
    data = doc_path.read_bytes()
    if not _doc_sha256_matches(doc_path, data, doc['doc_sha256']):
        violations.append({'doc_slot': slot, 'code': 'doc_sha_drift'})
    if doc_path.suffix == '.md':
        slugs = extract_markdown_headings(data.decode('utf-8', 'replace'))
        if any(slugify_gfm_heading(heading) not in slugs for heading in doc['required_headings']):
            violations.append({'doc_slot': slot, 'code': 'missing_required_heading'})
    try:
        digest = compute_code_binding_digest(root, doc['bound_code_paths'])
    except DocGovernanceError:
        digest = None
    if digest != doc['bound_code_digest']:
        violations.append({'doc_slot': slot, 'code': 'stale_doc_for_code_change'})
    return violations


def audit_code_doc_bindings(root, bindings_manifest):
    if not isinstance(bindings_manifest, Mapping):
        raise DocGovernanceError('invalid_bindings_manifest')
    if bindings_manifest.get('schema') != 'governed-doc-code-bindings/1':
        raise DocGovernanceError('invalid_bindings_manifest')
    docs = bindings_manifest.get('documents')
    if not isinstance(docs, Sequence) or isinstance(docs, (str, bytes)) or not docs:
        raise DocGovernanceError('invalid_bindings_manifest')
    root = Path(root)
    violations = []
    for raw in docs:
        violations.extend(_binding_violations(root, _validate_binding(raw)))
    return {'aligned': not violations, 'checked_documents': len(docs), 'violations': violations}


install_facade_bridge(__name__, (_doc_truth_bindings, _doc_truth_links))
