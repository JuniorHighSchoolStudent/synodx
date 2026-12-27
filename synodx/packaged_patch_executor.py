"""品牌中立的结构化补丁打包执行器。

把一次工作拆成「打包上下文 -> 后端返回单个补丁 JSON -> 原子规划 ->
落盘 -> 可选验证 -> 可选提交」的闭环。所有路径都严格限制在工作区内，
不硬编码任何具体后端、模型或资源池品牌。
"""
import json
import re
import subprocess
import tempfile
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


def _staged_paths_no_renames(workspace):
    """列出相对 HEAD 的原始暂存路径；--no-renames 把重命名拆成删除+新增两端。

    REVIEW-1 r3 Major-01: 路径身份按原始字节保留（不 strip），否则
    `" target.py"` 会被折叠成 `"target.py"`，令重命名越界逃过写集检查。
    """
    proc = subprocess.run(
        ["git", "diff", "--cached", "--no-renames", "--name-only", "-z"],
        cwd=str(workspace),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="surrogateescape",
    )
    if proc.returncode != 0:
        raise PackagedPatchError(
            "git_commit_failed", (proc.stderr or proc.stdout or "").strip())
    return [item.replace("\\", "/") for item in proc.stdout.split("\x00") if item]


def _git_commit(workspace, touched, message):
    """仅提交 touched 文件；索引中任何写集外路径都令提交失败关闭。

    REVIEW-1 r3 Major-01: 以原始（未 strip）路径身份比对，前后两次检查一致。
    """
    touched_norm = {str(p).replace("\\", "/") for p in touched}
    extra_before = [p for p in _staged_paths_no_renames(workspace)
                    if p not in touched_norm]
    if extra_before:
        raise PackagedPatchError(
            "unexpected_staged_files",
            f"index already contains files outside write set: {extra_before}")
    _stage_paths(workspace, touched)
    extra_after = [p for p in _staged_paths_no_renames(workspace)
                   if p not in touched_norm]
    if extra_after:
        raise PackagedPatchError(
            "unexpected_staged_files",
            f"index already contains files outside write set: {extra_after}")
    _git_output(["diff", "--cached", "--check"], workspace)
    _git_output(
        [
            "-c", "user.name=packaged-patch-executor",
            "-c", "user.email=packaged-patch@local",
            "commit", "-m", message,
        ],
        workspace,
    )
    sha, _ = _git_output(["rev-parse", "HEAD"], workspace)
    return sha


def _run_work(
    *,
    workspace,
    prompt,
    backend_argv,
    context_files,
    allowed_paths,
    verify_cmd,
    commit,
    commit_message,
    max_attempts,
    timeout_sec,
    runner,
):
    """正常路径：带有限重试的打包执行、验证回滚与提交。"""
    allow_set = set(allowed_paths) if allowed_paths is not None else None
    feedback = None
    last_code = None
    last_error = ""
    for attempt in range(1, max_attempts + 1):
        outcome = _work_attempt(
            workspace=workspace,
            prompt=prompt,
            backend_argv=backend_argv,
            context_files=context_files,
            allowed_paths=allowed_paths,
            allow_set=allow_set,
            verify_cmd=verify_cmd,
            commit=commit,
            commit_message=commit_message,
            feedback=feedback,
            timeout_sec=timeout_sec,
            runner=runner,
        )
        if outcome.get("ok"):
            outcome["attempts"] = attempt
            return outcome
        feedback = outcome["feedback"]
        last_code = outcome["error_code"]
        last_error = feedback
    return {
        "ok": False,
        "schema": RESULT_SCHEMA,
        "mode": "work",
        "attempts": max_attempts,
        "error_code": last_code,
        "error": last_error,
        "touched_files": [],
        "commit_sha": None,
    }


def _work_attempt(
    *,
    workspace,
    prompt,
    backend_argv,
    context_files,
    allowed_paths,
    allow_set,
    verify_cmd,
    commit,
    commit_message,
    feedback,
    timeout_sec,
    runner,
):
    """执行单次打包尝试，失败时返回可供下轮重试的反馈。"""
    packaged = build_packaged_prompt(
        prompt,
        workspace,
        context_files=context_files,
        allowed_paths=allowed_paths,
        feedback=feedback,
    )
    result = runner(backend_argv, packaged, workspace, timeout_sec)
    returncode = result.get("returncode", -1)
    stdout = result.get("stdout", "") or ""
    stderr = result.get("stderr", "") or ""
    if returncode != 0:
        text = f"backend_exit_{returncode}: {stderr[:400]}"
        return _attempt_failure("backend_exit", text)

    try:
        payload = extract_patch_payload(stdout)
        plans = plan_patch_operations(
            workspace, payload["operations"], allowed_paths=allow_set
        )
    except PackagedPatchError as exc:
        text = f"{exc.code}: {exc}"
        return _attempt_failure(exc.code, text)

    snapshot = snapshot_workspace_files(plans)
    touched = apply_planned_operations(plans)
    if verify_cmd:
        proc = subprocess.run(
            verify_cmd,
            shell=True,
            cwd=str(workspace),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_sec,
        )
        if proc.returncode != 0:
            restore_workspace_files(snapshot)
            tail = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()[-400:]
            return _attempt_failure("verify_failed", f"verify_failed: {tail}")

    commit_sha = None
    if commit:
        try:
            commit_sha = _git_commit(
                workspace,
                touched,
                commit_message or payload.get("summary") or "Apply packaged patch",
            )
        except PackagedPatchError as exc:
            return _attempt_failure(exc.code, f"{exc.code}: {exc}")
    return {
        "ok": True,
        "schema": RESULT_SCHEMA,
        "mode": "work",
        "touched_files": touched,
        "summary": payload.get("summary") or "",
        "commit_sha": commit_sha,
    }


def _attempt_failure(code, feedback):
    """构造一次失败尝试的统一反馈结构。"""
    return {
        "ok": False,
        "error_code": code,
        "feedback": feedback,
    }


def run_packaged_patch_executor(
    *,
    workspace,
    prompt,
    backend_argv,
    context_files=(),
    allowed_paths=(),
    verify_cmd=None,
    commit=False,
    commit_message=None,
    max_retries=1,
    timeout_sec=900,
    runner=None,
):
    """品牌中立的打包补丁端到端执行入口。"""
    runner = runner or _default_runner
    workspace = Path(workspace)
    probe = detect_write_probe_artifact(prompt)
    if probe is not None:
        return _run_write_probe(probe, backend_argv, runner, timeout_sec)
    return _run_work(
        workspace=workspace,
        prompt=prompt,
        backend_argv=backend_argv,
        context_files=context_files,
        allowed_paths=allowed_paths,
        verify_cmd=verify_cmd,
        commit=commit,
        commit_message=commit_message,
        max_attempts=1 + max(0, int(max_retries)),
        timeout_sec=timeout_sec,
        runner=runner,
    )
