"""Extracted submodule ``packaged_patch_validation`` from ``packaged_patch_executor.py``."""

import json
import re
from pathlib import Path


PATCH_SCHEMA = "packaged-patch/1"


RESULT_SCHEMA = "packaged-patch-result/1"


_PROBE_MARKER = "PROBE-ARTIFACT:"


_PROBE_REPLY = "PROBE-OK"


_ALLOWED_OPS = ("write", "replace", "delete")


_FENCE_RE = re.compile(
    r"```[ \t]*[A-Za-z0-9_+-]*[ \t]*(?:\r?\n)?(?P<body>.*?)```",
    re.DOTALL,
)


class PackagedPatchError(ValueError):
    """携带稳定错误码的补丁协议异常。"""

    def __init__(self, code, message=""):
        super().__init__(message or code)
        self.code = code


def _normalize_rel(rel_path):
    """把相对路径统一成正斜杠形式。"""
    return str(rel_path).replace("\\", "/").strip()


def _normalize_allowed(paths):
    """规范化允许写入集合（正斜杠、去首尾空白、去前导 ./）。"""
    result = set()
    for raw in paths:
        item = str(raw).replace("\\", "/").strip()
        while item.startswith("./"):
            item = item[2:]
        if item:
            result.add(item)
    return result


def _check_symlinks(root, candidate, parts):
    """拒绝存在于工作区内但指向工作区外的符号链接/junction。"""
    current = root
    for part in parts:
        current = current / part
        if not current.is_symlink():
            continue
        try:
            current.resolve().relative_to(root)
        except ValueError:
            raise PackagedPatchError("unsafe_path")


def resolve_safe_path(workspace, rel_path, *, allowed_paths=None):
    """把相对路径解析为工作区内安全目标，返回 (规范相对路径, 目标 Path)。"""
    raw = _normalize_rel(rel_path)
    if not raw or raw.startswith("/") or raw.startswith("~"):
        raise PackagedPatchError("unsafe_path")
    first_segment = raw.split("/", 1)[0]
    if ":" in first_segment or Path(raw).is_absolute():
        raise PackagedPatchError("unsafe_path")

    parts = raw.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise PackagedPatchError("unsafe_path")
    if any(part.lower() == ".git" for part in parts):
        raise PackagedPatchError("unsafe_path")

    root = workspace.resolve()
    candidate = root.joinpath(*parts)
    try:
        resolved = candidate.resolve()
        resolved.relative_to(root)
    except (ValueError, OSError):
        raise PackagedPatchError("unsafe_path")
    _check_symlinks(root, candidate, parts)

    if allowed_paths is not None:
        allowed = _normalize_allowed(allowed_paths)
        if raw not in allowed:
            raise PackagedPatchError(
                "write_set_violation", f"path outside allowed write set: {raw}"
            )
    return raw, resolved


def _validate_payload(value):
    """校验补丁对象结构，错误时抛 invalid_patch_payload。"""
    if not isinstance(value, dict):
        raise PackagedPatchError("invalid_patch_payload")
    operations = value.get("operations")
    if not isinstance(operations, list):
        raise PackagedPatchError("invalid_patch_payload")
    for op in operations:
        if not isinstance(op, dict) or op.get("op") not in _ALLOWED_OPS:
            raise PackagedPatchError("invalid_patch_payload")
        if not isinstance(op.get("path"), str) or not op["path"].strip():
            raise PackagedPatchError("invalid_patch_payload")
        if op["op"] == "write" and not isinstance(op.get("content"), str):
            raise PackagedPatchError("invalid_patch_payload")
        if op["op"] == "replace":
            if not isinstance(op.get("target"), str) or not op["target"]:
                raise PackagedPatchError("invalid_patch_payload")
            if not isinstance(op.get("replacement"), str):
                raise PackagedPatchError("invalid_patch_payload")
    return value


def _loads_object(text):
    """把文本解析为 dict，失败或非对象返回 None。"""
    try:
        value = json.loads(text.strip())
    except (ValueError, TypeError):
        return None
    return value if isinstance(value, dict) else None


def _iter_balanced_objects(text):
    """产出文本中所有最外层平衡的 {...} 子串，跳过字符串内的大括号。"""
    start = None
    depth = 0
    in_string = False
    escaped = False
    for index, char in enumerate(text):
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            if depth == 0:
                start = index
            depth += 1
        elif char == "}" and depth > 0:
            depth -= 1
            if depth == 0 and start is not None:
                yield text[start:index + 1]
                start = None


def extract_patch_payload(raw_text):
    """从原始文本提取并校验 packaged-patch/1 对象。"""
    text = raw_text.strip() if isinstance(raw_text, str) else ""
    direct = _loads_object(text)
    if isinstance(direct, dict) and isinstance(direct.get("operations"), list):
        return _validate_payload(direct)

    fenced = []
    for match in _FENCE_RE.finditer(text):
        value = _loads_object(match.group("body"))
        if isinstance(value, dict) and isinstance(value.get("operations"), list):
            fenced.append(value)
    if fenced:
        return _validate_payload(fenced[-1])

    scanned = []
    for chunk in _iter_balanced_objects(text):
        if "operations" not in chunk:
            continue
        value = _loads_object(chunk)
        if isinstance(value, dict) and isinstance(value.get("operations"), list):
            scanned.append(value)
    if scanned:
        return _validate_payload(scanned[-1])

    raise PackagedPatchError("invalid_patch_payload")


def _current_content(virtual, rel, path):
    """取虚拟内容；虚拟未覆盖时回退到磁盘 UTF-8。"""
    if rel in virtual:
        return virtual[rel]
    return path.read_text(encoding="utf-8") if path.is_file() else None


def plan_patch_operations(workspace, operations, *, allowed_paths=None):
    """在内存中依序组合并校验全部操作，返回最终落盘计划。"""
    virtual = {}
    for op in operations:
        rel, target = resolve_safe_path(
            workspace, op["path"], allowed_paths=allowed_paths
        )
        current = _current_content(virtual, rel, target)
        kind = op["op"]
        if kind == "write":
            virtual[rel] = op["content"]
        elif kind == "replace":
            virtual[rel] = _plan_replace(current, op)
        else:
            if current is None:
                raise PackagedPatchError("file_not_found")
            virtual[rel] = None

    planned = []
    for rel, content in virtual.items():
        _, target = resolve_safe_path(
            workspace, rel, allowed_paths=allowed_paths
        )
        planned.append({
            "rel": rel,
            "path": target,
            "action": "delete" if content is None else "write",
            "content": content,
        })
    return planned


def _plan_replace(current, op):
    """计算一次 replace 后的虚拟内容，严格校验出现次数。"""
    if current is None:
        raise PackagedPatchError("replace_target_not_found")
    needle = op["target"]
    count = current.count(needle)
    if count == 0:
        raise PackagedPatchError("replace_target_not_found")
    if count > 1 and not op.get("replace_all"):
        raise PackagedPatchError("replace_target_ambiguous")
    if op.get("replace_all"):
        return current.replace(needle, op["replacement"])
    return current.replace(needle, op["replacement"], 1)
