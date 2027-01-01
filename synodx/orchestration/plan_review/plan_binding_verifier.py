"""Plan-binding verification and receipt/manifest digest helpers (Layer 4)."""

from __future__ import annotations

import hashlib
import json
import os
import sys
import threading
import time
from collections.abc import Mapping
from pathlib import Path

from synodx.policy.plan_review.plan_review_convergence import summarize_prior_unresolved_findings
from synodx.runtime.paths import reject_reparse_chain
from synodx.storage.ledgers.store_plan_cross_review import (
    PlanCrossReviewCorruptError, PlanCrossReviewLockError, load_plan_review_ledger,
)

_PLAN_REVIEW_STDERR_LOCK = threading.Lock()


def _plan_text(value) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _inside_root(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except (OSError, ValueError):
        return False


def _plan_receipt_candidates(root: Path, args) -> tuple[list[Path], bool]:
    explicit = getattr(args, 'plan_approval_receipt', None)
    if explicit is not None:
        candidate = Path(explicit)
        if candidate.is_file() and _inside_root(candidate, root):
            return [candidate], True
        return [], True
    candidates: list[Path] = []
    for attr in ('task_file', 'receipt'):
        raw = getattr(args, attr, None)
        if raw is None:
            continue
        path = Path(raw)
        base = path if path.is_dir() else path.parent
        for directory in (base, base.parent, base.parent.parent):
            candidate = directory / 'plan-approval-receipt.json'
            if (candidate.is_file() and _inside_root(candidate, root)
                    and candidate not in candidates):
                candidates.append(candidate)
    return candidates, False


def _load_approved_receipt(candidate: Path, *, require_digest: bool = True) -> dict | None:
    try:
        reject_reparse_chain(candidate)
        payload = json.loads(candidate.read_text(encoding='utf-8'))
    except (OSError, ValueError, UnicodeError):
        return None
    if not isinstance(payload, Mapping) or payload.get('status') != 'approved':
        return None
    if _plan_text(payload.get('plan_id')) is None:
        return None
    if require_digest and (_plan_text(payload.get('plan_sha256'))
            or _plan_text(payload.get('anchor_digest'))) is None:
        return None
    return dict(payload)


def _resolve_approved_plan_binding(root, args) -> tuple[str | None, str | None]:
    cli_plan_id = _plan_text(getattr(args, 'plan_id', None))
    cli_digest = _plan_text(getattr(args, 'plan_anchor_digest', None))
    candidates, _explicit = _plan_receipt_candidates(Path(root), args)
    receipt = None
    for candidate in candidates:
        receipt = _load_approved_receipt(candidate)
        if receipt is not None:
            break
    if receipt is None:
        return None, None
    plan_id = _plan_text(receipt.get('plan_id'))
    digest = (_plan_text(receipt.get('plan_sha256'))
              or _plan_text(receipt.get('anchor_digest')))
    if plan_id is None or digest is None:
        return None, None
    if cli_plan_id is not None and cli_plan_id != plan_id:
        return None, None
    if cli_digest is not None and cli_digest != digest:
        return None, None
    return plan_id, digest


def _safe_read_bounded_head(
    path: Path, root: Path, *, max_bytes: int,
) -> tuple[bytes, bool] | None:
    """Read a root-local regular file head; report real EOF truncation."""
    try:
        reject_reparse_chain(path)
        target = Path(path).resolve()
        if not target.is_relative_to(Path(root).resolve()):
            return None
        if not target.is_file():
            return None
    except (OSError, ValueError):
        return None
    fd = None
    try:
        fd = os.open(target, os.O_RDONLY)
        truncated = os.fstat(fd).st_size > max_bytes
        with os.fdopen(fd, "rb") as handle:
            fd = None
            return handle.read(max_bytes), truncated
    except (OSError, ValueError):
        return None
    finally:
        if fd is not None:
            os.close(fd)


def _safe_request_subdirs(root: Path) -> list[Path]:
    requests = Path(root) / "coordination" / "requests"
    try:
        root_resolved = Path(root).resolve()
        reject_reparse_chain(requests)
        if not requests.is_dir():
            return []
        if not requests.resolve().is_relative_to(root_resolved):
            return []
        entries = list(requests.iterdir())
    except (OSError, ValueError):
        return []
    safe: list[Path] = []
    for directory in entries:
        try:
            reject_reparse_chain(directory)
            if not directory.is_dir():
                continue
            if not directory.resolve().is_relative_to(root_resolved):
                continue
            safe.append(directory)
        except (OSError, ValueError):
            continue
    return safe


def _ledger_has_plan(directory: Path, plan_id: str) -> bool:
    ledger = directory / "plan-review-ledger.json"
    try:
        reject_reparse_chain(ledger)
        if not ledger.is_file():
            return False
        payload = json.loads(ledger.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        return False
    plans = payload.get("plans") if isinstance(payload, Mapping) else None
    return isinstance(plans, Mapping) and plan_id in plans


def _plan_request_dirs(root: Path, plan_id: str) -> list[Path]:
    matched: list[Path] = []
    for directory in _safe_request_subdirs(root):
        if directory.name == plan_id or plan_id.startswith(directory.name + "-"):
            matched.append(directory)
            continue
        receipt = _load_approved_receipt(
            directory / "plan-approval-receipt.json", require_digest=False)
        if receipt is not None and _plan_text(receipt.get("plan_id")) == plan_id:
            matched.append(directory)
            continue
        if _ledger_has_plan(directory, plan_id):
            matched.append(directory)
    return matched


def _request_ledger_paths(root: Path) -> list[Path]:
    try:
        root_resolved = Path(root).resolve()
    except (OSError, ValueError):
        return []
    paths: list[Path] = []
    for directory in _safe_request_subdirs(root):
        ledger = directory / "plan-review-ledger.json"
        try:
            reject_reparse_chain(ledger)
            if not ledger.is_file():
                continue
            resolved = ledger.resolve()
            if not resolved.is_relative_to(root_resolved):
                continue
            paths.append(resolved)
        except (OSError, ValueError):
            continue
    return paths


def _ledger_plan_digests(root: Path, plan_id: str) -> set[str] | None:
    """Return ledger anchor digests for one plan; None means unverifiable ledger."""
    found: set[str] = set()
    invalid = False
    for ledger_path in _request_ledger_paths(root):
        try:
            payload = json.loads(ledger_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeError):
            invalid = True
            continue
        plans = payload.get("plans") if isinstance(payload, Mapping) else None
        if not isinstance(plans, Mapping):
            invalid = True
            continue
        if plan_id not in plans:
            continue
        entry = plans.get(plan_id)
        anchor = entry.get("anchor") if isinstance(entry, Mapping) else None
        sha = (_plan_text(anchor.get("plan_sha256"))
               if isinstance(anchor, Mapping) else None)
        bound_id = entry.get("plan_id") if isinstance(entry, Mapping) else None
        if sha is None or (bound_id is not None and bound_id != plan_id):
            invalid = True
            continue
        found.add(sha)
    return None if invalid else found


def _matching_plans_by_digest(
    dirs: list[Path], digest: str, root: Path,
) -> list[Path]:
    try:
        root_resolved = Path(root).resolve()
    except (OSError, ValueError):
        return []
    hits: list[Path] = []
    for directory in dirs:
        try:
            reject_reparse_chain(directory)
            if not directory.resolve().is_relative_to(root_resolved):
                continue
        except (OSError, ValueError):
            continue
        for candidate in directory.glob("plan-frozen-*.md"):
            try:
                reject_reparse_chain(candidate)
                target = candidate.resolve()
                if not target.is_relative_to(root_resolved):
                    continue
                if not target.is_file():
                    continue
                if hashlib.sha256(target.read_bytes()).hexdigest() == digest:
                    hits.append(target)
            except (OSError, ValueError):
                continue
    return hits


def _unique_plan_by_digest(dirs: list[Path], digest: str, root: Path) -> Path | None:
    hits = _matching_plans_by_digest(dirs, digest, root)
    return hits[0] if len(hits) == 1 else None


def _load_manifest(path: Path) -> dict | None:
    try:
        reject_reparse_chain(path)
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        return None
    return dict(payload) if isinstance(payload, Mapping) else None


def _manifest_binding_for_dir(
    directory: Path, plan_id: str | None,
) -> tuple[str | None, bool]:
    """Return one-sided/aligned anchor digest; ok False means fail-closed."""
    receipt_path = directory / "plan-approval-receipt.json"
    manifest_path = directory / "dispatch-manifest.json"
    receipt_exists = receipt_path.exists() or receipt_path.is_symlink()
    manifest_exists = manifest_path.exists() or manifest_path.is_symlink()
    left = right = None
    if receipt_exists:
        receipt = _load_approved_receipt(receipt_path, require_digest=False)
        if receipt is None:
            return None, False
        bound_id = _plan_text(receipt.get("plan_id"))
        if plan_id is not None and bound_id is not None and bound_id != plan_id:
            return None, False
        left = _plan_text(receipt.get("plan_sha256"))
    if manifest_exists:
        manifest = _load_manifest(manifest_path)
        if manifest is None:
            return None, False
        right = _plan_text(manifest.get("plan_sha256"))
    if left and right and left != right:
        return None, False
    return left or right, True


def _request_dirs_for_slice(root: Path, slice_id: str) -> list[Path]:
    """Request dirs whose name or dispatch manifest declares the slice id."""
    matched: list[Path] = []
    for directory in _safe_request_subdirs(root):
        if directory.name == slice_id or slice_id.startswith(directory.name + "-"):
            matched.append(directory)
            continue
        manifest = _load_manifest(directory / "dispatch-manifest.json")
        if manifest is not None and _plan_text(manifest.get("slice_id")) == slice_id:
            matched.append(directory)
    return matched


def _plan_by_approved_manifest(
    root, *, plan_id=None, slice_id=None,
) -> Path | None:
    """Resolve one frozen plan anchored by a receipt or manifest; fail closed."""
    root_path = Path(root)
    raw_plan_id = _plan_text(plan_id)
    if raw_plan_id is not None:
        dirs = _plan_request_dirs(root_path, raw_plan_id)
    else:
        raw_slice = _plan_text(slice_id)
        if raw_slice is None:
            return None
        dirs = _request_dirs_for_slice(root_path, raw_slice)
    if not dirs:
        return None
    hits: list[Path] = []
    for directory in dirs:
        wanted, ok = _manifest_binding_for_dir(directory, raw_plan_id)
        if not ok:
            return None
        if not wanted:
            continue
        matches = _matching_plans_by_digest([directory], wanted, root_path)
        if not matches:
            return None
        hits.extend(matches)
    return hits[0] if len(hits) == 1 else None


def emit_plan_review_progress(message: str) -> None:
    """Write a single flushed progress line to ``sys.stderr`` without touching stdout."""
    with _PLAN_REVIEW_STDERR_LOCK:
        try:
            print(f"[plan-review] {message}", file=sys.stderr, flush=True)
        except OSError:
            pass


def format_quorum_progress(plan_id: str, quorum: Mapping, prior_ctx: Mapping | None) -> str:
    formal = ", ".join(f"{s['seat']}={s['pool']}:{s['model']}({s['origin_family']})" for s in (quorum.get("formal_seats") or ()))
    advisory = ", ".join(f"{s['seat']}={s['pool']}:" f"{s['model']}({s['origin_family']})" for s in (quorum.get("advisory_seats") or ())) or "none"
    extra = f" supersedes={prior_ctx['prior_plan_id']}(open={prior_ctx.get('total_unresolved', 0)})" if isinstance(prior_ctx, Mapping) and prior_ctx.get("prior_plan_id") else ""
    return f"plan_id={plan_id} quorum allocated formal=[{formal}] advisory=[{advisory}]{extra}"


def run_seat_with_progress(round_label: str, seat: Mapping, fn):
    label = f"{seat['seat']} ({seat['pool']}:{seat['model']}, {seat['origin_family']})"
    emit_plan_review_progress(f"[{round_label}] start {label}")
    started = time.perf_counter()
    try:
        result = fn()
    except Exception as exc:
        emit_plan_review_progress(f"[{round_label}] failed {label} elapsed_ms={int((time.perf_counter() - started) * 1000)} error={type(exc).__name__}: {exc}")
        raise
    elapsed_ms = int((time.perf_counter() - started) * 1000)
    parsed = result[3] if isinstance(result, tuple) else result
    verdict = parsed.get("verdict", "UNAVAILABLE") if isinstance(parsed, Mapping) else "UNAVAILABLE"
    detail = (f"verdict={verdict} findings={len(parsed.get('findings') or ())}" if round_label == "R1"
              else f"verdict={verdict} retracted={len(parsed.get('retracted_finding_ids') or ())} new_findings={len(parsed.get('new_findings') or ())}") if isinstance(parsed, Mapping) else f"verdict={verdict}"
    emit_plan_review_progress(f"[{round_label}] parsed {label} {detail} elapsed_ms={elapsed_ms}")
    return result


def load_supersedes_convergence_context(ledger_path: Path, supersedes: str | None) -> dict | None:
    if not isinstance(supersedes, str) or not supersedes.strip() or not Path(ledger_path).is_file():
        return None
    try:
        ledger = load_plan_review_ledger(ledger_path)
    except (PlanCrossReviewCorruptError, PlanCrossReviewLockError, OSError, ValueError):
        return None
    plans = ledger.get("plans") if isinstance(ledger, Mapping) else None
    prior = plans.get(supersedes.strip()) if isinstance(plans, Mapping) else None
    return summarize_prior_unresolved_findings(prior) if isinstance(prior, dict) else None
