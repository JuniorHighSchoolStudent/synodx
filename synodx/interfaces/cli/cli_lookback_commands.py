"""Layer 6 CLI: ``synodx lookback`` 5-axis quality, trace dry-run & fixture freezer."""

from __future__ import annotations

import json
from pathlib import Path

from synodx.telemetry.bootstrap.lookback_plugin import run_long_horizon_lookback
from synodx.telemetry.trace.trace_fixture_freezer import freeze_task_trace_to_fixture


def register_lookback_subcommand(subparsers) -> None:
    """Register top-level ``lookback`` subcommand."""
    cmd = subparsers.add_parser("lookback")
    cmd.add_argument("--project", type=Path, default=Path("."))
    cmd.add_argument("--mode", choices=("fast", "full"), default="fast")
    cmd.add_argument("--manifest", type=Path, default=None)
    cmd.add_argument("--audit-receipt", action="append", type=Path, default=[])
    cmd.add_argument("--trace-fixtures-dir", type=Path, default=None)
    cmd.add_argument("--freeze-trace-fixture", action="store_true")
    cmd.add_argument("--task-id", type=str, default=None)
    cmd.add_argument("--fixture-out", type=Path, default=None)
    cmd.add_argument("--global-config", type=Path, default=None)
    cmd.add_argument("--project-config", type=Path, default=None)
    cmd.add_argument("--bootstrap-first-run", action="store_true")
    cmd.add_argument("--no-write", action="store_true")
    cmd.add_argument("--output", type=Path, default=None)


def _emit_json(payload: dict, output_path: Path | None) -> None:
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    if output_path is not None:
        Path(output_path).write_text(text, encoding="utf-8")
    print(text, end="")


def execute_lookback_command(args) -> int:
    """Execute ``synodx lookback`` or ``--freeze-trace-fixture`` (exit 0/1/2/3)."""
    out_file = getattr(args, "output", None)
    if bool(getattr(args, "freeze_trace_fixture", False)):
        try:
            if getattr(args, "fixture_out", None) is None:
                raise ValueError("fixture_out_required")
            frozen = freeze_task_trace_to_fixture(
                Path(args.project),
                task_id=str(getattr(args, "task_id", None) or ""),
                fixture_out=Path(args.fixture_out),
            )
        except Exception as exc:
            _emit_json({"ok": False, "code": getattr(exc, "code", "freeze_trace_error"), "error": str(exc)}, out_file)
            return 3
        _emit_json(frozen, out_file)
        return 0
    try:
        report = run_long_horizon_lookback(
            Path(args.project),
            mode=args.mode,
            manifest_path=args.manifest,
            global_config_path=args.global_config,
            project_config_path=args.project_config,
            bootstrap_first_run=bool(args.bootstrap_first_run),
            write_report=not bool(args.no_write),
            audit_receipts=list(getattr(args, "audit_receipt", None) or ()),
            trace_fixtures_dir=getattr(args, "trace_fixtures_dir", None),
        )
    except Exception as exc:
        _emit_json({"ok": False, "code": getattr(exc, "code", "lookback_error"), "error": str(exc)}, out_file)
        return 3
    _emit_json(report, out_file)
    return int(report.get("exit_code", 0))
