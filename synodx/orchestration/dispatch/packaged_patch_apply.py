"""Extracted submodule ``packaged_patch_apply`` from ``packaged_patch_executor.py``."""

import subprocess
import tempfile
from pathlib import Path

from synodx.orchestration.dispatch.packaged_patch_validation import (
    PATCH_SCHEMA,
    PackagedPatchError,
    RESULT_SCHEMA,
    _PROBE_MARKER,
    _PROBE_REPLY,
    extract_patch_payload,
    plan_patch_operations,
    resolve_safe_path,
)


def snapshot_workspace_files(planned):
    """记录落盘前的精确字节，缺失文件记为 None。"""
    snapshot = {}
    for item in planned:
        path = Path(item["path"])
        snapshot[path] = path.read_bytes() if path.is_file() else None
    return snapshot


def restore_workspace_files(snapshot):
    """把工作区恢复到快照状态（还原字节或删除新建文件）。"""
    for path, data in snapshot.items():
        path = Path(path)
        if data is None:
            if path.exists() or path.is_symlink():
                path.unlink()
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)


def apply_planned_operations(planned):
    """按计划写 UTF-8 文件并删除目标，返回排序后的相对路径。"""
    touched = []
    for item in planned:
        path = Path(item["path"])
        if item["action"] == "delete":
            if path.exists() or path.is_symlink():
                path.unlink()
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(item["content"] or "", encoding="utf-8", newline="")
        touched.append(item["rel"])
    return sorted(touched)


def build_packaged_prompt(
    task_prompt,
    workspace,
    *,
    context_files=(),
    allowed_paths=(),
    feedback=None,
    max_file_bytes=65536,
):
    """打包任务、受限文件内容和补丁协议为单个后端提示词。"""
    parts = [str(task_prompt)]
    parts.append("<PACKAGED_FILES>")
    for rel in _package_rels(workspace, context_files, allowed_paths):
        parts.append(f"--- {rel} ---")
        text = _read_packaged_file(workspace, rel, max_file_bytes)
        parts.append(text)
    parts.append("</PACKAGED_FILES>")
    if feedback:
        parts.append("<PREVIOUS_ATTEMPT_FEEDBACK>")
        parts.append(str(feedback))
        parts.append("</PREVIOUS_ATTEMPT_FEEDBACK>")
    parts.extend(_protocol_lines())
    return "\n".join(parts)


def _package_rels(workspace, context_files, allowed_paths):
    """收集并去重上下文/允许写入路径中的合法相对路径。"""
    rels = []
    seen = set()
    for candidate in list(context_files) + list(allowed_paths):
        try:
            rel, _ = resolve_safe_path(workspace, candidate)
        except PackagedPatchError:
            continue
        if rel not in seen:
            seen.add(rel)
            rels.append(rel)
    return rels


def _read_packaged_file(workspace, rel, max_file_bytes):
    """读取单个打包文件，超限截断或标记为新文件。"""
    target = workspace / rel
    if not target.is_file():
        return "[NEW FILE - DOES NOT EXIST YET]"
    data = target.read_bytes()
    if len(data) > max_file_bytes:
        head = data[:max_file_bytes].decode("utf-8", errors="replace")
        return head + "\n[TRUNCATED]"
    return data.decode("utf-8", errors="replace")


def _protocol_lines():
    """返回稳定的补丁协议说明行。"""
    return [
        "<PATCH_PROTOCOL>",
        f'Protocol {PATCH_SCHEMA}: reply with exactly one ```json fenced block '
        "and no other prose. The object must be:",
        '{"summary": "short change description", "operations": ['
        '{"op": "write", "path": "relative/path", "content": "..."}]}',
        "Supported ops: write (content str), replace (target str, replacement "
        "str, optional replace_all bool), delete (path only). Paths are "
        "relative to the workspace root, use forward slashes, and must stay "
        "within the allowed write set.",
        "</PATCH_PROTOCOL>",
    ]


def detect_write_probe_artifact(prompt):
    """识别提示词中位于临时目录的写入探针路径，否则返回 None。"""
    if not isinstance(prompt, str) or _PROBE_MARKER not in prompt:
        return None
    tail = prompt.split(_PROBE_MARKER, 1)[1]
    lines = tail.splitlines()
    token = (lines[0] if lines else tail).strip()
    if not token:
        return None
    artifact = Path(token)
    if artifact.name != "write-probe.txt":
        return None
    temp_root = Path(tempfile.gettempdir()).resolve()
    parent = artifact.parent.resolve()
    if not parent.name.startswith("coop-write-probe-"):
        return None
    if parent.parent != temp_root:
        return None
    return artifact


def _default_runner(argv, prompt_text, cwd, timeout_sec):
    """默认后端调用：把提示词经 stdin 送入子进程并收集输出。"""
    proc = subprocess.run(
        list(argv),
        input=prompt_text,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_sec,
    )
    return {
        "returncode": proc.returncode,
        "stdout": proc.stdout or "",
        "stderr": proc.stderr or "",
    }


def _probe_prompt():
    """构造品牌中立的英文写入探针提示词。"""
    return (
        f"Return exactly one ```json fenced block matching {PATCH_SCHEMA}. "
        "The block must write a file named write-probe.txt whose content is "
        f"exactly {_PROBE_REPLY}. Respond with no other prose. Example: "
        '{"summary": "probe", "operations": [{"op": "write", '
        '"path": "write-probe.txt", "content": "PROBE-OK"}]}'
    )


def _run_write_probe(probe, backend_argv, runner, timeout_sec):
    """执行一次写入探针并如实报告结果。"""
    workspace = probe.parent.resolve()
    result = runner(backend_argv, _probe_prompt(), workspace, timeout_sec)
    ok = False
    try:
        payload = extract_patch_payload(result.get("stdout", "") or "")
        plans = plan_patch_operations(
            workspace, payload["operations"], allowed_paths={"write-probe.txt"}
        )
        apply_planned_operations(plans)
        ok = (
            probe.is_file()
            and probe.read_text(encoding="utf-8").strip() == _PROBE_REPLY
        )
    except (PackagedPatchError, OSError, ValueError, TypeError, KeyError):
        ok = False
    return {
        "ok": ok,
        "schema": RESULT_SCHEMA,
        "mode": "write_probe",
        "reply": _PROBE_REPLY if ok else "",
        "error_code": None if ok else "write_artifact_missing",
    }


def _git_output(args, workspace, *, check=True):
    """在工作区执行 git 子命令并返回 strip 后的 stdout。"""
    proc = subprocess.run(
        ["git"] + list(args),
        cwd=str(workspace),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if check and proc.returncode != 0:
        raise PackagedPatchError("git_command_failed", proc.stderr[:400])
    return proc.stdout.strip(), proc.returncode


def _stage_paths(workspace, touched):
    """仅暂存仍存在或已被跟踪的 touched 路径。"""
    staging = []
    for rel in touched:
        path = workspace / rel
        if path.exists() or path.is_symlink():
            staging.append(rel)
            continue
        tracked, _ = _git_output(
            ["ls-files", "--", rel], workspace, check=False
        )
        if tracked:
            staging.append(rel)
    if staging:
        _git_output(["add", "-A", "--"] + staging, workspace)
    return staging
