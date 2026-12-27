"""Pure, deterministic task-complexity classification and escalation planning.

The classifier is brand-neutral: it maps prompt signals onto abstract exec
roles and escalation chains. No model, runtime, or backend pool identity is
hardcoded here. Unknown or malformed declarations fail closed with a coded
error rather than being silently downgraded.
"""

from __future__ import annotations

import re

COMPLEXITY_LEVELS = ("simple", "medium", "complex")
COMPLEXITY_TO_ROLE = {"simple": "EXEC-E3", "medium": "EXEC-E2", "complex": "EXEC-E1"}
ESCALATION_CHAINS = {
    "EXEC-E3": ("EXEC-E3", "EXEC-E2", "EXEC-E1"),
    "EXEC-E2": ("EXEC-E2", "EXEC-E1"),
    "EXEC-E1": ("EXEC-E1",),
}

_COMPLEX_SIGNALS = (
    "architecture redesign",
    "protocol migration",
    "multi-module refactor",
    "distributed consensus",
    "concurrency deadlock",
    "wal recovery",
    "security audit",
    "架构重构",
    "协议迁移",
    "跨模块重构",
    "并发死锁",
)
_MEDIUM_SIGNALS = (
    "api route",
    "dashboard ui",
    "integration test",
    "state machine",
    "migration",
    "接口集成",
    "状态机",
    "端到端",
)
_HEADING_RE = re.compile(r"^\s*#{1,6}\s+")
_WRITE_SET_HEADING_RE = re.compile(
    r"^\s*#{1,6}\s+(?:Allowed Write Set|Exclusive Write Set|独占写集)"
    r"(?:\s*[\(（][^\)）\n]*[\)）])?\s*#*\s*$",
    re.IGNORECASE,
)
_BULLET_RE = re.compile(r"^\s*[-*+]\s+(.*)$")
_BACKTICK_RE = re.compile(r"`([^`]+)`")
_NOTE_RE = re.compile(r"\([^)]*\)")
_DECLARED_COMPLEXITY_RE = re.compile(
    r"^\s*complexity\s*:\s*[\"']?([A-Za-z]+)[\"']?\s*$", re.IGNORECASE
)


class ComplexityRoutingError(ValueError):
    """Raised for invalid complexity inputs; ``code`` is the stable machine key."""

    def __init__(self, code: str, message: str = ""):
        self.code = code
        super().__init__(message or code)


def _clean_path_candidate(raw: str) -> str | None:
    """Strip parenthetical notes and quotes, returning the first path token."""
    if not isinstance(raw, str):
        return None
    text = _NOTE_RE.sub(" ", raw).strip()
    if not text:
        return None
    token = text.split()[0].strip("`")
    return token or None


def parse_allowed_write_set_paths(prompt_text: str) -> list[str]:
    """Collect unique file paths from every ``Allowed Write Set`` section.

    A section runs from its heading until the next heading of any level.
    Backticked paths and plain bullet paths are both accepted; parenthetical
    notes such as ``(new file)`` are ignored.
    """
    if not prompt_text:
        return []
    paths: list[str] = []
    in_section = False
    for line in prompt_text.splitlines():
        if _WRITE_SET_HEADING_RE.match(line):
            in_section = True
            continue
        if _HEADING_RE.match(line):
            in_section = False
            continue
        if not in_section:
            continue
        candidates = _BACKTICK_RE.findall(line)
        if not candidates:
            bullet = _BULLET_RE.match(line)
            candidates = [bullet.group(1)] if bullet else []
        for candidate in candidates:
            path = _clean_path_candidate(candidate)
            if path and path not in paths:
                paths.append(path)
    return paths


def parse_declared_complexity(prompt_text: str) -> str | None:
    """Return a whole-line ``complexity: <level>`` declaration, if valid."""
    if not prompt_text:
        return None
    for line in prompt_text.splitlines():
        match = _DECLARED_COMPLEXITY_RE.match(line)
        if match and match.group(1).lower() in COMPLEXITY_LEVELS:
            return match.group(1).lower()
    return None


def _collect_metrics(prompt_text, allowed_write_set) -> dict:
    """Build the shared metrics block used by every classification source."""
    text = prompt_text or ""
    write_paths = (
        list(allowed_write_set)
        if allowed_write_set is not None
        else parse_allowed_write_set_paths(text)
    )
    lowered = text.lower()
    return {
        "prompt_chars": len(text),
        "write_set_count": len(write_paths),
        "complex_signals": [s for s in _COMPLEX_SIGNALS if s.lower() in lowered],
        "medium_signals": [s for s in _MEDIUM_SIGNALS if s.lower() in lowered],
    }


def _trellis_spec_signal(trellis_spec_count) -> bool:
    return (
        isinstance(trellis_spec_count, int)
        and not isinstance(trellis_spec_count, bool)
        and trellis_spec_count >= 5
    )


def _heuristic_level(
    metrics: dict, trellis_spec_count: int = 0
) -> tuple[str, str, list[str]]:
    """Apply the deterministic signal/threshold rules with complex priority."""
    count = metrics["write_set_count"]
    chars = metrics["prompt_chars"]
    complex_hits = metrics["complex_signals"]
    medium_hits = metrics["medium_signals"]
    reasons: list[str] = []
    is_complex = count >= 6 or chars >= 6000 or bool(complex_hits)
    is_medium = False
    if is_complex:
        if count >= 6:
            reasons.append(f"write set has {count} paths (>= 6)")
        if chars >= 6000:
            reasons.append(f"prompt has {chars} chars (>= 6000)")
        reasons.extend(f"complex signal: {s}" for s in complex_hits)
    else:
        is_medium = 3 <= count <= 5 or 2200 <= chars < 6000 or len(medium_hits) >= 2
        if is_medium:
            if 3 <= count <= 5:
                reasons.append(f"write set has {count} paths (3-5)")
            if 2200 <= chars < 6000:
                reasons.append(f"prompt has {chars} chars (2200-5999)")
            reasons.extend(f"medium signal: {s}" for s in medium_hits)
        else:
            reasons.append(f"default simple: {count} write paths, {chars} prompt chars")
            if _trellis_spec_signal(trellis_spec_count):
                is_medium = True
                reasons.append(f"trellis spec count {trellis_spec_count} (>= 5)")
    level = "complex" if is_complex else "medium" if is_medium else "simple"
    return level, "heuristic", reasons


def _decide_level(
    prompt_text, metrics: dict, explicit_complexity, trellis_spec_count: int = 0
) -> tuple[str, str, list[str]]:
    """Resolve the strict priority: explicit, then declaration, then heuristic."""
    if explicit_complexity is not None and explicit_complexity != "auto":
        if explicit_complexity not in COMPLEXITY_LEVELS:
            raise ComplexityRoutingError("invalid_complexity")
        return (
            explicit_complexity,
            "explicit",
            [f"explicit complexity override: {explicit_complexity}"],
        )
    declared = parse_declared_complexity(prompt_text)
    if declared is not None:
        return declared, "prompt_declaration", [f"prompt declares complexity: {declared}"]
    return _heuristic_level(metrics, trellis_spec_count)


def classify_task_complexity(
    prompt_text: str,
    *,
    allowed_write_set: list[str] | tuple[str, ...] | None = None,
    explicit_complexity: str | None = None,
    trellis_spec_count: int = 0,
) -> dict:
    """Classify a prompt into an exec role and an escalation chain."""
    metrics = _collect_metrics(prompt_text, allowed_write_set)
    level, source, reasons = _decide_level(
        prompt_text, metrics, explicit_complexity, trellis_spec_count
    )
    role = COMPLEXITY_TO_ROLE[level]
    return {
        "complexity": level,
        "recommended_exec_role": role,
        "escalation_chain": list(ESCALATION_CHAINS[role]),
        "source": source,
        "reasons": reasons,
        "metrics": metrics,
    }


def next_escalation_role(
    current_role: str, chain: list[str] | tuple[str, ...] | None = None
) -> str | None:
    """Return the successor role in ``chain``, or None at the top/outside it."""
    roles = tuple(chain) if chain is not None else ESCALATION_CHAINS.get(current_role, ())
    if current_role not in roles:
        return None
    index = roles.index(current_role)
    return roles[index + 1] if index + 1 < len(roles) else None


def resolve_exec_role_plan(
    exec_roles_arg: str,
    prompt_text: str,
    *,
    explicit_complexity: str | None = None,
    auto_escalate: bool | None = None,
    allowed_write_set=None,
    trellis_spec_count: int = 0,
) -> dict:
    """Turn a CLI ``--exec-roles`` value into an initial role and escalation chain."""
    if exec_roles_arg.strip().lower() == "auto":
        info = classify_task_complexity(
            prompt_text,
            allowed_write_set=allowed_write_set,
            explicit_complexity=explicit_complexity,
            trellis_spec_count=trellis_spec_count,
        )
        escalate_enabled = True if auto_escalate is None else bool(auto_escalate)
        role = info["recommended_exec_role"]
        chain = info["escalation_chain"] if escalate_enabled else [role]
        return {
            "mode": "auto",
            "initial_roles": [role],
            "escalation_chain": chain,
            "auto_escalate": escalate_enabled,
            "classification": info,
        }

    roles = [role.strip() for role in exec_roles_arg.split(",") if role.strip()]
    escalate_enabled = bool(auto_escalate)
    if escalate_enabled and len(roles) == 1 and roles[0] in ESCALATION_CHAINS:
        chain = list(ESCALATION_CHAINS[roles[0]])
    else:
        chain = list(roles)
    return {
        "mode": "explicit",
        "initial_roles": list(roles),
        "escalation_chain": chain,
        "auto_escalate": escalate_enabled,
        "classification": None,
    }
