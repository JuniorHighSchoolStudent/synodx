"""Layer 4 mixin: bounded-chunk startup & tick reconciliation of ``intent_pending_commit``."""

from __future__ import annotations

import os
from pathlib import Path


class SchedulerHubStagedReconcileMixin:
    """Per-ledger rotating-cursor recovery executed strictly outside ``self._lock``."""

    def _source_ledger_paths(self) -> list[tuple[str, Path]]:
        from synodx.runtime.paths import resolve_project_runtime_dir
        candidates: list[Path] = []
        if self._session_ledger_path is not None:
            candidates.append(self._session_ledger_path)
        candidates.append(resolve_project_runtime_dir(self._primary) / "session-ledger.json")
        for proj in list(self._projects.values()):
            candidates.append(resolve_project_runtime_dir(proj.root) / "session-ledger.json")
        dedup: list[tuple[str, Path]] = []
        seen: set[str] = set()
        for raw in candidates:
            key = os.path.normcase(os.path.abspath(str(raw.resolve(strict=False))))
            if key not in seen:
                seen.add(key)
                dedup.append((key, raw))
        return dedup

    def _resolve_target_root_for_id(self, project_id: str) -> Path | None:
        proj = self._projects.get(project_id)
        return proj.root if proj is not None else None

    def _drain_one_staged_ledger_chunk(self, key: str, path: Path, *, seed_mode: bool = False) -> None:
        from synodx.orchestration.sessions.session_intent_reconcile import reconcile_committed_staged_intents
        with self._reconcile_state_lock:
            if key in self._reconcile_in_progress:
                return
            state = self._pending_staged_reconcile.get(key)
            if not seed_mode and state is None:
                return
            cursor = int(state["cursor"]) if state else 0
            watermark = state.get("watermark") if state else None
            retries = int(state.get("retries", 0)) if state else 0
            self._reconcile_in_progress.add(key)
        try:
            res = reconcile_committed_staged_intents(
                path, target_root_resolver=self._resolve_target_root_for_id,
                max_items=self._reconcile_max_items, start_cursor=cursor,
                total_watermark=watermark, state_dir=self._state_dir, hub=self)
        except Exception:
            with self._reconcile_state_lock:
                self._reconcile_in_progress.discard(key)
            return
        with self._reconcile_state_lock:
            self._reconcile_in_progress.discard(key)
            has_retryable = any(
                (isinstance(e, dict) and e.get("retryable") is True)
                for e in (res.get("errors") or ())
            )
            if has_retryable and retries < 3:
                self._pending_staged_reconcile[key] = {
                    "path": path, "cursor": cursor, "watermark": watermark,
                    "retries": retries + 1,
                }
            elif res["remaining"] > 0 and not res["wrapped"]:
                self._pending_staged_reconcile[key] = {
                    "path": path, "cursor": res["next_cursor"],
                    "watermark": int(res["total"]) if watermark is None else int(watermark),
                    "retries": 0,
                }
            else:
                self._pending_staged_reconcile.pop(key, None)

    def _run_startup_staged_reconcile(self) -> None:
        for key, path in self._source_ledger_paths():
            self._drain_one_staged_ledger_chunk(key, path, seed_mode=True)

    def _run_pending_staged_reconcile_step(self) -> None:
        with self._reconcile_state_lock:
            pending = [(k, v["path"]) for k, v in self._pending_staged_reconcile.items()]
        for key, path in pending:
            self._drain_one_staged_ledger_chunk(key, path, seed_mode=False)
