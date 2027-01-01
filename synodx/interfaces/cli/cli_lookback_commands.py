"""Layer 6 CLI: ``synodx lookback`` 5-axis quality & principle-drift audit."""

from __future__ import annotations

import json
from pathlib import Path

from synodx.telemetry.bootstrap.lookback_plugin import run_long_horizon_lookback


def register_lookback_subcommand(subparsers) -> None:
    """Register top-level ``lookback`` subcommand."""
    cmd = subparsers.add_parser("lookback")
    cmd.add_argument("--project", type=Path, default=Path("."))
    cmd.add_argument("--mode", choices=("fast", "full"), default="fast")
    cmd.add_argument("--manifest", type=Path, default=None)
    cmd.add_argument("--audit-receipt", action="append", type=Path, default=[])
    cmd.add_argument("--global-config", type=Path, default=None)
    cmd.add_argument("--project-config", type=Path, default=None)
    cmd.add_argument("--bootstrap-first-run", action="store_true")
    cmd.add_argument("--no-write", action="store_true")
    cmd.add_argument("--output", type=Path, default=None)


def execute_lookback_command(args) -> int:
    """Execute ``synodx lookback`` and return canonical exit code (0/1/2/3)."""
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
        )
    except Exception as exc:
        err = {"ok": False, "code": getattr(exc, "code", "lookback_error"), "error": str(exc)}
        text = json.dumps(err, ensure_ascii=False, indent=2) + "\n"
        if getattr(args, "output", None) is not None:
            Path(args.output).write_text(text, encoding="utf-8")
        print(text, end="")
        return 3
    text = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    if getattr(args, "output", None) is not None:
        Path(args.output).write_text(text, encoding="utf-8")
    print(text, end="")
    return int(report.get("exit_code", 0))
