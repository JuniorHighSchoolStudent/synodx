"""Layer 2: external-prior grounding checks, Prefix-Cache prompts, and reply parsers for plan review."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence

from synodx.policy.plan_review.plan_review_convergence import format_supersedes_convergence_section
from synodx.policy.plan_review.plan_review_policy_primitives import (
    VALID_ADVISORY_VERDICTS,
    VALID_SEVERITIES,
    VALID_STANCES,
    VALID_VERDICTS,
    PlanCrossReviewPolicyError,
    compute_shared_prefix_sha256,
    normalize_finding,
    verify_r1_r2_prefix_byte_identity,
)

AUTOMATED_PLAN_REVIEW_RECEIPT_SCHEMA = "automated-plan-cross-review-receipt/1"
REQUIRED_ARCHITECTURE_PRIOR_SOURCES = ("community", "openai", "google", "anthropic", "deepseek")
_PRIOR_ALIASES: dict[str, tuple[str, ...]] = {
    "community": ("community", "社区", "open-source", "opensource", "开源", "aaif", "工程实践"),
    "openai": ("openai", "codex", "agents sdk", "gpt"),
    "google": ("google", "gemini", "adk", "antigravity", "vertex"),
    "anthropic": ("anthropic", "claude"),
    "deepseek": ("deepseek",),
}
_THINK_BLOCK_RE = re.compile(r"<think\b[^>]*>.*?</think>", re.IGNORECASE | re.DOTALL)
_STRAY_THINK_TAG_RE = re.compile(r"</?think\b", re.IGNORECASE)
_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.IGNORECASE | re.DOTALL)
_PRIOR_CUE_RE = re.compile(
    r"(?:doc|docs|spec|guide|prior|practice|pattern|sdk|protocol|mcp|rfc|reference|grounding|n/a"
    r"|标准|文档|规范|实践|先验|对标|参考|指南|官方|技术)",
    re.IGNORECASE,
)
_VERDICT_ALIASES = {
    "PASS": "PASS", "APPROVED": "PASS", "APPROVE": "PASS", "SUPPORT": "PASS",
    "CHANGES_REQUESTED": "CHANGES_REQUESTED", "CHANGE_REQUESTED": "CHANGES_REQUESTED",
    "BLOCK": "CHANGES_REQUESTED", "BLOCKED": "CHANGES_REQUESTED",
    "REJECT": "CHANGES_REQUESTED", "REJECTED": "CHANGES_REQUESTED",
    "CONCERNS": "CHANGES_REQUESTED", "HOLD": "HOLD",
}
_ADVISORY_VERDICT_ALIASES = {
    "CLEAR": "CLEAR", "PASS": "CLEAR", "APPROVED": "CLEAR", "SUPPORT": "CLEAR",
    "CONCERNS": "CONCERNS", "CHANGES_REQUESTED": "CONCERNS", "BLOCK": "CONCERNS", "HOLD": "CONCERNS",
}
_SEVERITY_ALIASES = {
    "blocker": "Blocker", "critical": "Blocker",
    "high": "Major", "major": "Major",
    "medium": "Minor", "minor": "Minor", "low": "Minor", "nit": "Minor",
}


def _canonical_prior_source(raw_key: object) -> str | None:
    if not isinstance(raw_key, str) or not raw_key.strip():
        return None
    lowered = raw_key.strip().lower()
    if lowered in _PRIOR_ALIASES:
        return lowered
    for source, tokens in _PRIOR_ALIASES.items():
        if any(tok in lowered for tok in tokens):
            return source
    return None


def _extract_structured_priors(external_priors: object) -> dict[str, str]:
    entries: dict[str, str] = {}
    if external_priors is None:
        return entries
    if isinstance(external_priors, Mapping):
        for raw_key, raw_val in external_priors.items():
            src = _canonical_prior_source(raw_key)
            text = str(raw_val).strip() if isinstance(raw_val, str) else ""
            if src is not None and len(text) >= 12:
                entries[src] = text
        return entries
    if isinstance(external_priors, Sequence) and not isinstance(external_priors, (str, bytes)):
        for item in external_priors:
            if not isinstance(item, Mapping):
                continue
            src = _canonical_prior_source(item.get("source") or item.get("vendor") or item.get("name"))
            summary = item.get("takeaway") or item.get("summary") or item.get("reference") or item.get("notes")
            if src is not None and isinstance(summary, str) and len(summary.strip()) >= 12:
                entries[src] = summary.strip()
        return entries
    raise PlanCrossReviewPolicyError("invalid_external_priors")


def _line_explicit_prior_head(lowered: str) -> str | None:
    stripped = lowered.lstrip("-*0123456789.| \t").lstrip("*_`[")
    for source in REQUIRED_ARCHITECTURE_PRIOR_SOURCES:
        after = stripped[len(source):] if stripped.startswith(source) else ""
        if stripped.startswith(source) and after[:1] in (":", "：", "*", "`", "]", "|", " ", "-", "("):
            return source
    if stripped.startswith("社区") and stripped[2:3] in (":", "：", "*", "`", "]", "|", " ", "-", "(", "最", "实", "工"):
        return "community"
    return None


def _extract_markdown_priors(plan_markdown: str, existing: Mapping[str, str]) -> dict[str, str]:
    merged = dict(existing)
    lines = [line.strip() for line in (plan_markdown or "").splitlines() if len(line.strip()) >= 16]
    used_indices: set[int] = set()
    for idx, line in enumerate(lines):
        head_src = _line_explicit_prior_head(line.lower())
        if head_src is not None and head_src not in merged and (":" in line or "：" in line or "|" in line or _PRIOR_CUE_RE.search(line)):
            merged[head_src] = line[:280]
            used_indices.add(idx)
    for source, tokens in _PRIOR_ALIASES.items():
        if source in merged:
            continue
        for idx, line in enumerate(lines):
            if idx in used_indices:
                continue
            lowered = line.lower()
            if _line_explicit_prior_head(lowered) not in (None, source) or not _PRIOR_CUE_RE.search(line):
                continue
            if any(tok in lowered for tok in tokens):
                merged[source] = line[:280]
                used_indices.add(idx)
                break
    return merged


def validate_architecture_external_priors(
    plan_markdown: str,
    external_priors: object = None,
    *,
    require_external_priors: bool = True,
) -> dict:
    """Verify architecture discussion grounds against community + OpenAI/Google/Anthropic/DeepSeek docs."""
    if not isinstance(plan_markdown, str) or not plan_markdown.strip():
        raise PlanCrossReviewPolicyError("empty_plan_markdown")
    entries = _extract_markdown_priors(plan_markdown, _extract_structured_priors(external_priors))
    covered = [src for src in REQUIRED_ARCHITECTURE_PRIOR_SOURCES if src in entries]
    missing = [src for src in REQUIRED_ARCHITECTURE_PRIOR_SOURCES if src not in entries]
    if require_external_priors and missing:
        raise PlanCrossReviewPolicyError(
            "missing_architecture_external_priors",
            "Architecture plan must reference latest practices and technical docs for: "
            + ", ".join(missing),
        )
    return {
        "verified": not missing,
        "required": bool(require_external_priors),
        "covered_sources": covered,
        "missing_sources": missing,
        "entries": {src: entries[src] for src in covered},
    }


def build_plan_review_shared_prefix(
    *, project_id: str, plan_id: str, plan_sha256: str, base_commit: str,
    goal_digest: str, acceptance_criteria: Sequence[str], write_set: Sequence[str] | None,
    external_priors: Mapping[str, str], plan_markdown: str,
    prior_convergence_context: Mapping | None = None,
) -> str:
    """Build static Prefix-Cache friendly prompt header shared across R1 and R2."""
    ws_text = ", ".join(write_set) if write_set else "(architecture/discussion stage — write_set open or doc-scoped)"
    criteria_lines = "\n".join(f"- {item}" for item in acceptance_criteria)
    prior_lines = "\n".join(
        f"- **{src}**: {external_priors.get(src, '(not provided)')}" for src in REQUIRED_ARCHITECTURE_PRIOR_SOURCES
    )
    conv_section = format_supersedes_convergence_section(
        dict(prior_convergence_context) if isinstance(prior_convergence_context, Mapping) else None
    )
    return (
        f"# SynodX Cross-Family Architecture Plan Review (Read-Only)\n\n"
        f"- Project: `{project_id}`\n- Plan ID: `{plan_id}`\n- Plan SHA-256: `{plan_sha256}`\n"
        f"- Base Commit: `{base_commit}`\n- Goal Digest: {goal_digest}\n- Declared Write-Set: {ws_text}\n\n"
        f"## Acceptance Criteria\n{criteria_lines}\n\n"
        f"## External Prior & Official Technical Doc Grounding\n{prior_lines}\n\n"
        f"## Mandatory Audit Rubric\n"
        f"1. **Architecture & Invariants**: SOLID, SSOT, layer dependency direction, lock ordering, and fail-closed safety.\n"
        f"2. **External Prior Alignment**: Verify alignment with latest community practices and official OpenAI, Google, Anthropic, and DeepSeek technical specifications; flag closed-door anti-patterns.\n"
        f"3. **Failure Modes & Recovery**: Concurrency races, crash recovery, rollback boundaries, and permission/sandbox isolation.\n"
        f"4. **Feature-Scoped Severity**: Mark `Blocker` or `Major` ONLY for real production, contract, data-integrity, security, or governance defects; classify out-of-scope wishes as `Minor`.\n"
        f"5. **Three-Principles Alignment**: Verify `thin_hard_kernel` (hard invariants only, zero business/IDE/brand coupling), `pluggable_soft_plugins` (clean disabled state and draining lifecycle), and `intra_task_freedom` (no milestone gate blocking daily single-WP slices).\n\n"
        f"{conv_section}## Frozen Plan Candidate\n\n{plan_markdown.strip()}\n"
    )


def build_plan_r1_blind_prompt(
    shared_prefix: str, *, seat: str, is_advisory: bool = False,
    review_depth: str = "deep", single_reviewer: bool = False,
) -> str:
    """Append Round 1 independent blind-review instructions to the shared static prefix."""
    verdict_choices = '"CLEAR" | "CONCERNS"' if is_advisory else '"PASS" | "CHANGES_REQUESTED" | "HOLD"'
    pass_label = '"CLEAR"' if is_advisory else '"PASS"'
    if is_advisory:
        role_note = f"You occupy 0-vote advisory seat `{seat}`. Provide supplementary blind observations only."
    elif single_reviewer and review_depth == "lightweight":
        role_note = f"You occupy sole formal cross-family reviewer seat `{seat}` in L1 lightweight single-pass review. Focus on correctness, write-set scope safety, and blocking regressions."
    elif single_reviewer:
        role_note = f"You occupy sole formal cross-family deep reviewer seat `{seat}` in L2 milestone single-pass review. Audit cross-module contracts, failure modes, rollback boundaries, and verification coverage thoroughly."
    else:
        role_note = f"You occupy formal cross-family flagship seat `{seat}` in Round 1 Blind Review (isolated from sibling seats)."
    return (
        f"{shared_prefix}\n---\n\n"
        f"## Round 1 Blind Review Task (`{seat}`)\n"
        f"{role_note}\n"
        f"Do NOT modify any repository files. Respond with ONLY a single valid JSON object (no surrounding prose):\n"
        f"```json\n"
        f"{{\n"
        f'  "verdict": {verdict_choices},\n'
        f'  "summary": "Concise overall technical judgement",\n'
        f'  "findings": [\n'
        f"    {{\n"
        f'      "finding_id": "{seat}-R1-1",\n'
        f'      "severity": "Blocker | Major | Minor",\n'
        f'      "category": "architecture | external_priors | concurrency | security | verification",\n'
        f'      "claim": "Specific technical defect",\n'
        f'      "evidence": "Concrete section/path/contract evidence",\n'
        f'      "suggested_fix": "Actionable minimal remediation"\n'
        f"    }}\n"
        f"  ]\n"
        f"}}\n"
        f"```\n"
        f"If there are no blocking or major issues, set `verdict` to {pass_label} and `findings` to `[]` (or `Minor` items only).\n"
    )


def build_plan_r2_cross_prompt(
    shared_prefix: str,
    *,
    seat: str,
    r1_bundle_sha256: str,
    own_r1: Mapping,
    peer_r1_submissions: Sequence[Mapping],
) -> str:
    """Append Round 2 unsealed cross-examination instructions to the shared static prefix."""
    own_json = json.dumps(
        {"seat": seat, "verdict": own_r1.get("verdict"), "findings": own_r1.get("findings") or []},
        ensure_ascii=False, indent=2,
    )
    peers_json = json.dumps(
        [
            {
                "seat": item.get("seat"),
                "origin_family": item.get("origin_family"),
                "verdict": item.get("verdict"),
                "findings": item.get("findings") or [],
            }
            for item in peer_r1_submissions
        ],
        ensure_ascii=False, indent=2,
    )
    return (
        f"{shared_prefix}\n---\n\n"
        f"## Round 2 Cross-Review & Convergence Task (`{seat}`)\n"
        f"- Sealed R1 Bundle SHA-256: `{r1_bundle_sha256}`\n\n"
        f"### Your Round 1 Submission\n```json\n{own_json}\n```\n\n"
        f"### Unsealed Peer Round 1 Submissions (Cross-Examine ONLY Peer Findings)\n"
        f"```json\n{peers_json}\n```\n\n"
        f"Evaluate peer findings objectively (`endorse`, `challenge`, or `supplement` — NEVER cross-examine your own `{seat}` finding IDs). "
        f"If peer context shows one of your own R1 findings is non-blocking or already addressed by the frozen plan, list its ID in `retracted_finding_ids`.\n"
        f"Respond with ONLY a single valid JSON object:\n"
        f"```json\n"
        f"{{\n"
        f'  "verdict": "PASS" | "CHANGES_REQUESTED" | "HOLD",\n'
        f'  "summary": "Round 2 convergence judgement",\n'
        f'  "cross_examinations": [\n'
        f'    {{"finding_ref": "<PEER_FINDING_ID>", "stance": "endorse | challenge | supplement", "rationale": "Technical reason"}}\n'
        f"  ],\n"
        f'  "retracted_finding_ids": [],\n'
        f'  "new_findings": []\n'
        f"}}\n"
        f"```\n"
    )


def strip_raw_think_blocks(raw_text: str) -> str:
    """Strip closed `<think>` blocks and reject unclosed or stray think tags (fail-closed)."""
    cleaned = _THINK_BLOCK_RE.sub("", raw_text or "")
    if _STRAY_THINK_TAG_RE.search(cleaned):
        raise PlanCrossReviewPolicyError("invalid_plan_review_model_output", "unclosed <think> tag in reviewer reply")
    return cleaned.strip()


def _extract_first_json_object(text: str) -> dict:
    verdict_objs: list[dict] = []
    fallback_objs: list[dict] = []
    decoder = json.JSONDecoder()
    pos = 0
    while pos < len(text):
        brace = text.find("{", pos)
        if brace < 0:
            break
        try:
            obj, end = decoder.raw_decode(text, brace)
        except json.JSONDecodeError:
            pos = brace + 1
            continue
        pos = end
        if isinstance(obj, dict):
            (verdict_objs if "verdict" in obj else fallback_objs).append(obj)
    chosen = verdict_objs or fallback_objs
    if not chosen:
        raise PlanCrossReviewPolicyError("invalid_plan_review_model_output", "no valid JSON object in reviewer reply")
    if len(verdict_objs) > 1:
        distinct = {str(item.get("verdict") or "").strip().upper() for item in verdict_objs}
        if len(distinct) > 1:
            raise PlanCrossReviewPolicyError("invalid_plan_review_model_output", "conflicting JSON verdict objects in reply")
    return chosen[-1]


def _coerce_findings(raw_list: object, *, prefix: str) -> list[dict]:
    if raw_list is None:
        return []
    if not isinstance(raw_list, list):
        raise PlanCrossReviewPolicyError("invalid_plan_review_model_output", "findings must be a JSON array")
    normalized: list[dict] = []
    seen: set[str] = set()
    for idx, item in enumerate(raw_list, start=1):
        if not isinstance(item, Mapping):
            raise PlanCrossReviewPolicyError("invalid_plan_review_model_output", "finding item must be an object")
        raw_id = str(item.get("finding_id") or item.get("id") or f"{prefix}-{idx}").strip()
        fid = raw_id if raw_id.startswith(f"{prefix}-") or raw_id.startswith(prefix.split("-")[0]) else f"{prefix}-{raw_id}"
        if fid in seen:
            fid = f"{prefix}-{idx}"
        seen.add(fid)
        sev_raw = str(item.get("severity") or "Minor").strip()
        sev = sev_raw if sev_raw in VALID_SEVERITIES else _SEVERITY_ALIASES.get(sev_raw.lower(), "Major")
        candidate = {
            "finding_id": fid,
            "severity": sev,
            "category": str(item.get("category") or "architecture").strip() or "architecture",
            "claim": str(item.get("claim") or item.get("summary") or item.get("description") or "").strip(),
            "evidence": str(item.get("evidence") or item.get("evidence_refs") or "plan candidate").strip() or "plan candidate",
            "suggested_fix": str(item.get("suggested_fix") or item.get("remediation") or item.get("fix") or "revise plan section").strip() or "revise plan section",
        }
        normalized.append(normalize_finding(candidate))
    return normalized


def parse_plan_r1_reply(raw_text: str, *, seat: str, is_advisory: bool = False) -> dict:
    """Parse and validate a Round 1 blind-review model response (fail-closed)."""
    cleaned = strip_raw_think_blocks(raw_text)
    payload = _extract_first_json_object(cleaned)
    raw_verdict = str(payload.get("verdict") or "").strip().upper()
    table = _ADVISORY_VERDICT_ALIASES if is_advisory else _VERDICT_ALIASES
    valid_set = VALID_ADVISORY_VERDICTS if is_advisory else VALID_VERDICTS
    verdict = table.get(raw_verdict)
    if verdict not in valid_set:
        raise PlanCrossReviewPolicyError("invalid_plan_review_model_output", f"invalid R1 verdict: {raw_verdict!r}")
    findings = _coerce_findings(payload.get("findings"), prefix=f"{seat}-R1")
    if not is_advisory and verdict == "PASS" and any(f["severity"] in ("Blocker", "Major") for f in findings):
        verdict = "CHANGES_REQUESTED"
    summary = str(payload.get("summary") or "").strip()
    return {"verdict": verdict, "summary": summary, "findings": findings}


def parse_plan_r2_reply(
    raw_text: str,
    *,
    seat: str,
    peer_finding_ids: Sequence[str],
    own_finding_ids: Sequence[str] = (),
) -> dict:
    """Parse and validate a Round 2 cross-review model response (fail-closed)."""
    cleaned = strip_raw_think_blocks(raw_text)
    payload = _extract_first_json_object(cleaned)
    raw_verdict = str(payload.get("verdict") or "").strip().upper()
    verdict = _VERDICT_ALIASES.get(raw_verdict)
    if verdict not in VALID_VERDICTS:
        raise PlanCrossReviewPolicyError("invalid_plan_review_model_output", f"invalid R2 verdict: {raw_verdict!r}")
    peer_set = {str(fid).strip() for fid in peer_finding_ids if str(fid).strip()}
    own_set = {str(fid).strip() for fid in own_finding_ids if str(fid).strip()}
    raw_cross = payload.get("cross_examinations") or []
    if not isinstance(raw_cross, list):
        raise PlanCrossReviewPolicyError("invalid_plan_review_model_output", "cross_examinations must be a list")
    cross: list[dict] = []
    for item in raw_cross:
        if not isinstance(item, Mapping):
            continue
        ref = str(item.get("finding_ref") or "").strip()
        stance = str(item.get("stance") or "").strip().lower()
        rationale = str(item.get("rationale") or "").strip()
        if not ref or ref in own_set or ref not in peer_set or stance not in VALID_STANCES or not rationale:
            continue
        cross.append({"finding_ref": ref, "stance": stance, "rationale": rationale})
    raw_retracted = payload.get("retracted_finding_ids") or []
    retracted = [
        str(fid).strip()
        for fid in (raw_retracted if isinstance(raw_retracted, list) else ())
        if isinstance(fid, str) and fid.strip() in own_set
    ]
    new_findings = _coerce_findings(payload.get("new_findings"), prefix=f"{seat}-R2")
    if verdict == "PASS" and any(f["severity"] in ("Blocker", "Major") for f in new_findings):
        verdict = "CHANGES_REQUESTED"
    return {
        "verdict": verdict,
        "summary": str(payload.get("summary") or "").strip(),
        "cross_examinations": cross,
        "retracted_finding_ids": retracted,
        "new_findings": new_findings,
    }
