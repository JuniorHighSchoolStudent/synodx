"""Layer 4: 回合 prompt/argv 纯渲染 —— 自包含、无执行器/存储/审批依赖。

``_git_text``、``build_turn_prompt``、``_expand_argv`` 自 ``mobile_task_executor`` 抽出，
仅依赖同层 ``owner_intent_gateway.get_mobile_sync_summary``；供执行器与审批模块共用同一
渲染口径，避免双重实现漂移。
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
from collections.abc import Mapping
from pathlib import Path

from synodx.runtime.execution.process_env_policy import runtime_timeout
from synodx.orchestration.scheduler.owner_intent_gateway import get_mobile_sync_summary
from synodx.runtime.execution.process_env_policy import check_env_policy_conflicts, merge_process_env, validate_blocked_env_keys, validate_env_mapping

_ASK = "只读模式：请用简洁中文回答，不要修改任何文件。"
_WORK = "工作模式：请安全执行请求的任务，并总结变更。"
_SLOTS = ("{prompt_file}", "{output_file}", "{project_root}", "{mode}", "{model}", "{prompt}",
          "{effort}", "{turn_dir}")
_ENV_SLOTS = ("{turn_dir}", "{project_root}", "{prompt_file}", "{output_file}", "{mode}", "{model}",
              "{effort}")
_SLOT_RE = re.compile("|".join(re.escape(slot) for slot in _SLOTS))
_ENV_SLOT_RE = re.compile("|".join(re.escape(slot) for slot in _ENV_SLOTS))
ALLOWED_EFFORTS = frozenset({"", "low", "medium", "high", "xhigh"})


class EffortError(ValueError):
    def __init__(self, code: str = "invalid_effort", message: str = "", *,
                 status_code: int = 400):
        self.code = code
        self.status_code = status_code
        super().__init__(message or code)


def normalize_effort(value: object) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise EffortError("invalid_effort", status_code=400)
    effort = value.strip().lower()
    if effort not in ALLOWED_EFFORTS:
        raise EffortError("invalid_effort", status_code=400)
    return effort


def _git_text(root: Path, args: list[str]) -> str:
    env = {**os.environ, "GIT_CEILING_DIRECTORIES": os.fspath(root)}
    try:
        done = subprocess.run(["git", "-C", os.fspath(root), *args], capture_output=True, check=False,
                              text=True, encoding="utf-8", errors="replace", timeout=runtime_timeout("GIT_PROMPT"), shell=False, env=env)
    except (OSError, subprocess.SubprocessError):
        return ""
    return done.stdout.strip() if done.returncode == 0 else ""


def build_turn_prompt(project_root: Path, turn: dict) -> str:
    root, mode = Path(project_root), str(turn.get("mode") or "ask")
    head = _git_text(root, ["rev-parse", "--short", "HEAD"]) or "unknown"
    changed = len([line for line in _git_text(root, ["diff", "--name-only", "HEAD"]).splitlines() if line.strip()])
    opened = int(get_mobile_sync_summary(root).get("open_help_count") or 0)
    rows = (f"project: {root.name or 'project'}", f"mode: {mode}", f"guidance: {_WORK if mode == 'work' else _ASK}",
            f"head: {head}", f"changed_files: {changed}", f"open_inbox: {opened}", "prompt:", str(turn.get("prompt") or ""))
    return "\n".join(rows)


def _slot_values(executor: dict, prompt_file: Path, output_file: Path, project_root: Path,
                 *, turn_dir=None) -> dict[str, str]:
    mode = executor.get("mode")
    if not isinstance(mode, str):
        modes = executor.get("modes") or [""]
        mode = modes[0] if isinstance(modes, (list, tuple)) and modes else ""
    model = executor.get("resolved_model") or executor.get("model_id") or ""
    effort = normalize_effort(executor.get("resolved_effort") or executor.get("frozen_effort")
                              or executor.get("effort") or "")
    resolved_turn_dir = Path(turn_dir) if turn_dir is not None else Path(prompt_file).parent
    return {"{prompt_file}": os.fspath(prompt_file), "{output_file}": os.fspath(output_file),
            "{project_root}": os.fspath(project_root), "{mode}": str(mode),
            "{model}": model if isinstance(model, str) else "", "{effort}": effort,
            "{turn_dir}": os.fspath(resolved_turn_dir)}


def _render_slots(text: str, values: dict[str, str], pattern: re.Pattern[str]) -> str:
    """Substitute slots once without rescanning replacement text."""
    return pattern.sub(lambda match: values[match.group(0)], text)


def _expand_argv(executor: dict, prompt_text: str, prompt_file: Path, output_file: Path,
                 project_root: Path, *, turn_dir=None) -> list[str]:
    values = _slot_values(executor, prompt_file, output_file, project_root, turn_dir=turn_dir)
    values["{prompt}"] = prompt_text
    return [
        _render_slots(str(part), values, _SLOT_RE)
        for part in (executor.get("argv_template") or [])
    ]


def validate_executor_env(raw) -> dict[str, str]:
    return validate_env_mapping(raw, error_code="invalid_executor_env")


def expand_executor_blocked_env_keys(executor: Mapping) -> tuple[str, ...]:
    if not isinstance(executor, Mapping) or "blocked_env_keys" not in executor:
        return ()
    return validate_blocked_env_keys(executor["blocked_env_keys"])


def expand_executor_env(executor: dict, prompt_text: str, prompt_file: Path, output_file: Path,
                        project_root: Path, *, turn_dir=None) -> dict[str, str] | None:
    if not isinstance(executor, dict) or "env" not in executor:
        return None
    validated = validate_executor_env(executor["env"])
    if not validated:
        return None
    values = _slot_values(executor, prompt_file, output_file, project_root, turn_dir=turn_dir)
    return {
        name: _render_slots(value, values, _ENV_SLOT_RE)
        for name, value in validated.items()
    }


def canonical_prompt_sha256(prompt_text: str) -> str:
    """渲染 prompt 的 UTF-8 字节摘要，作为 ``frozen_prompt_sha256`` 的单一口径。"""
    return hashlib.sha256(prompt_text.encode("utf-8")).hexdigest()
