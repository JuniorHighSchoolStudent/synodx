"""Store：SQLite 单写权威、不可变 revision 事件与发布投影。"""

from pathlib import Path
from synodx.storage.store.store_transactions import (
    guard_managed_payload,
    issue_attempt_pin_transaction,
    validate_attempt_pin_issue_request,
)

from synodx.storage.store.store_schema_helpers import (
    PROJECT_SEMANTIC_STORE_BOOTSTRAP_CONFIG,
    PROJECT_SEMANTIC_STORE_BOOTSTRAP_STEPS,
    file_lock,
    canonical_digest,
    PausedError,
    PublicationPendingError,
)
from synodx.storage.store.store_core_mixin import StoreCoreMixin

from synodx.storage.store import (
    store_schema_helpers as _store_schema_helpers,
    store_core_mixin as _store_core_mixin,
)
from synodx.runtime.facade_bridge import install_facade_bridge


class Store(StoreCoreMixin):
    """单个 SQLite 权威：一行 JSON 状态 + 同事务不可变 revision 事件表。"""

    def append_declared_capability_evidence(self, request, *, expected_revision):
        from synodx.storage.store import store_probe as probe_store
        return probe_store.append_declared_capability_evidence(
            self, request, expected_revision=expected_revision)

    def append_verified_capability_evidence(self, request, *, expected_revision):
        from synodx.storage.store import store_probe as probe_store
        return probe_store.append_verified_capability_evidence(
            self, request, expected_revision=expected_revision)

    def append_probe_observation(self, request, *, expected_revision):
        from synodx.storage.store import store_probe as probe_store
        return probe_store.append_probe_observation(
            self, request, expected_revision=expected_revision)

    def begin(self, step, goal_context=None):
        from synodx.storage.store.store_begin import begin
        return begin(self, step, goal_context=goal_context)

    def apply_resource_intent(self, request, controller_check, *, expected_revision, budget_recovery_ref=None):
        from synodx.telemetry.resources.resource_reclaim import apply
        return apply(self, request, controller_check, expected_revision=expected_revision,
                     budget_recovery_ref=budget_recovery_ref)

    def finish(self, step, updates=None):
        guard_managed_payload(updates)

        def apply(state):
            from synodx.orchestration.pipeline.stage_state import transition
            transition(state, step, 'finish', updates)
        return self._mutate(apply)

    def issue_attempt_pin(self, request, *, expected_revision):
        validate_attempt_pin_issue_request(request)
        return issue_attempt_pin_transaction(
            self, request, expected_revision=expected_revision)

    def commit_initial_claim(self, request, *, expected_revision):
        from synodx.storage.store import store_claim
        return store_claim.commit_initial_claim_transaction(
            self, request, expected_revision=expected_revision)

    def issue_start_permit(self, request, *, expected_revision, controller_check=None):
        from synodx.storage.store import store_claim
        return store_claim.issue_start_permit(
            self, request, expected_revision=expected_revision, controller_check=controller_check)

    def append_acceptance_evidence(self, request, *, expected_revision,
                                   existing_only=False):
        from synodx.storage.store import store_documents
        return store_documents.append_acceptance_evidence_transaction(
            self, request, expected_revision=expected_revision,
            existing_only=existing_only)

    def prepare_release(self, request, *, expected_revision,
                        existing_only=False):
        from synodx.storage.store import store_documents as documents
        return self._mutate_managed(
            lambda state, next_revision: documents.apply_prepare_release(
                state, next_revision, request,
                expected_revision=expected_revision),
            existing_only=existing_only)

    def fail(self, step, message):
        def apply(state):
            from synodx.orchestration.pipeline.stage_state import transition
            transition(state, step, 'fail', message)
        return self._mutate(apply)

    def pause(self):
        def apply(state):
            state['paused'] = True
        # 短事务先持久化暂停；发布锁忙仅延后投影，其它发布异常向上传递。
        return self._mutate(apply)

    def resume(self):
        def apply(state):
            from synodx.orchestration.pipeline.stage_state import all_terminal
            if state['phase'] in ('blocked', 'reconciliation_required'):
                raise ValueError(
                    f'cannot resume from phase {state["phase"]}')
            if any(s['status'] == 'failed' for s in state['steps']):
                raise ValueError('cannot resume with failed steps')
            if any(s['status'] == 'running' for s in state['steps']):
                raise ValueError('cannot resume with running steps')
            state['paused'] = False
            if state['phase'] == 'paused':
                state['phase'] = (
                    'complete' if all_terminal(state['steps'])
                    else 'ready')
        return self._mutate(apply)

    def publish(self):
        """锁内薄转调唯一分层发布入口：六文件同 revision 写入。"""
        from synodx.storage.store.store_publication import publish_layered
        with file_lock(self.publish_lock_path, blocking=False):
            return publish_layered(self)

    def append_manual_dispatch_record(self, request, *, expected_revision):
        from synodx.storage.store import store_dispatch_facts
        return store_dispatch_facts.append_manual_dispatch_record_transaction(
            self, request, expected_revision=expected_revision)

    def append_lifecycle_receipt(self, request, *, expected_revision, controller_check=None):
        from synodx.storage.store import store_lifecycle
        return store_lifecycle.append_lifecycle_receipt_transaction(
            self, request, expected_revision=expected_revision, controller_check=controller_check)

    def record_resource_process(self, request, proc, *, expected_revision,
                                controller_check):
        from synodx.telemetry.resources import resource_process
        return resource_process.record_original(
            self, request, proc, expected_revision=expected_revision,
            controller_check=controller_check)

    def append_typed_terminal(self, request, *, expected_revision):
        from synodx.storage.store import store_terminal
        return store_terminal.append_typed_terminal_transaction(
            self, request, expected_revision=expected_revision)

    def append_typed_opinion(self, request, *, expected_revision):
        from synodx.storage.store import store_opinion
        return store_opinion.bind_opinion_from_stored_terminal(
            self, request, expected_revision=expected_revision)

    def record_spawn(self, request, proc):
        from synodx.orchestration.pipeline.reconciliation import record_original
        return record_original(self, request, proc, 'spawn')

    def record_writer_stop(self, request, proc):
        from synodx.orchestration.pipeline.reconciliation import record_original
        return record_original(self, request, proc, 'stop')

    def commit_successor_claim(self, request, *, expected_revision):
        from synodx.storage.store.store_claim import commit_successor_claim_transaction
        return commit_successor_claim_transaction(
            self, request, expected_revision=expected_revision)

    def register_project_binding(self, request, *, expected_revision,
                                 controller_check):
        from synodx.storage.store import store_project_binding
        return store_project_binding.register_project_binding(
            self, request, expected_revision=expected_revision,
            controller_check=controller_check)

    def read_admitted_binding_bundle(self, *, project_id, binding_digest,
                                     view='current'):
        from synodx.storage.store import store_project_binding
        return store_project_binding.read_admitted_binding_bundle(
            self, project_id=project_id, binding_digest=binding_digest,
            view=view)


def resolve_project_store(project_root) -> Store:
    """项目级 Store：DB 与发布投影都落在 Git common-dir，业务仓根零侵入。"""
    from synodx.runtime.paths import resolve_project_runtime_dir
    runtime_dir = Path(resolve_project_runtime_dir(Path(project_root)))
    return Store(project_root, runtime_dir=runtime_dir, publish_dir=runtime_dir)


def ensure_project_store_initialized(store: Store) -> dict:
    """幂等初始化项目语义 Store；并发首初始化竞争时重读已提交状态。"""
    try:
        return store.read()
    except RuntimeError:
        pass
    try:
        return store.initialize(
            dict(PROJECT_SEMANTIC_STORE_BOOTSTRAP_CONFIG),
            list(PROJECT_SEMANTIC_STORE_BOOTSTRAP_STEPS),
            publish=False,
        )
    except RuntimeError as exc:
        if 'store already initialized; refusing to reset' not in str(exc):
            raise
        return store.read()


install_facade_bridge(__name__, (_store_schema_helpers, _store_core_mixin))
