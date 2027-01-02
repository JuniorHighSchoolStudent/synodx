"""Layer 5: Trace invariant auditor (ZERO L6 imports; accepts injected L6 viewer_projector_fn)."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from synodx.policy.trace.trace_arch_invariants import evaluate_all_invariants
from synodx.telemetry.trace.trace_normalizer import normalize_trace_dict, normalize_trace_path


def audit_trace(
    source: Mapping[str, Any] | Path | str,
    *,
    required_invariants: Sequence[str] | None = None,
    viewer_outputs: Mapping[str, Any] | None = None,
    viewer_projector_fn: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
    raw_viewer_source: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Normalize a trace input and run all 22 deterministic architecture invariants.

    L5 never imports L6 viewer redaction modules directly. Callers in L6 inject
    ``viewer_projector_fn`` or pre-serialized ``viewer_outputs``; if omitted on a
    trace that requires viewer auditing, ``INV-17`` honestly returns ``INDETERMINATE``.
    """
    normalized = normalize_trace_dict(source) if isinstance(source, Mapping) else normalize_trace_path(source)
    resolved_viewer = viewer_outputs
    if resolved_viewer is None and callable(viewer_projector_fn) and raw_viewer_source is not None:
        resolved_viewer = dict(viewer_projector_fn(raw_viewer_source))
    return evaluate_all_invariants(
        normalized,
        required_invariants=required_invariants,
        viewer_outputs=resolved_viewer,
    )
