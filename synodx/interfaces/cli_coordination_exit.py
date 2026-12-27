"""Layer 6: ``synodx gc coordination-exit {plan, apply}`` 命令行入口。"""
from __future__ import annotations
import json
from pathlib import Path
from ..telemetry.coordination_exit_runner import (
    CoordinationExitError, apply_coordination_exit_plan, run_coordination_exit_plan,
)


def register_coordination_exit_subcommand(actions) -> None:
    command = actions.add_parser("coordination-exit")
    sub = command.add_subparsers(dest="coordination_exit_action", required=True)
    plan = sub.add_parser("plan")
    plan.add_argument("project_root", type=Path)
    plan.add_argument("--keep-recent", type=int, default=10)
    plan.add_argument("--min-age-hours", type=float, default=24.0)
    plan.add_argument("--allow-short-active-window", action="store_true")
    plan.add_argument("--hold-id", action="append", dest="hold_ids", default=[])
    plan.add_argument("--no-worktrees", action="store_false", dest="include_worktrees")
    plan.add_argument("--output", type=Path)
    apply = sub.add_parser("apply")
    apply.add_argument("project_root", type=Path)
    apply.add_argument("--plan", type=Path, required=True)
    apply.add_argument("--expected-digest", required=True)
    apply.add_argument("--confirm", action="store_true")
    apply.add_argument("--min-age-hours", type=float, default=24.0)
    apply.add_argument("--allow-short-active-window", action="store_true")
    apply.add_argument("--output", type=Path)


def _emit(value, output: Path | None) -> None:
    text = json.dumps(value, ensure_ascii=False, indent=2)
    if output is not None:
        Path(output).write_text(text + "\n", encoding="utf-8")
    else:
        print(text)


def _run_plan(args) -> dict:
    return run_coordination_exit_plan(
        Path(args.project_root), keep_recent=args.keep_recent,
        min_age_hours=args.min_age_hours,
        allow_short_active_window=args.allow_short_active_window,
        hold_ids=args.hold_ids or (), include_worktrees=args.include_worktrees)


def _run_apply(args) -> dict:
    return apply_coordination_exit_plan(
        Path(args.project_root), plan_path=args.plan,
        expected_digest=args.expected_digest, confirm=args.confirm,
        min_age_hours=args.min_age_hours,
        allow_short_active_window=args.allow_short_active_window)


def execute_coordination_exit_subcommand(args) -> int:
    output = getattr(args, "output", None)
    try:
        result = (_run_plan(args) if args.coordination_exit_action == "plan"
                  else _run_apply(args))
        _emit(result, output)
        return 0
    except CoordinationExitError as error:
        _emit({"status": "error", "code": error.code, "message": str(error)}, output)
        return 2
