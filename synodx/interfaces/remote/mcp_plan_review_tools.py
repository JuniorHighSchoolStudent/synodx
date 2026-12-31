"""Layer 6: Closed-schema stdio MCP tool for 2-round cross-family plan review (`coop_review_plan`)."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from synodx.interfaces.governance.verification_helpers import CORE_GATE_FILES
from synodx.interfaces.remote.mcp_orchestration_tools import strict_silence_stdout_and_fd1
from synodx.orchestration.plan_review.automated_plan_review_runner import (
    run_automated_plan_cross_review,
)
from synodx.orchestration.plan_review.plan_review_primitives import PlanCrossReviewEngineError

_REVIEW_PLAN_KEYS = frozenset({
    "project_root",
    "project_id",
    "author_family",
    "plan_markdown",
    "plan_file",
    "plan_id",
    "base_commit",
    "goal_digest",
    "acceptance_criteria",
    "non_goals",
    "write_set",
    "external_priors",
    "require_external_priors",
    "cross_review_mode",
    "review_scope",
    "supersedes",
    "audit_roles",
    "probe_budget",
    "refresh_stale",
    "receipt_output",
})


def build_coop_review_plan_schema(schema_builder) -> dict:
    text = {"type": "string"}
    strings = {"type": "array", "items": text}
    flag = {"type": "boolean"}
    return schema_builder(
        {
            "author_family": {"type": ["string", "array"], "items": text},
            "plan_markdown": text,
            "plan_file": text,
            "plan_id": text,
            "base_commit": text,
            "goal_digest": text,
            "acceptance_criteria": strings,
            "non_goals": strings,
            "write_set": strings,
            "external_priors": {"type": ["object", "array"]},
            "require_external_priors": flag,
            "cross_review_mode": {"type": "string", "enum": ["always", "on_disagreement"]},
            "review_scope": {"type": "string", "enum": ["major", "milestone", "routine"]},
            "supersedes": text,
            "audit_roles": strings,
            "probe_budget": {"type": "integer"},
            "refresh_stale": flag,
            "receipt_output": text,
        },
        ("author_family",),
    )


def tool_review_plan(project_root: Path, global_path, project_path, args: Mapping) -> dict:
    """Execute 2-round (Blind R1 + Cross-Review R2) cross-family plan dual-review via MCP."""
    unknown = sorted(str(k) for k in args.keys() if k not in _REVIEW_PLAN_KEYS)
    if unknown:
        raise PlanCrossReviewEngineError("unknown_mcp_argument", ",".join(unknown))
    req_priors = args.get("require_external_priors", True)
    if not isinstance(req_priors, bool):
        raise PlanCrossReviewEngineError("invalid_require_external_priors")
    refresh = args.get("refresh_stale", False)
    if not isinstance(refresh, bool):
        raise PlanCrossReviewEngineError("invalid_refresh_stale")
    raw_mode = args.get("cross_review_mode")
    mode = raw_mode.strip() if isinstance(raw_mode, str) and raw_mode.strip() else None
    raw_scope = args.get("review_scope")
    review_scope = raw_scope.strip() if isinstance(raw_scope, str) and raw_scope.strip() else "major"
    root = Path(project_root).resolve()
    rec_out = None
    if args.get("receipt_output") is not None:
        if not isinstance(args["receipt_output"], str) or not args["receipt_output"].strip():
            raise PlanCrossReviewEngineError("invalid_receipt_path")
        raw_rec = Path(args["receipt_output"].strip())
        rec_out = raw_rec if raw_rec.is_absolute() else (root / raw_rec)
    with strict_silence_stdout_and_fd1():
        return run_automated_plan_cross_review(
            root,
            author_family=args.get("author_family"),
            plan_markdown=args.get("plan_markdown"),
            plan_file=args.get("plan_file"),
            plan_id=args.get("plan_id"),
            base_commit=args.get("base_commit"),
            goal_digest=args.get("goal_digest"),
            acceptance_criteria=args.get("acceptance_criteria"),
            non_goals=args.get("non_goals"),
            write_set=args.get("write_set"),
            external_priors=args.get("external_priors"),
            require_external_priors=req_priors,
            cross_review_mode=mode,
            review_scope=review_scope,
            core_gate_files=CORE_GATE_FILES,
            supersedes=args.get("supersedes"),
            audit_roles=args.get("audit_roles"),
            probe_budget=args.get("probe_budget"),
            refresh_stale=refresh,
            receipt_output=rec_out,
            global_config_path=global_path,
            project_config_path=project_path,
        )
