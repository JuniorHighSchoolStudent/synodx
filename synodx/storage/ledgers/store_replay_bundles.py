"""Layer 3: Three-tier replay capture lifecycle and sanitized bundle persistence."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from synodx.runtime.paths import reject_reparse_chain, resolve_project_runtime_dir
from synodx.storage.ledgers.store_locked_json import atomic_write_json, canonical_digest, locked_file

REPLAY_STAGING_SCHEMA = "replay-staging/1"
REPLAY_BUNDLE_SCHEMA = "replay-bundle/1"
_SAFE_RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SECRET_RE = re.compile(r"(?:sk-[A-Za-z0-9_-]{12,}|ghp_[A-Za-z0-9]{20,}|AIza[0-9A-Za-z_-]{20,}|Bearer\s+[A-Za-z0-9._-]{16,})")
_WIN_USER_PATH_RE = re.compile(r"[A-Za-z]:\\Users\\[^\\\s\"']+", re.IGNORECASE)
_POSIX_HOME_RE = re.compile(r"/(?:Users|home)/[^/\s\"']+")
_THINK_RE = re.compile(r"<think\b[^>]*>.*?</think>", re.IGNORECASE | re.DOTALL)


class ReplayBundleStoreError(RuntimeError):
    """Fail-closed L3 replay bundle storage or sanitization error."""

    def __init__(self, code: str, message: str = "") -> None:
        self.code = str(code)
        super().__init__(message or self.code)


def _validate_run_id(run_id: str) -> str:
    if not isinstance(run_id, str) or not _SAFE_RUN_ID_RE.fullmatch(run_id) or ".." in run_id:
        raise ReplayBundleStoreError("invalid_replay_run_id", f"Invalid run_id: {run_id!r}")
    return run_id


def _reject_git_interior(target: Path) -> None:
    parts = [p.lower() for p in target.parts]
    if ".git" in parts:
        raise ReplayBundleStoreError("git_interior_write_denied", f"Refusing write inside .git/: {target}")


def replay_staging_dir(project_root: Path | str, run_id: str) -> Path:
    safe_id = _validate_run_id(run_id)
    folder = resolve_project_runtime_dir(Path(project_root).resolve()) / "replay-staging" / safe_id
    reject_reparse_chain(folder)
    return folder


def replay_bundle_path(project_root: Path | str, run_id: str) -> Path:
    safe_id = _validate_run_id(run_id)
    target = resolve_project_runtime_dir(Path(project_root).resolve()) / "replay-bundles" / safe_id / "bundle.json"
    reject_reparse_chain(target)
    return target


def create_replay_staging(
    project_root: Path | str,
    run_id: str,
    *,
    ttl_sec: int = 3600,
    config_snapshot: Mapping[str, Any] | None = None,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Initialize short-TTL `replay_candidate` staging directory for an active run."""
    safe_id = _validate_run_id(run_id)
    folder = replay_staging_dir(project_root, safe_id)
    folder.mkdir(parents=True, exist_ok=True)
    staging_file = folder / "staging.json"
    now = float(time.time() if now_ts is None else now_ts)
    doc = {
        "schema": REPLAY_STAGING_SCHEMA,
        "run_id": safe_id,
        "tier": "staging_ephemeral",
        "capture_tier": "replay_candidate",
        "created_at": now,
        "expires_at": now + max(1, int(ttl_sec)),
        "config_snapshot": dict(config_snapshot or {}),
        "exchanges": [],
    }
    with locked_file(staging_file, lock_error_factory=lambda: ReplayBundleStoreError("staging_lock_failed")):
        atomic_write_json(staging_file, doc)
    return doc


def append_staging_exchange(
    project_root: Path | str,
    run_id: str,
    exchange_record: Mapping[str, Any],
) -> dict[str, Any]:
    """Append one raw exchange record to an existing `replay_candidate` staging file."""
    safe_id = _validate_run_id(run_id)
    staging_file = replay_staging_dir(project_root, safe_id) / "staging.json"
    if not staging_file.is_file():
        raise ReplayBundleStoreError("staging_not_found", f"Staging missing for {safe_id}")
    with locked_file(staging_file, lock_error_factory=lambda: ReplayBundleStoreError("staging_lock_failed")):
        doc = json.loads(staging_file.read_text(encoding="utf-8"))
        doc.setdefault("exchanges", []).append(dict(exchange_record))
        atomic_write_json(staging_file, doc)
    return doc


def _seal_bundle_document(payload: dict[str, Any]) -> dict[str, Any]:
    body = {k: v for k, v in payload.items() if k != "bundle_sha256"}
    sealed = dict(body)
    sealed["bundle_sha256"] = canonical_digest(body)
    return sealed


def promote_staging_to_bundle(
    project_root: Path | str,
    run_id: str,
    *,
    trigger_reason: str,
    events: Sequence[Mapping[str, Any]] = (),
    events_meta: Mapping[str, Any] | None = None,
    viewer_outputs: Mapping[str, Any] | None = None,
    now_ts: float | None = None,
    keep_staging: bool = False,
) -> dict[str, Any]:
    """Atomically promote a `replay_candidate` staging run into a sealed `replay_complete` bundle."""
    safe_id = _validate_run_id(run_id)
    stage_dir = replay_staging_dir(project_root, safe_id)
    staging_file = stage_dir / "staging.json"
    if not staging_file.is_file():
        raise ReplayBundleStoreError("staging_expired_or_missing", f"Cannot promote {safe_id}; degraded to audit_only")
    staging = json.loads(staging_file.read_text(encoding="utf-8"))
    now = float(time.time() if now_ts is None else now_ts)
    if float(staging.get("expires_at", 0.0)) < now:
        raise ReplayBundleStoreError("staging_expired_or_missing", f"Staging TTL expired for {safe_id}; degraded to audit_only")
    exchanges = list(staging.get("exchanges") or [])
    raw_input_sha256 = canonical_digest({"config_snapshot": staging.get("config_snapshot") or {}, "exchanges": exchanges})
    bundle = _seal_bundle_document({
        "schema": REPLAY_BUNDLE_SCHEMA,
        "run_id": safe_id,
        "tier": "sealed_internal_bundle",
        "capture_tier": "replay_complete",
        "replay_fidelity": "exact",
        "trigger_reason": str(trigger_reason),
        "promoted_at": now,
        "raw_input_sha256": raw_input_sha256,
        "sanitized_input_sha256": None,
        "config_snapshot": staging.get("config_snapshot") or {},
        "exchanges": exchanges,
        "events": [dict(ev) for ev in events],
        "events_meta": dict(events_meta or {"complete": True}),
        "viewer_outputs": dict(viewer_outputs) if isinstance(viewer_outputs, Mapping) else None,
    })
    out_path = replay_bundle_path(project_root, safe_id)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with locked_file(out_path, lock_error_factory=lambda: ReplayBundleStoreError("bundle_lock_failed")):
        atomic_write_json(out_path, bundle)
    if not keep_staging:
        shutil.rmtree(stage_dir, ignore_errors=True)
    return {"bundle": bundle, "path": str(out_path)}


def cleanup_expired_staging(project_root: Path | str, *, now_ts: float | None = None) -> list[str]:
    """Delete expired `replay-staging/<run_id>/` directories and return cleaned run_ids."""
    base = resolve_project_runtime_dir(Path(project_root).resolve()) / "replay-staging"
    if not base.is_dir():
        return []
    now = float(time.time() if now_ts is None else now_ts)
    cleaned: list[str] = []
    for child in sorted(base.iterdir()):
        if not child.is_dir() or child.is_symlink():
            continue
        staging_file = child / "staging.json"
        expired = True
        if staging_file.is_file():
            try:
                doc = json.loads(staging_file.read_text(encoding="utf-8"))
                expired = float(doc.get("expires_at", 0.0)) < now
            except (OSError, ValueError, TypeError):
                expired = True
        if expired:
            shutil.rmtree(child, ignore_errors=True)
            cleaned.append(child.name)
    return cleaned


def load_replay_bundle(bundle_path: Path | str) -> dict[str, Any]:
    """Load and cryptographically verify `bundle_sha256` fail-closed."""
    target = Path(bundle_path)
    reject_reparse_chain(target)
    if not target.is_file():
        raise ReplayBundleStoreError("bundle_not_found", str(target))
    doc = json.loads(target.read_text(encoding="utf-8"))
    if not isinstance(doc, dict) or doc.get("schema") != REPLAY_BUNDLE_SCHEMA:
        raise ReplayBundleStoreError("invalid_bundle_schema", str(target))
    expected = canonical_digest({k: v for k, v in doc.items() if k != "bundle_sha256"})
    if doc.get("bundle_sha256") != expected:
        raise ReplayBundleStoreError("bundle_digest_mismatch", str(target))
    return doc


def _sanitize_value(value: Any, extra_tokens: Sequence[str] = ()) -> Any:
    if isinstance(value, str):
        text = _THINK_RE.sub("[REDACTED_THINK]", value)
        text = _SECRET_RE.sub("[REDACTED_SECRET]", text)
        text = _WIN_USER_PATH_RE.sub("<HOST_HOME>", text)
        text = _POSIX_HOME_RE.sub("<HOST_HOME>", text)
        for token in extra_tokens:
            if token and len(token) >= 4:
                text = text.replace(token, "[REDACTED]")
        return text
    if isinstance(value, list):
        return [_sanitize_value(item, extra_tokens) for item in value]
    if isinstance(value, dict):
        return {str(k): _sanitize_value(v, extra_tokens) for k, v in value.items()}
    return value


def sanitize_bundle_to_public_fixture(
    bundle: Mapping[str, Any],
    output_path: Path | str,
    *,
    extra_redaction_tokens: Sequence[str] = (),
) -> dict[str, Any]:
    """Produce a `public_sanitized_fixture` with dual digests & honest `replay_fidelity`."""
    target = Path(output_path)
    _reject_git_interior(target)
    reject_reparse_chain(target)
    raw_exchanges = list(bundle.get("exchanges") or [])
    raw_config = dict(bundle.get("config_snapshot") or {})
    raw_sha = str(bundle.get("raw_input_sha256") or canonical_digest({"config_snapshot": raw_config, "exchanges": raw_exchanges}))
    sanitized_exchanges = _sanitize_value(raw_exchanges, extra_redaction_tokens)
    sanitized_config = _sanitize_value(raw_config, extra_redaction_tokens)
    sanitized_events = _sanitize_value(list(bundle.get("events") or []), extra_redaction_tokens)
    sanitized_viewer = _sanitize_value(bundle.get("viewer_outputs"), extra_redaction_tokens)
    sanitized_sha = canonical_digest({"config_snapshot": sanitized_config, "exchanges": sanitized_exchanges})
    fidelity = "exact" if sanitized_sha == raw_sha else "sanitized_adapted"
    out_doc = _seal_bundle_document({
        "schema": REPLAY_BUNDLE_SCHEMA,
        "run_id": str(bundle.get("run_id") or "public-fixture"),
        "tier": "public_sanitized_fixture",
        "capture_tier": "replay_complete",
        "replay_fidelity": fidelity,
        "trigger_reason": str(bundle.get("trigger_reason") or "public_export"),
        "promoted_at": bundle.get("promoted_at"),
        "raw_input_sha256": raw_sha,
        "sanitized_input_sha256": sanitized_sha,
        "config_snapshot": sanitized_config,
        "exchanges": sanitized_exchanges,
        "events": sanitized_events,
        "events_meta": dict(bundle.get("events_meta") or {"complete": True}),
        "viewer_outputs": sanitized_viewer,
    })
    target.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(target, out_doc)
    return {"bundle": out_doc, "path": str(target), "replay_fidelity": fidelity}
