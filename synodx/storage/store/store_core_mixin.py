"""Extracted submodule ``store_core_mixin`` from ``store.py``."""

import json
import os
import sqlite3
from pathlib import Path
from synodx.storage.store.store_transactions import (
    _build_managed_snapshot,
    guard_managed_payload,
    mutate_managed_transaction,
)

from synodx.storage.store.store_schema_helpers import _PROTECTED_UPDATE_FIELDS, canonical_digest


class StoreCoreMixin:
    """Mixin for Store (store_core_mixin)."""

    def __init__(self, root, *, runtime_dir=None, publish_dir=None):
        self.root = Path(root)
        self.runtime_dir = (
            self.root / '.runtime' if runtime_dir is None else Path(runtime_dir))
        self.publish_dir = (
            self.root if publish_dir is None else Path(publish_dir))
        self.db_path = self.runtime_dir / 'state.sqlite'
        self.outbox_dir = self.runtime_dir / 'outbox'
        self.publish_lock_path = self.runtime_dir / 'publish.lock'

    def _connect(self, *, create=True):
        target = str(self.db_path) if create else (
            self.db_path.absolute().as_uri() + '?mode=rw')
        conn = sqlite3.connect(target, timeout=30, uri=not create)
        conn.isolation_level = None
        conn.row_factory = sqlite3.Row
        return conn

    def _ensure_schema(self, conn):
        conn.execute(
            'CREATE TABLE IF NOT EXISTS state ('
            'id INTEGER PRIMARY KEY CHECK (id = 1), '
            'revision INTEGER NOT NULL, '
            'snapshot TEXT NOT NULL)'
        )
        conn.execute(
            'CREATE TABLE IF NOT EXISTS events ('
            'revision INTEGER PRIMARY KEY, '
            'snapshot TEXT NOT NULL)'
        )

    def _initial_state(self, config, steps):
        digest_config = config
        if 'runtime_policy' in config or 'resource_reclaim_policy' in config:
            digest_config = json.loads(self._snapshot_text(config))
        return {
            'schema': 1,
            'revision': 0,
            'config': config,
            'config_digest': canonical_digest(digest_config),
            'phase': 'ready',
            'paused': False,
            'current_step': None,
            'steps': [{'name': name, 'status': 'pending'} for name in steps],
            'data': {},
            'error': None,
            'calls_used': 0,
        }

    def _snapshot_text(self, state):
        return json.dumps(state, sort_keys=True, separators=(',', ':'),
                          ensure_ascii=False)

    def _record(self, conn, state):
        from synodx.orchestration.dispatch.work_fact import reconcile_facts
        from synodx.storage.store.event_codec import encode_event
        from synodx.orchestration.pipeline.stage_policy import validate_policy, record_capacity
        from synodx.telemetry.resources.resource_reclaim import project
        from synodx.telemetry.resources.resource_control import guard_retired_transition
        row = conn.execute('SELECT snapshot FROM state WHERE id=1').fetchone()
        before = None if row is None else json.loads(row['snapshot'])
        guard_retired_transition(before, state)
        project(state)
        reconcile_facts(state)
        revision = state['revision']
        snapshot = self._snapshot_text(state)
        policy = validate_policy(state['config'], [item['name'] for item in state['steps']])
        # patch依据实际持久化JSON语义；保留原Python返回值和legacy原字节。
        event = snapshot if policy is None else encode_event(before, json.loads(snapshot))
        record_capacity(conn, before, state, policy, len(event.encode('utf-8')))
        conn.execute(
            'INSERT OR REPLACE INTO state (id, revision, snapshot) '
            'VALUES (1, ?, ?)', (revision, snapshot),
        )
        conn.execute(
            'INSERT INTO events (revision, snapshot) VALUES (?, ?)',
            (revision, event),
        )

    def _load_state(self, conn):
        row = conn.execute('SELECT snapshot FROM state WHERE id = 1').fetchone()
        if row is None:
            raise RuntimeError('store not initialized')
        return _build_managed_snapshot(json.loads(row['snapshot']))

    def _find_step(self, state, name):
        for step in state['steps']:
            if step['name'] == name:
                return step
        raise KeyError(f'unknown step {name}')

    def _rollback(self, conn):
        try:
            conn.execute('ROLLBACK')
        except sqlite3.Error:
            pass

    def _mutate(self, apply, publish=True):
        from synodx.telemetry.resources.resource_control import mutate
        return mutate(self, apply, publish)

    def _mutate_unlocked(self, apply, publish=True):
        conn = self._connect()
        try:
            self._ensure_schema(conn)
            conn.execute('BEGIN IMMEDIATE')
            state = self._load_state(conn)
            apply(state)
            state['revision'] += 1
            self._record(conn, state)
            conn.execute('COMMIT')
        except BaseException:
            self._rollback(conn)
            raise
        finally:
            conn.close()
        if publish:
            try:
                self.publish()
            except BlockingIOError:
                pass  # 发布锁忙：仅受控延后，事件已落 events outbox，后续 publish 重放
        return dict(state)

    def _mutate_managed(self, apply, publish=True, *, existing_only=False):
        return mutate_managed_transaction(
            self, apply, publish=publish, existing_only=existing_only)

    @staticmethod
    def _validate_steps(steps):
        if not isinstance(steps, (list, tuple)) or not steps:
            raise ValueError('steps must be a non-empty sequence')
        names = []
        for name in steps:
            if not isinstance(name, str) or not name:
                raise ValueError('step names must be non-empty strings')
            names.append(name)
        if len(set(names)) != len(names):
            raise ValueError('step names must be unique')
        return names

    def initialize(self, config, steps, *, publish=True):
        if not isinstance(config, dict):
            raise TypeError('config must be a dict')
        names = self._validate_steps(steps)
        from synodx.orchestration.pipeline.stage_policy import validate_policy
        validate_policy(config, names)
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        conn = self._connect()
        try:
            self._ensure_schema(conn)
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute('SELECT id FROM state WHERE id = 1').fetchone()
            if row is not None:
                raise RuntimeError('store already initialized; refusing to reset')
            state = self._initial_state(config, names)
            self._record(conn, state)
            conn.execute('COMMIT')
        except BaseException:
            self._rollback(conn)
            raise
        finally:
            conn.close()
        if publish:
            try:
                self.publish()
            except BlockingIOError:
                pass
        return state

    def read(self):
        if not self.db_path.exists():
            raise RuntimeError('store not initialized')
        try:
            conn = self._connect(create=False)
        except sqlite3.OperationalError:
            if not self.db_path.exists():
                raise RuntimeError('store not initialized')
            raise
        try:
            try:
                row = conn.execute(
                    'SELECT snapshot FROM state WHERE id = 1').fetchone()
            except sqlite3.OperationalError:
                raise RuntimeError('store not initialized')
            if row is None:
                raise RuntimeError('store not initialized')
            return json.loads(row['snapshot'])
        finally:
            conn.close()

    def update(self, **changes):
        for key in _PROTECTED_UPDATE_FIELDS:
            if key in changes:
                raise ValueError(f'field {key} is internally managed')
        if 'data' in changes:
            guard_managed_payload(changes['data'])

        def apply(state):
            for key, value in changes.items():
                if key == 'data':
                    merged = dict(state.get('data') or {})
                    merged.update(value or {})
                    state['data'] = merged
                else:
                    state[key] = value
        return self._mutate(apply)

    def _write_outbox_event(self, revision, snapshot):
        path = self.outbox_dir / f'{revision:06d}.json'
        if path.exists():
            existing = path.read_text(encoding='utf-8')
            if existing != snapshot:
                raise RuntimeError(f'outbox event {revision} conflict')
            return
        self._atomic_write(path, snapshot)

    def _atomic_write(self, path, text):
        tmp = path.with_name(path.name + '.tmp')
        tmp.write_text(text, encoding='utf-8')
        os.replace(tmp, path)
