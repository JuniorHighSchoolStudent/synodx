"""Layer 6: CLI handler for ``synodx analytics --session-dry-run``.

Bridges the Layer 6 Desktop lifecycle hook signal classifiers into the Layer 5
historical session dry-run statistical evaluator without mutating any disk state
or invoking any external model endpoints.
"""

from __future__ import annotations

import sys

from synodx.interfaces.cli.cli_json_and_parsers import _emit_json
from synodx.interfaces.remote.desktop_hook_directives import (
    execution_directive,
    is_stop_review_or_cleanup_prompt,
)
from synodx.interfaces.remote.desktop_plan_hook_runner import _is_plan_discussion_signal
from synodx.runtime.adapters.historical_session_transcript_reader import (
    HISTORICAL_SESSION_SOURCES,
)
from synodx.telemetry.trace.historical_session_dry_run_evaluator import (
    build_historical_session_dry_run_report,
    format_historical_session_dry_run_markdown,
)


def classify_turn_with_desktop_hook(_source_id: str, prompt_text: str) -> dict:
    """Classify one historical user prompt in-memory against current Desktop hook rules."""
    payload = {"prompt": prompt_text}
    exec_text = execution_directive(payload, prompt_text)
    suppressed = bool(not exec_text and is_stop_review_or_cleanup_prompt(prompt_text))
    if exec_text:
        route = "execution_route"
    elif _is_plan_discussion_signal(payload):
        route = "dual_review"
    else:
        route = "normal_chat"
    return {
        "current_route": route,
        "suppressed_stop_or_diag": suppressed,
    }


def _parse_requested_sources(raw_sources: str | None) -> tuple[list[str] | None, list[str]]:
    if raw_sources is None or not str(raw_sources).strip():
        return list(HISTORICAL_SESSION_SOURCES), []
    parts = [part.strip().lower() for part in str(raw_sources).split(",") if part.strip()]
    unknown = [part for part in parts if part not in HISTORICAL_SESSION_SOURCES]
    if unknown or not parts:
        return None, unknown or ["<empty>"]
    deduped: list[str] = []
    for item in parts:
        if item not in deduped:
            deduped.append(item)
    return deduped, []


def execute_analytics_session_dry_run(args) -> int:
    """Execute ``synodx analytics --session-dry-run`` and emit JSON or Markdown."""
    sources, invalid = _parse_requested_sources(getattr(args, "sources", None))
    if sources is None:
        message = (
            f"unsupported --sources value(s): {', '.join(invalid)} "
            f"(expected subset of {', '.join(HISTORICAL_SESSION_SOURCES)})"
        )
        payload = {
            "ok": False,
            "status": "error",
            "error_code": "invalid_session_sources",
            "error": message,
        }
        if (
            getattr(args, "as_json", False)
            or getattr(args, "format", None) == "json"
            or getattr(args, "output", None) is not None
        ):
            _emit_json(payload, getattr(args, "output", None))
        else:
            print(f"invalid_session_sources: {message}")
        return 2

    report = build_historical_session_dry_run_report(
        args.project_root,
        turn_classifier_fn=classify_turn_with_desktop_hook,
        home_dir=getattr(args, "home_dir", None),
        sources=sources,
        window_days=args.days,
        since_ts=args.since_ts,
        now_ts=getattr(args, "now_ts", None),
        include_all_workspaces=bool(getattr(args, "include_all_workspaces", False)),
    )
    if getattr(args, "as_json", False) or getattr(args, "format", None) == "json":
        _emit_json(report, getattr(args, "output", None))
        return 0
    markdown = format_historical_session_dry_run_markdown(report)
    output_path = getattr(args, "output", None)
    if output_path is not None:
        output_path.write_text(markdown, encoding="utf-8")
    else:
        sys.stdout.write(markdown)
    return 0
