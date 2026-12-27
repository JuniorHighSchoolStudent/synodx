"""Parallel wave dispatcher with thread-isolated occupancy and launch guards."""

from __future__ import annotations

from .dispatch_seats import _ACTIVE_CLAIM_CTX, apply_occupancy
from .interfaces.dispatch_wave_policy import (
    _PreparedWavePolicy,
    _build_prepared_wave_policy,
    _candidates_digest,
    _cooldown_pair_keys,
    _effective_policy_digest,
    _executors_digest,
    _filter_cooled_candidates,
    _strip_engine_owned_kwargs,
    _validate_prepared_policy_snapshot,
    prepare_dispatch_wave,
)
from .interfaces.dispatch_wave_validation import (
    WaveConfigDrift,
    _REQUIRED_ARG_ATTRS,
    _REQUIRED_STAGE_FIELDS,
    _WAVE_LOCK_ATTR,
    _WaveLockGuard,
    _atomic_write_new_json,
    _git_head_commit,
    _is_epoch_seconds,
    _is_full_commit,
    _resolve_wave_stage_write_set,
    _sha256_file,
    _sha256_text,
    _validate_task_and_policy,
    _validate_wave_inputs,
    guard_launch,
    wave_lock,
)
from .interfaces.dispatch_wave_worker import (
    _av_verification_ok,
    _can_release,
    _is_trusted_unstarted_claim_mismatch,
    _receipt_matches_claim,
    _run_dispatch_wave_locked,
    _run_stage_worker,
    run_dispatch_wave,
)

__all__ = [
    "WaveConfigDrift",
    "apply_occupancy",
    "guard_launch",
    "prepare_dispatch_wave",
    "run_dispatch_wave",
    "wave_lock",
]
