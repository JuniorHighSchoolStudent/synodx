"""品牌中立的结构化补丁打包执行器。

把一次工作拆成「打包上下文 -> 后端返回单个补丁 JSON -> 原子规划 ->
落盘 -> 可选验证 -> 可选提交」的闭环。所有路径都严格限制在工作区内，
不硬编码任何具体后端、模型或资源池品牌。
"""

import subprocess
from pathlib import Path

from synodx.runtime.execution.process_env_policy import runtime_timeout
from synodx.runtime.execution.replay_seam import require_replay_seam_or_none
from synodx.runtime.execution.replay_seam_handles import check_verifier_reentrancy
from synodx.orchestration.dispatch.packaged_patch_validation import (
    PackagedPatchError,
    RESULT_SCHEMA,
    extract_patch_payload,
    plan_patch_operations,
    PATCH_SCHEMA,
    resolve_safe_path,
)
from synodx.orchestration.dispatch.packaged_patch_apply import (
    _default_runner,
    _git_output,
    _run_write_probe,
    _stage_paths,
    apply_planned_operations,
    build_packaged_prompt,
    detect_write_probe_artifact,
    restore_workspace_files,
    snapshot_workspace_files,
)

from synodx.orchestration.dispatch import (
    packaged_patch_validation as _packaged_patch_validation,
    packaged_patch_apply as _packaged_patch_apply,
)
from synodx.runtime.facade_bridge import install_facade_bridge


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
        check_verifier_reentrancy(str(verify_cmd))
        seam = require_replay_seam_or_none("io.verifier.packaged_patch")
        if seam is not None:
            ex = seam.intercept_verifier(str(verify_cmd), Path(workspace))
            rc, out_t, err_t = int(ex.exit_code), ex.stdout_text, ex.stderr_text
        else:
            proc = subprocess.run(
                verify_cmd, shell=True, cwd=str(workspace), capture_output=True,
                text=True, encoding="utf-8", errors="replace", timeout=timeout_sec,
            )
            rc, out_t, err_t = proc.returncode, proc.stdout or "", proc.stderr or ""
        if rc != 0:
            restore_workspace_files(snapshot)
            tail = (out_t + "\n" + err_t).strip()[-400:]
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
    timeout_sec=None,
    runner=None,
):
    """品牌中立的打包补丁端到端执行入口。"""
    timeout_sec = runtime_timeout("PATCH_EXEC", explicit=timeout_sec)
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


install_facade_bridge(__name__, (_packaged_patch_validation, _packaged_patch_apply))
