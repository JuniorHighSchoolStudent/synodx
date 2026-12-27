"""Extracted submodule ``dispatch_prompt_helpers`` from ``dispatch_prompt.py``."""

import codecs
import hashlib
import subprocess
from collections.abc import Sequence
from pathlib import Path


_MATERIAL_HEADER = '===== FILE {path} (sha256 {digest}) ====='


_READ_ERROR = 'inline_file_unreadable'


_EMPTY_TREE_SHA = '4b825dc642cb6eb9a060e54bf8d69288f04904eb'


_ZERO_SHA = '0' * 40


_BLOB_PROBE_BYTES = 65536


_UNSUPPORTED_MODES = frozenset({'120000', '160000'})


_TEXT_BLOB_MODES = frozenset({'100644', '100755'})


class DispatchPromptError(ValueError):
    def __init__(self, code: str, message: str = ''):
        super().__init__(message or code)
        self.code = code


def _read_bytes(path) -> bytes:
    try:
        return Path(path).read_bytes()
    except OSError as exc:
        raise DispatchPromptError(_READ_ERROR, f'{path}: {exc}') from exc


def load_task_prompt(task_file) -> str:
    """Read the task file as UTF-8 text; decoding problems fail closed."""
    raw = _read_bytes(task_file)
    try:
        return raw.decode('utf-8')
    except UnicodeDecodeError as exc:
        raise DispatchPromptError('task_file_not_utf8', str(exc)) from exc


def material_record(path, raw: bytes) -> dict:
    return {'path': str(path), 'sha256': hashlib.sha256(raw).hexdigest(),
            'bytes': len(raw)}


def _collect_fs_material_blocks(material_paths) -> tuple[list[str], list[dict]]:
    blocks, records = [], []
    for path in material_paths or ():
        raw = _read_bytes(path)
        try:
            body = raw.decode('utf-8')
        except UnicodeDecodeError as exc:
            raise DispatchPromptError('inline_file_not_utf8', f'{path}: {exc}') from exc
        rec = material_record(path, raw)
        records.append(rec)
        blocks.append(_MATERIAL_HEADER.format(path=path, digest=rec['sha256']))
        blocks.append(body)
    return blocks, records


def compose_prompt(prompt_text: str, material_paths=()) -> tuple[str, list[dict]]:
    """Append each material as a ``===== FILE <path> (sha256 ...) =====`` block.

    Returns the composed prompt and one hash record per material so receipts
    can prove exact bytes to review seats without workspace access.
    """
    return compose_prompt_with_blocks(prompt_text, material_paths, ())


def compose_prompt_with_blocks(
    prompt_text: str,
    fs_material_paths=(),
    packaged_blocks=(),
) -> tuple[str, list[dict]]:
    """Compose prompt with filesystem inline materials and in-memory packaged blocks."""
    blocks, records = _collect_fs_material_blocks(fs_material_paths)
    for rec, body in packaged_blocks or ():
        rec_copy = dict(rec)
        records.append(rec_copy)
        blocks.append(_MATERIAL_HEADER.format(path=rec_copy['path'],
                                              digest=rec_copy['sha256']))
        blocks.append(body)
    if not blocks:
        return prompt_text, records
    return '\n'.join([prompt_text.rstrip('\n'), *blocks]) + '\n', records


def _packaged_fail(reason: str, *, overflow: bool = False,
                   unsupported_object: bool = False, **extra) -> dict:
    result = {
        'ok': False,
        'overflow': overflow,
        'unsupported_object': unsupported_object,
        'reason': reason,
        'blocks': [],
        'materials': [],
        'summary': None,
    }
    result.update(extra)
    return result


def _verify_git_commit(root: Path, ref: str | None) -> str | None:
    if not isinstance(ref, str) or not ref.strip():
        return None
    proc = subprocess.run(
        ['git', '-C', str(root), 'rev-parse', '--verify', f'{ref.strip()}^{{commit}}'],
        capture_output=True, text=True, check=False,
    )
    if proc.returncode != 0:
        return None
    sha = proc.stdout.strip()
    return sha if len(sha) == 40 else None


def _resolve_base_commit(root: Path, anchor_sha: str,
                         base_commit: str | None) -> tuple[str | None, str | None]:
    if base_commit is not None:
        base_sha = _verify_git_commit(root, base_commit)
        return (base_sha, 'explicit') if base_sha is not None else (None, None)
    proc = subprocess.run(
        ['git', '-C', str(root), 'rev-list', '--parents', '-n', '1', anchor_sha],
        capture_output=True, text=True, check=False,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        return None, None
    parents = proc.stdout.strip().split()[1:]
    if not parents:
        return _EMPTY_TREE_SHA, 'empty_tree'
    if len(parents) == 1:
        return parents[0], 'parent'
    return parents[0], 'first_parent'


def _normalize_write_set(write_set: Sequence[str] | None) -> tuple[list[str] | None, list[str]]:
    if write_set is None:
        return [], []
    norm: set[str] = set()
    bad: list[str] = []
    for raw in write_set:
        if not isinstance(raw, str):
            bad.append(str(raw))
            continue
        s = raw.strip().replace('\\', '/')
        if (not s or '\x00' in s or s.startswith('/')
                or (len(s) >= 2 and s[1] == ':' and s[0].isalpha())):
            bad.append(raw)
            continue
        parts = [p for p in s.split('/') if p and p != '.']
        if not parts or '..' in parts:
            bad.append(raw)
            continue
        norm.add('/'.join(parts))
    return (None, sorted(set(bad))) if bad else (sorted(norm), [])


def _parse_diff_tree_entries(raw: bytes) -> dict | None:
    tokens = raw.split(b'\x00')
    affected: set[str] = set()
    blob_paths: set[str] = set()
    deleted: set[str] = set()
    unsupported: list[str] = []
    base_blobs: set[tuple[str, str]] = set()
    i = 0
    while i < len(tokens):
        if not tokens[i]:
            i += 1
            continue
        meta = tokens[i].decode('utf-8', errors='replace')
        if not meta.startswith(':'):
            i += 1
            continue
        fields = meta[1:].split(' ')
        if len(fields) < 5:
            return None
        src_mode, dst_mode, old_sha, _, status = fields[:5]
        s_char = status[:1]
        step = 3 if s_char in ('R', 'C') else 2
        if i + step > len(tokens):
            return None
        try:
            p1 = tokens[i + 1].decode('utf-8')
            p2 = tokens[i + 2].decode('utf-8') if step == 3 else None
        except UnicodeDecodeError:
            unsupported.append(tokens[i + 1].decode('utf-8', errors='replace'))
            i += step
            continue
        dst_path = p2 if p2 is not None else p1
        affected.add(p1)
        if p2 is not None:
            affected.add(p2)
        if src_mode in _UNSUPPORTED_MODES or dst_mode in _UNSUPPORTED_MODES:
            unsupported.append(dst_path)
        elif s_char == 'D' or dst_mode == '000000':
            deleted.add(dst_path)
        else:
            blob_paths.add(dst_path)
        if src_mode in _TEXT_BLOB_MODES and old_sha != _ZERO_SHA:
            base_blobs.add((p1, old_sha))
        i += step
    return {
        'file_count': len(affected),
        'blob_paths': sorted(blob_paths),
        'deleted_paths': sorted(deleted),
        'base_blobs': sorted(base_blobs),
        'unsupported': sorted(set(unsupported)),
    }


def _blob_is_text(root: Path, sha: str) -> bool:
    """Stream the entire blob in bounded chunks; require NUL-free UTF-8."""
    proc = subprocess.Popen(
        ['git', '-C', str(root), 'cat-file', 'blob', sha],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    assert proc.stdout is not None
    try:
        decoder = codecs.getincrementaldecoder('utf-8')()
        while True:
            chunk = proc.stdout.read(_BLOB_PROBE_BYTES)
            if not chunk:
                break
            if b'\x00' in chunk:
                proc.kill()
                return False
            try:
                decoder.decode(chunk, final=False)
            except UnicodeDecodeError:
                proc.kill()
                return False
        try:
            decoder.decode(b'', final=True)
        except UnicodeDecodeError:
            return False
        return True
    finally:
        proc.stdout.close()
        if proc.stderr is not None:
            proc.stderr.close()
        proc.wait()


def _base_blob_offenders(root: Path, base_sha: str,
                         base_blobs: Sequence[tuple[str, str]]) -> list[str]:
    if base_sha == _EMPTY_TREE_SHA:
        return []
    return [path for path, sha in base_blobs if not _blob_is_text(root, sha)]


def _batch_check_blob_bytes(root: Path, anchor_sha: str,
                            blob_paths: Sequence[str]) -> tuple[int | None, list[str]]:
    if not blob_paths:
        return 0, []
    query = '\n'.join(f'{anchor_sha}:{p}' for p in blob_paths) + '\n'
    proc = subprocess.run(
        ['git', '-C', str(root), 'cat-file', '--batch-check'],
        input=query.encode('utf-8'), capture_output=True, check=False,
    )
    if proc.returncode != 0:
        return None, list(blob_paths)
    lines = proc.stdout.decode('utf-8', errors='replace').splitlines()
    if len(lines) != len(blob_paths):
        return None, list(blob_paths)
    total = 0
    for path, line in zip(blob_paths, lines):
        parts = line.split()
        if len(parts) < 3 or parts[1] != 'blob' or not parts[2].isdigit():
            return None, [path]
        total += int(parts[2])
    return total, []


def _read_repo_blobs(root: Path, anchor_sha: str,
                     blob_paths: Sequence[str]) -> tuple[list[tuple[dict, str]] | None, list[str]]:
    blocks: list[tuple[dict, str]] = []
    for rel in blob_paths:
        proc = subprocess.run(
            ['git', '-C', str(root), 'cat-file', 'blob', f'{anchor_sha}:{rel}'],
            capture_output=True, check=False,
        )
        if proc.returncode != 0 or b'\x00' in proc.stdout:
            return None, [rel]
        try:
            text = proc.stdout.decode('utf-8')
        except UnicodeDecodeError:
            return None, [rel]
        rec = {
            'kind': 'repo_blob',
            'path': rel,
            'code_anchor': anchor_sha,
            'sha256': hashlib.sha256(proc.stdout).hexdigest(),
            'bytes': len(proc.stdout),
        }
        blocks.append((rec, text))
    return blocks, []
