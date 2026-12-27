"""Extracted submodule ``doc_truth_bindings`` from ``doc_truth_auditor.py``."""

import re
from pathlib import Path
from synodx.interfaces.governance.collaboration_doc_governance import (
    DocGovernanceError,
    validate_roadmap_items,
)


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
