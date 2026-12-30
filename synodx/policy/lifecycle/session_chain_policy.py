"""Layer 2: pure ``session-chain/1`` truth table, triple quiescence, and expiry exits.

Stdlib only, zero filesystem/network IO, zero Layer >= 3 imports.
"""

from __future__ import annotations

from collections.abc import Mapping

SESSION_CHAIN_SCHEMA = "session-chain/1"
MAX_CHAIN_WATCH_TIMEOUT_SEC = 300.0
DEFAULT_QUIET_WINDOW_SEC = 5.0

CHAIN_STATES = frozenset({
    "armed",
    "advancing",
    "reconcile_required",
    "advanced",
    "escalation_required",
    "cancelled",
    "expired",
})
TERMINAL_CHAIN_STATES = frozenset({"advanced", "cancelled", "expired"})
HOLD_CHAIN_STATES = frozenset({"advancing", "reconcile_required"})

_ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "armed": frozenset({"advancing", "escalation_required", "cancelled", "expired"}),
    "advancing": frozenset({"advanced", "reconcile_required", "escalation_required", "expired"}),
    "reconcile_required": frozenset({"advanced", "expired", "escalation_required"}),
    "escalation_required": frozenset({"cancelled", "expired"}),
    "advanced": frozenset(),
    "cancelled": frozenset(),
    "expired": frozenset(),
}


class SessionChainPolicyError(ValueError):
    """Fail-closed session chain state/policy error."""

    def __init__(self, code: str, message: str = "", *, status_code: int = 409) -> None:
        self.code = code
        self.status_code = status_code
        super().__init__(message or code)


def validate_chain_transition(current: str, target: str) -> None:
    """Enforce legal ``session-chain/1`` transitions; terminal states never exit."""
    if current not in CHAIN_STATES or target not in CHAIN_STATES:
        raise SessionChainPolicyError("invalid_chain_state", status_code=400)
    if target not in _ALLOWED_TRANSITIONS[current]:
        raise SessionChainPolicyError("invalid_chain_transition", f"{current}->{target}")


def evaluate_triple_quiescence(
    *,
    protocol_terminal: bool,
    host_state: str,
    require_host_idle: bool,
    active_background_tasks: int | None,
    held_write_claims: int,
    fenced_write_claims: int,
    active_attempts: int,
    quiet_elapsed_sec: float,
    quiet_window_sec: float = DEFAULT_QUIET_WINDOW_SEC,
    expected_epoch: int = 0,
    observed_epoch: int = 0,
) -> dict:
    """Evaluate epoch-bound triple quiescence proof (never guesses readiness)."""
    blockers: list[str] = []
    if expected_epoch != observed_epoch:
        blockers.append("quiescence_epoch_drifted")
    normalized_host = str(host_state or "unknown").strip().lower()
    cond1_ok = bool(protocol_terminal or normalized_host == "idle")
    if require_host_idle and normalized_host != "idle":
        cond1_ok = False
        blockers.append(f"host_not_idle:{normalized_host}")
    if not cond1_ok:
        blockers.append("protocol_or_host_not_quiescent")
    bg_blocking = active_background_tasks is not None and active_background_tasks > 0
    if active_background_tasks is None and require_host_idle:
        blockers.append("background_tasks_unknown")
    if bg_blocking:
        blockers.append("background_tasks_active")
    if held_write_claims > 0:
        blockers.append("held_write_claims_active")
    if fenced_write_claims > 0:
        blockers.append("fenced_stop_unproven")
    if active_attempts > 0:
        blockers.append("active_attempts_present")
    cond2_ok = not any(
        b in blockers
        for b in (
            "background_tasks_unknown",
            "background_tasks_active",
            "held_write_claims_active",
            "fenced_stop_unproven",
            "active_attempts_present",
        )
    )
    cond3_ok = float(quiet_elapsed_sec) >= float(quiet_window_sec)
    if not cond3_ok:
        blockers.append("quiet_window_incomplete")
    return {
        "quiescent": not blockers,
        "quiescence_epoch": expected_epoch,
        "host_state": normalized_host,
        "checks": {
            "protocol_or_host_idle": cond1_ok,
            "zero_tasks_and_locks": cond2_ok,
            "stability_window": cond3_ok,
        },
        "blockers": blockers,
    }


def decide_chain_post_expiry_exit(
    *,
    side_effect_committed: bool,
    now_ts: int,
    expires_at: int,
) -> tuple[str, bool]:
    """Return ``(target_state, reconciled_after_expiry)`` for ``advancing``/``reconcile_required``.

    R12 SUP-1-R1-1 contract:
    - Committed side effect ALWAYS replays to ``advanced`` even past ``expires_at``.
    - Uncommitted side effect past ``expires_at`` transitions to terminal ``expired``.
    - Uncommitted side effect before ``expires_at`` stays in ``reconcile_required``.
    """
    if side_effect_committed:
        return "advanced", int(now_ts) >= int(expires_at)
    if int(now_ts) >= int(expires_at):
        return "expired", False
    return "reconcile_required", False


def evaluate_exit_predicates(predicates: list[Mapping], observed: Mapping | None) -> tuple[bool, list[str]]:
    """Verify required stage-exit predicates before arming next continuation hop."""
    if not predicates:
        return True, []
    obs = observed if isinstance(observed, Mapping) else {}
    failed: list[str] = []
    for pred in predicates:
        pid = str(pred.get("id") or "")
        expected = pred.get("expected")
        if pid not in obs or obs.get(pid) != expected:
            failed.append(pid or "unnamed_predicate")
    return not failed, failed
