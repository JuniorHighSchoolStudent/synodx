"""Layer 1 deterministic recorded-trace replay RuntimeAdapter stub (zero LLM / zero network).

Replays frozen step outcomes strictly in order against ``(step_id, role_slot,
pool, model, attempt_epoch, expected_input_sha256)`` and enforces ``assert_complete()``
so unconsumed, out-of-order, or unexpected Harness dispatches fail closed.
"""

from __future__ import annotations

import copy
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from synodx.runtime.io_primitives import sha256_text
from synodx.runtime.usage_vocab import TOKEN_USAGE_KEYS


class TraceReplayDriftError(RuntimeError):
    """Raised when the Harness invocation trajectory diverges from the scripted trace."""

    def __init__(self, code: str, message: str = "", *, step_id: str | None = None) -> None:
        super().__init__(message or code)
        self.code = code
        self.step_id = step_id


def _normalize_usage(raw: object) -> dict:
    src = raw if isinstance(raw, Mapping) else {}
    out: dict[str, int] = {}
    for key in TOKEN_USAGE_KEYS:
        val = src.get(key)
        out[key] = int(val) if (type(val) is int and val >= 0) else 0
    if out["total_tokens"] == 0:
        out["total_tokens"] = out["input_tokens"] + out["output_tokens"] + out["reasoning_tokens"]
    return out


def _apply_confined_mutations(workspace_root: Path, mutations: Sequence[Mapping]) -> list[str]:
    root = workspace_root.resolve()
    touched: list[str] = []
    for item in mutations:
        op = str(item.get("op") or "")
        rel = str(item.get("path") or "").strip().replace("\\", "/")
        if not rel or rel.startswith("/") or ":" in rel or ".." in rel.split("/"):
            raise TraceReplayDriftError("unsafe_mutation_path", rel)
        target = (root / rel).resolve()
        if target == root or not target.is_relative_to(root):
            raise TraceReplayDriftError("mutation_escapes_sandbox", rel)
        if op == "write_utf8":
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(str(item.get("content") or ""), encoding="utf-8")
            touched.append(rel)
        elif op == "delete_rel":
            if target.is_file():
                target.unlink()
            touched.append(rel)
        else:
            raise TraceReplayDriftError("unsupported_mutation_op", op)
    return touched


class RecordedTraceReplayAdapter:
    """Zero-subprocess deterministic stub adapter for Harness functional dry-runs."""

    adapter_id = "recorded_trace_replay_stub/1"

    def __init__(self, scripted_steps: Sequence[Mapping]) -> None:
        self._steps: list[dict] = [copy.deepcopy(dict(s)) for s in scripted_steps]
        self._cursor = 0
        self.consumed_steps: list[dict] = []

    @property
    def remaining_count(self) -> int:
        return max(0, len(self._steps) - self._cursor)

    def honest_capabilities(self) -> dict:
        return {
            "adapter_id": self.adapter_id,
            "deterministic_replay": True,
            "spawns_subprocesses": False,
            "network_access": False,
            "total_scripted_steps": len(self._steps),
        }

    def invoke(
        self,
        *,
        step_id: str,
        role_slot: str,
        pool: str,
        model: str,
        prompt_text: str,
        workspace_root: Path | None = None,
        attempt_epoch: int = 1,
        mutation_applier: Callable[[Sequence[Mapping]], list[str]] | None = None,
    ) -> dict:
        if self._cursor >= len(self._steps):
            raise TraceReplayDriftError(
                "unexpected_extra_invocation",
                f"extra invocation at step={step_id} role={role_slot} pool={pool}:{model}",
                step_id=step_id,
            )
        expected = self._steps[self._cursor]
        exp_tuple = (
            str(expected.get("step_id") or ""),
            str(expected.get("role_slot") or ""),
            str(expected.get("pool") or ""),
            str(expected.get("model") or ""),
            int(expected.get("attempt_epoch", 1)),
        )
        got_tuple = (str(step_id), str(role_slot), str(pool), str(model), int(attempt_epoch))
        if got_tuple != exp_tuple:
            raise TraceReplayDriftError(
                "invocation_trajectory_mismatch",
                f"expected {exp_tuple}, got {got_tuple}",
                step_id=step_id,
            )
        exp_sha = str(expected.get("expected_input_sha256") or "*").strip()
        actual_sha = sha256_text(prompt_text)
        if exp_sha and exp_sha != "*" and actual_sha != exp_sha:
            raise TraceReplayDriftError(
                "invocation_input_digest_mismatch",
                f"step {step_id}: expected sha256 {exp_sha}, got {actual_sha}",
                step_id=step_id,
            )
        mutations = list(expected.get("file_mutations") or ())
        touched: list[str] = []
        if mutations:
            if mutation_applier is not None:
                touched = list(mutation_applier(mutations))
            elif workspace_root is not None:
                touched = _apply_confined_mutations(workspace_root, mutations)
        raw_outcome = copy.deepcopy(dict(expected.get("outcome") or {}))
        raw_outcome.setdefault("ok", raw_outcome.get("exit_code", 0) == 0)
        raw_outcome.setdefault("exit_code", 0 if raw_outcome["ok"] else 1)
        raw_outcome.setdefault("reply_text", "")
        raw_outcome.setdefault("stderr", "")
        raw_outcome.setdefault("duration_ms", 5)
        raw_outcome["token_usage"] = _normalize_usage(raw_outcome.get("token_usage"))
        raw_outcome["touched_paths"] = touched
        self._cursor += 1
        self.consumed_steps.append({
            "step_id": step_id,
            "role_slot": role_slot,
            "pool": pool,
            "model": model,
            "attempt_epoch": attempt_epoch,
            "input_sha256": actual_sha,
            "touched_paths": touched,
        })
        return raw_outcome

    def assert_complete(self) -> None:
        if self._cursor != len(self._steps):
            remaining = [str(s.get("step_id") or "?") for s in self._steps[self._cursor:]]
            raise TraceReplayDriftError(
                "unconsumed_scripted_steps",
                f"{len(remaining)} unconsumed steps remain: {remaining}",
                step_id=remaining[0] if remaining else None,
            )
