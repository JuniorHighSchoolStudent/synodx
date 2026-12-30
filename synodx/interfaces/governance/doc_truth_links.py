"""Extracted submodule ``doc_truth_links`` from ``doc_truth_auditor.py``."""

import hashlib
import json
import re
from collections.abc import Sequence
from pathlib import Path
from synodx.interfaces.governance.collaboration_doc_governance import (
    DocGovernanceError,
    validate_roadmap_items,
)

from synodx.interfaces.governance.doc_truth_bindings import (
    _ROADMAP_COLUMNS,
    _clean_cell,
    _fence_opening,
    _find_backtick_close,
    _is_fence_closing,
    _line_has_pipe,
    _norm_header,
    _parse_depends,
    _resolve_roadmap_path,
    extract_markdown_headings,
)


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
        data = (root / rel).read_bytes()
        if b'\x00' not in data:
            data = data.replace(b'\r\n', b'\n')
        entries.append([rel, hashlib.sha256(data).hexdigest()])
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
