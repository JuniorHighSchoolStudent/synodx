"""Audit documentation links, headings, coverage, and code bindings."""

import hashlib
import json
import re
import xml.etree.ElementTree as ET
from collections.abc import Mapping, Sequence
from pathlib import Path
from urllib.parse import unquote

from .collaboration_doc_governance import DocGovernanceError, validate_roadmap_items

_FENCE_RE = re.compile(r'^\s{0,3}(```|~~~)')
_HEADING_RE = re.compile(r'^\s{0,3}#{1,6}\s+(.+?)\s*#*$')
_LINK_RE = re.compile(r'!?\[[^\]]*\]\(([^)]+)\)')
_SCHEME_RE = re.compile(r'^[a-zA-Z][a-zA-Z0-9+.-]*:')
_HREF_RE = re.compile(r'href="([^"]+)"')
_SRC_RE = re.compile(r'src="([^"]+)"')
_ROADMAP_COLUMNS = ('roadmap_item_id', 'work_ref', 'coverage', 'depends_on', 'requirement')
_EMPTY_DEPENDS = frozenset({'', '-', '—', 'none', 'None'})
_BINDING_TEXT_FIELDS = ('doc_slot', 'path', 'owner_role', 'doc_sha256', 'bound_code_digest')
_TEXT_DOC_SUFFIXES = frozenset({'.md', '.html', '.svg', '.json', '.yaml', '.yml', '.toml', '.txt'})


def slugify_gfm_heading(heading_text):
    raw = re.sub(r'`([^`]*)`', r'\1', heading_text).strip().lower()
    raw = re.sub(r'[^\w\u4e00-\u9fff\- ]+', '', raw, flags=re.UNICODE)
    return re.sub(r'\s+', '-', raw).strip('-')


def extract_markdown_headings(md_text):
    slugs, seen, in_fence = set(), {}, False
    for line in md_text.splitlines():
        if _FENCE_RE.match(line):
            in_fence = not in_fence
            continue
        match = None if in_fence else _HEADING_RE.match(line)
        if match is None:
            continue
        base = slugify_gfm_heading(match.group(1))
        count = seen.get(base, 0)
        seen[base] = count + 1
        slugs.add(base if count == 0 else f'{base}-{count}')
    return slugs


def _fence_opening(line):
    match = re.match(r'^ {0,3}(`{3,}|~{3,})(.*)$', line)
    if match is None:
        return None
    fence, info = match.group(1), match.group(2)
    if fence[0] == '`' and '`' in info:
        return None
    return fence


def _is_fence_closing(line, fence):
    char, minimum = re.escape(fence[0]), len(fence)
    return re.match(rf'^ {{0,3}}{char}{{{minimum},}}[ \t]*$', line) is not None


def _fence_filtered_lines(md_text):
    fence = None
    for line in md_text.splitlines():
        if fence is not None:
            if _is_fence_closing(line, fence):
                fence = None
            continue
        opened = _fence_opening(line)
        if opened is not None:
            fence = opened
            continue
        yield line


def _strip_fences(md_text):
    return '\n'.join(_fence_filtered_lines(md_text))


def _find_backtick_close(line, pos, run):
    length = len(line)
    while pos < length:
        if line[pos] != '`':
            pos += 1
            continue
        start = pos
        while pos < length and line[pos] == '`':
            pos += 1
        if pos - start == run:
            return start
    return None


def _strip_inline_code_line(line):
    out, index, length = [], 0, len(line)
    while index < length:
        if line[index] != '`':
            out.append(line[index])
            index += 1
            continue
        start = index
        while index < length and line[index] == '`':
            index += 1
        run = index - start
        close = _find_backtick_close(line, index, run)
        if close is None:
            out.append(line[start:index])
            continue
        end = close + run
        out.append(' ' * (end - start))
        index = end
    return ''.join(out)


def strip_markdown_code(md_text):
    return '\n'.join(_strip_inline_code_line(line) for line in _fence_filtered_lines(md_text))


def _clean_cell(value):
    return value.strip().strip('`').strip()


def _norm_header(value):
    return value.strip().strip('`').replace(' ', '')


def _split_row(line):
    text = line.strip()
    if text.startswith('|'):
        text = text[1:]
    if text.endswith('|'):
        text = text[:-1]
    return [cell.strip() for cell in text.split('|')]


def _parse_depends(cell):
    clean = _clean_cell(cell)
    if clean in _EMPTY_DEPENDS:
        return []
    return [dep.strip().strip('`') for dep in clean.split(',') if dep.strip().strip('`')]


def _table_blocks(md_text):
    blocks, current, in_fence = [], [], False
    for line in md_text.splitlines():
        if _FENCE_RE.match(line):
            in_fence = not in_fence
            current = []
            continue
        stripped = line.strip()
        if not in_fence and stripped.startswith('|') and '|' in stripped[1:]:
            current.append(line)
        elif current:
            blocks.append(current)
            current = []
    if current:
        blocks.append(current)
    return blocks


def _roadmap_rows(md_text):
    for block in _table_blocks(md_text):
        header = [_norm_header(cell) for cell in _split_row(block[0])]
        if not set(_ROADMAP_COLUMNS) <= set(header) or len(block) < 2:
            continue
        idx = {name: header.index(name) for name in _ROADMAP_COLUMNS}
        rows = []
        for line in block[2:]:
            cells = _split_row(line)
            if len(cells) <= max(idx.values()):
                continue
            rows.append({
                'roadmap_item_id': _clean_cell(cells[idx['roadmap_item_id']]),
                'work_ref': _clean_cell(cells[idx['work_ref']]),
                'coverage': _clean_cell(cells[idx['coverage']]),
                'depends_on': _parse_depends(cells[idx['depends_on']]),
                'requirement': cells[idx['requirement']].strip(),
            })
        return rows
    return None


def extract_roadmap_items_from_markdown(md_text):
    rows = _roadmap_rows(md_text)
    if rows is None:
        raise DocGovernanceError('missing_roadmap_slice_table')
    return validate_roadmap_items(rows)


def _resolve_roadmap_path(root, rel_path):
    if not isinstance(rel_path, str) or not rel_path.strip() or '\x00' in rel_path:
        raise DocGovernanceError('invalid_roadmap_path')
    norm = rel_path.replace('\\', '/')
    if norm.startswith('/') or re.match(r'^[A-Za-z]:', norm):
        raise DocGovernanceError('invalid_roadmap_path')
    candidate = Path(norm)
    if candidate.is_absolute() or '..' in candidate.parts:
        raise DocGovernanceError('invalid_roadmap_path')
    root_resolved = Path(root).resolve()
    target = Path(root) / norm
    try:
        target_resolved = target.resolve(strict=False)
    except (OSError, RuntimeError):
        raise DocGovernanceError('invalid_roadmap_path') from None
    if target_resolved == root_resolved or root_resolved not in target_resolved.parents:
        raise DocGovernanceError('invalid_roadmap_path')
    return target


def has_repository_roadmap_files(root, *, roadmap_rel_path='docs/roadmap.md',
                                 archive_rel_path='docs/roadmap-archive.md') -> bool:
    try:
        targets = [_resolve_roadmap_path(root, roadmap_rel_path),
                   _resolve_roadmap_path(root, archive_rel_path)]
    except DocGovernanceError:
        return True
    return any(path.exists() or path.is_symlink() for path in targets)


def _line_has_pipe(line):
    text = line.strip()
    index, length = 0, len(text)
    while index < length:
        char = text[index]
        if char == '`':
            end = index
            while end < length and text[end] == '`':
                end += 1
            run = end - index
            close = _find_backtick_close(text, end, run)
            index = close + run if close is not None else end
            continue
        if char == '\\':
            end = index
            while end < length and text[end] == '\\':
                end += 1
            run = end - index
            if end < length and text[end] in ('|', '`') and run % 2 == 1:
                index = end + 1
                continue
            index = end
            continue
        if char == '|':
            return True
        index += 1
    return False


def _split_table_cells(line):
    text = line.strip()
    cells, buf = [], []
    index = 1 if text.startswith('|') else 0
    length = len(text)
    while index < length:
        char = text[index]
        if char == '`':
            end = index
            while end < length and text[end] == '`':
                end += 1
            run = end - index
            close = _find_backtick_close(text, end, run)
            if close is None:
                buf.append(text[index:end])
                index = end
            else:
                buf.append(text[index:close + run])
                index = close + run
            continue
        if char == '\\':
            end = index
            while end < length and text[end] == '\\':
                end += 1
            run = end - index
            if end < length and text[end] in ('|', '`') and run % 2 == 1:
                buf.append(text[index:end + 1])
                index = end + 1
                continue
            buf.append(text[index:end])
            index = end
            continue
        if char == '|':
            if index == length - 1:
                cells.append(''.join(buf))
                buf = None
                break
            cells.append(''.join(buf))
            buf = []
            index += 1
            continue
        buf.append(char)
        index += 1
    if buf is not None:
        cells.append(''.join(buf))
    return [cell.strip() for cell in cells]


def _strict_table_blocks(md_text):
    blocks, current, fence = [], [], None
    for line in md_text.splitlines():
        if fence is not None:
            if _is_fence_closing(line, fence):
                fence = None
                if current:
                    blocks.append(current)
                    current = []
            continue
        opened = _fence_opening(line)
        if opened is not None:
            if current:
                blocks.append(current)
                current = []
            fence = opened
            continue
        if line.strip() and _line_has_pipe(line):
            current.append(line)
        elif current:
            blocks.append(current)
            current = []
    if current:
        blocks.append(current)
    tables = []
    for block in blocks:
        for index in range(len(block) - 1):
            header_cells = _split_table_cells(block[index])
            normalized = [_norm_header(cell) for cell in header_cells]
            if (
                len(normalized) != len(_ROADMAP_COLUMNS)
                or set(normalized) != set(_ROADMAP_COLUMNS)
            ):
                continue
            separator_cells = _split_table_cells(block[index + 1])
            separator_ok = (
                len(separator_cells) == len(header_cells)
                and all(re.fullmatch(r':?-{3,}:?', cell.strip())
                        for cell in separator_cells)
            )
            if separator_ok:
                tables.append(block[index:])
                break
    return tables


def _parse_repository_roadmap_rows(md_text):
    for block in _strict_table_blocks(md_text):
        header_cells = _split_table_cells(block[0])
        normalized = [_norm_header(cell) for cell in header_cells]
        column_index = {name: normalized.index(name) for name in _ROADMAP_COLUMNS}
        rows = []
        for line in block[2:]:
            cells = _split_table_cells(line)
            if len(cells) != len(header_cells):
                raise DocGovernanceError('malformed_roadmap_row')
            rows.append({
                'roadmap_item_id': _clean_cell(cells[column_index['roadmap_item_id']]),
                'work_ref': _clean_cell(cells[column_index['work_ref']]),
                'coverage': _clean_cell(cells[column_index['coverage']]),
                'depends_on': _parse_depends(cells[column_index['depends_on']]),
                'requirement': cells[column_index['requirement']].strip(),
            })
        return rows
    return None


def _read_roadmap_table(path, missing_code):
    try:
        text = path.read_text(encoding='utf-8-sig', errors='strict')
    except UnicodeDecodeError:
        raise DocGovernanceError('invalid_roadmap_encoding') from None
    rows = _parse_repository_roadmap_rows(text)
    if not rows:
        raise DocGovernanceError(missing_code)
    return rows


def audit_repository_roadmap_items(root, *, roadmap_rel_path='docs/roadmap.md',
                                   archive_rel_path='docs/roadmap-archive.md') -> dict:
    active_path = _resolve_roadmap_path(root, roadmap_rel_path)
    archive_path = _resolve_roadmap_path(root, archive_rel_path)
    if not active_path.is_file():
        raise DocGovernanceError('missing_roadmap_slice_table')
    active_rows = _read_roadmap_table(active_path, 'missing_roadmap_slice_table')
    if archive_path.exists() or archive_path.is_symlink():
        if not archive_path.is_file():
            raise DocGovernanceError('missing_roadmap_archive_table')
        archived_rows = _read_roadmap_table(archive_path, 'missing_roadmap_archive_table')
    else:
        archived_rows = []
    combined = archived_rows + active_rows
    ids = [row['roadmap_item_id'] for row in combined]
    works = [row['work_ref'] for row in combined]
    if len(set(ids)) != len(ids) or len(set(works)) != len(works):
        raise DocGovernanceError('roadmap_identity_conflict')
    active_ids = {row['roadmap_item_id'] for row in active_rows}
    archive_ids = {row['roadmap_item_id'] for row in archived_rows}
    active_only = active_ids - archive_ids
    if any(dep in active_only for row in archived_rows for dep in row['depends_on']):
        raise DocGovernanceError('archived_item_depends_on_active')
    validated = validate_roadmap_items(combined)
    return {'items': validated, 'active_count': len(active_rows),
            'archived_count': len(archived_rows)}


def load_repository_roadmap_items(root, *, roadmap_rel_path='docs/roadmap.md',
                                  archive_rel_path='docs/roadmap-archive.md') -> list[dict]:
    return audit_repository_roadmap_items(
        root, roadmap_rel_path=roadmap_rel_path, archive_rel_path=archive_rel_path)['items']


def compute_code_binding_digest(root, bound_code_paths):
    valid = (isinstance(bound_code_paths, Sequence) and not isinstance(bound_code_paths, (str, bytes))
             and bool(bound_code_paths))
    if not valid or any(not isinstance(rel, str) or not rel.strip() for rel in bound_code_paths):
        raise DocGovernanceError('invalid_bound_code_paths')
    root = Path(root)
    entries = []
    for rel in sorted(set(bound_code_paths)):
        path = Path(rel)
        if path.is_absolute() or '..' in path.parts or not (root / rel).is_file():
            raise DocGovernanceError('missing_bound_code_path', str(rel))
        entries.append([rel, hashlib.sha256((root / rel).read_bytes()).hexdigest()])
    encoded = json.dumps(entries, separators=(',', ':')).encode('utf-8')
    return hashlib.sha256(encoded).hexdigest()


def _iter_files(root, suffix):
    for path in sorted(root.rglob(f'*{suffix}')):
        if not path.is_file():
            continue
        parts = path.relative_to(root).parts
        if any(part.startswith('.') or part in ('node_modules', '__pycache__') for part in parts):
            continue
        yield path


def _anchor_ok(target, frag, cache):
    key, needle = target.resolve(), frag.lower()
    if target.suffix == '.md' and target.is_file():
        if key not in cache:
            cache[key] = extract_markdown_headings(target.read_text(encoding='utf-8', errors='replace'))
        return needle in cache[key]
    if target.suffix == '.html' and target.is_file():
        lowered = target.read_text(encoding='utf-8', errors='replace').lower()
        return f'id="{needle}"' in lowered or f"id='{needle}'" in lowered
    return False


def _is_confined_path(root: Path, candidate: Path) -> bool:
    return candidate == root or root in candidate.parents


def _has_symlink_component(root: Path, path: Path) -> bool:
    try:
        relative = Path(path).relative_to(root)
    except (ValueError, OSError):
        return True
    current = Path(root)
    checks = [current]
    for part in relative.parts:
        current = current / part
        checks.append(current)
    try:
        for item in checks:
            if item.is_symlink():
                return True
    except OSError:
        return True
    return False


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
