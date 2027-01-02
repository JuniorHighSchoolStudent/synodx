import ast
from pathlib import Path

from synodx.interfaces.governance.legacy_upward_edges import LEGACY_UPWARD_EDGES


OUTER_INTERFACE_MODULES = frozenset({
    '__init__', '__main__', 'api_analytics_unified_routes',
    'api_projects_routes',
    'api_response_envelope', 'api_trace_unified_routes',
    'cli', 'cli_commands', 'cli_docs_commands',
    'cli_gc_commands', 'cli_import_commands', 'cli_inbox_commands', 'cli_mobile_commands', 'cli_pool_gate_commands', 'cli_product_extensions',
    'cli_plan_review_commands', 'cli_session_commands', 'cli_desktop_collab_helpers', 'cli_lookback_commands',
    'cli_voice_commands', 'dashboard_archify_bridge',
    'dashboard_control_center_routes',
    'dashboard_mobile_routes',
    'dashboard_fanout_intent_routes',
    'dashboard_preset_routes',
    'dashboard_scheduler_routes',
    'dashboard_self_recovery',
    'dashboard_server', 'dashboard_session_routes',
    'dashboard_service_manager',
    'dashboard_tunnel_routes',
    'dashboard_turn_routes', 'dashboard_ui_assets', 'dashboard_voice_routes',
    'dispatch_command', 'dispatch_wave', 'dispatch_audit_wave', 'e2ee_blind_relay', 'mcp_stdio_server',
    'mobile_quick_connect', 'public_tunnel_manager', 'qr_matrix_svg', 'web',
    'sample',
})

ARCHITECTURE_LAYERS = (
    {
        'layer_id': '1_runtime_discovery_and_adapters',
        'arch_layer': '1. RuntimeAdapter & Cross-User Capability Discovery',
        'rank': 1,
        'design_refs': (
            'docs/design.md#41-角色完全可配置',
            'docs/design.md#53-内核架构六层模块边界',
            'docs/runtime-adapters.md#根据配置清单与能力推荐',
        ),
    },
    {
        'layer_id': '2_scheduler_quorum_and_config',
        'arch_layer': '2. Scheduler & Multi-Source Quorum Routing',
        'rank': 2,
        'design_refs': (
            'docs/design.md#53-内核架构六层模块边界',
            'docs/design.md#73-资源与预算',
            'docs/design.md#85-工作流推荐协同设计与多方评审',
        ),
    },
    {
        'layer_id': '3_store_fencing_and_wal',
        'arch_layer': '3. Store, Epoch Fencing & NTFS WAL Recovery',
        'rank': 3,
        'design_refs': (
            'docs/design.md#53-内核架构六层模块边界',
            'docs/design.md#71-一个项目一个触发权威',
            'docs/design.md#78-暂停继续与断续开发',
        ),
    },
    {
        'layer_id': '4_pipeline_dag_and_execution',
        'arch_layer': '4. Pipeline & Wave-Parallel Business DAG',
        'rank': 4,
        'design_refs': (
            'docs/design.md#53-内核架构六层模块边界',
            'docs/design.md#74-评审和接收',
            'docs/design.md#77-角色握手与交接',
        ),
    },
    {
        'layer_id': '5_watchdog_monitor_and_resources',
        'arch_layer': '5. Monitor & Headless Anti-Hang Watchdog',
        'rank': 5,
        'design_refs': (
            'docs/design.md#53-内核架构六层模块边界',
            'docs/design.md#72-进程会话和证据分开',
        ),
    },
    {
        'layer_id': '6_doc_governance_and_interfaces',
        'arch_layer': '6. SSOT Doc Governance, Lifecycle & Interfaces',
        'rank': 6,
        'design_refs': (
            'AGENTS.md#单一事实来源ssot',
            'docs/design.md#76-状态监控',
            'docs/design.md#761-关键受治文档全生命周期管理合同',
        ),
    },
)

_LAYER_MODULES = (
    frozenset({
        'acp_stdio_client', 'adapters', 'adapters_read_proofs', 'execution_capture',
        'live_capability_scanner', 'output_schema', 'preflight_probe_builder',
        'process_env_policy',
        'runtime', 'runtime_capture', 'runtime_environment_discovery',
        'runtime_model_probe', 'runtime_profiles', 'runtime_usage_extractor',
        'paths', 'process_observation',
        'terminal_provenance', 'terminal_provenance_seals',
        'capability_evidence_store', 'capability_evidence_policy',
        'capability_evidence_ledger', 'capability_evidence_tiers',
        'capability_evidence_catalog_cache', 'host_completion_adapter',
    }),
    frozenset({
        'audit_quorum_replacer', 'authority_guard',
        'capability_discovery_allocator', 'cost_routing_policy', 'family_quorum_policy',
        'domain_role_pack_policy', 'goal_authorization', 'goal_scope', 'layered_config_manager',
        'layered_config_mode_auth', 'long_horizon_policy',
        'model_family_generation', 'model_selection_config_helper',
        'onboarding_apply', 'onboarding_binding', 'owner_elevation_guard', 'pool_gate_policy',
        'scheduler_routing_policy', 'runtime_gc_policy',
        'user_selection_policy', 'device_pairing_policy',
        'capability_evidence_prune', 'capability_evidence_allocation_options',
        'dispatch_quorum', 'task_complexity_router',
        'plan_cross_review_policy', 'plan_review_stall', 'trace_timeline_contract', 'trace_unified_dto',
        'semantic_checkpoint_policy', 'session_chain_policy', 'session_rotation_policy', 'skill_binding_policy',
        'lookback_contract_policy',
        'scheduler_priority_queue', 'dispatch_roster_audit', 'cost_quota_policy',
        'bootstrap_eval_policy', 'squad_preset_policy', 'role_handshake_policy',
        'role_handshake_transitions', 'handoff_pack_policy',
    }),
    frozenset({
        'disjoint_writeset_claims', 'epoch_authority_registry', 'event_codec',
        'fenced_target_transaction', 'fenced_workspace_commit',
        'intent_journal_recovery', 'journal_fencing_primitives',
        'recovery_recreate_fencing', 'recovery_wal_journal',
        'shared_claim_scope', 'store', 'event_stream_cursor', 'layered_config_persistence',
        'store_locked_json', 'store_session_thread_ledger', 'scheduler_instance_lease',
        'store_session_grants', 'store_project_capability_matrix',
        'dispatch_analytics', 'store_plan_cross_review',
        'store_semantic_checkpoints', 'store_cost_quota_ledger',
        'store_bootstrap_lessons', 'store_role_handshakes', 'store_handshake_events',
    }),
    frozenset({
        'business_dag_orchestrator', 'dispatch_block', 'lifecycle_axes',
        'dispatch_executor_profile', 'dispatch_plan_draft', 'dispatch_probe',
        'dispatch_prompt', 'dispatch_seats',
        'onboarded_project_registry', 'project_capability_matrix', 'project_external_onboarder',
        'reconciliation', 'reconciliation_checks',
        'reconciliation_records',
        'review_inputs', 'review_intake', 'review_prepared_cold_resume',
        'review_prepared_read', 'review_prepared_recovery', 'runner',
        'runner_proposals', 'runner_registered_exec', 'runner_review_control',
        'scheduler_hub_capacity', 'stage_contracts', 'stage_policy', 'stage_state',
        'owner_intent_gateway', 'packaged_patch_executor', 'acp_exec_bridge',
        'voice_input_intake', 'mobile_task_bridge', 'mobile_task_executor', 'mobile_task_executor_render',
        'mobile_task_failover', 'mobile_task_turn_store', 'mobile_task_turn_isolation',
        'mobile_task_turn_approval', 'mobile_task_turn_approval_session', 'unified_scheduler_hub',
        'mobile_task_bridge_attempts', 'fanout_confirmation_store', 'session_intent_consumer',
        'session_thread_handoff', 'session_messaging_policy', 'cross_session_messenger',
        'plan_cross_review_engine', 'session_rotation_coordinator', 'session_context_snapshot',
        'semantic_checkpoint_producer', 'desktop_handshake_service',
        'handshake_evidence_verifier', 'desktop_session_relay',
        'session_intent_reconcile', 'session_chain_service', 'scheduler_hub_staged_reconcile',
        'desktop_session_registration', 'desktop_session_preflight', 'handshake_wait_service',
        'handoff_pack_service', 'ephemeral_worktree_lease', 'project_collab_inbox_reader',
    }),
    frozenset({
        'headless_isolation_policy', 'headless_subprocess_watchdog',
        'monitor', 'cleanup', 'archive', 'watchdog_runtime_telemetry',
        'runtime_lifecycle_scanner', 'runtime_gc_executor', 'runtime_gc_admission',
        'scheduler_executor_inspector', 'notification_dedup_router',
        'process_tree_stop_proof', 'mobile_task_executor_process',
        'session_lifecycle_projector', 'trace_lane_registry', 'trellis_spec_plugin',
        'trellis_dispatch_context', 'trellis_progress_projector', 'bootstrap_optimization_engine',
        'domain_role_pack_plugin', 'lookback_plugin',
        'request_archive_compressor', 'coordination_exit_orchestrator',
        'unified_analytics_service', 'runtime_root_layout',
        'ledger_retention_compactor',
    }),
    OUTER_INTERFACE_MODULES | frozenset({
        'arch_layer_catalog', 'arch_doc_sync_auditor', 'collaboration_doc_governance',
        'collaboration_status_projector', 'dashboard_preview_candidates',
        'dashboard_snapshot_service', 'dashboard_viewer_redaction',
        'dashboard_simple_mode', 'legacy_upward_edges',
        'doc_truth_auditor', 'dispatch_governance_gate',
        'doc_hygiene_auditor', 'governed_doc_lifecycle', 'verification',
        'code_size_and_bloat_gate', 'mcp_handshake_tools', 'mcp_long_horizon_tools',
        'host_completion_antigravity_plugin', 'plugin_metadata_helpers',
        'checks', 'gates', 'current_view', 'delivery_view', 'history_revision',
        'history_view', 'roadmap_binding', 'roadmap_successor', 'roadmap_view',
        'status_read', 'verified_history', 'formal_pin_exit', 'publication',
        'post_merge_projection_hook', 'live_collaboration_summary',
    }),
)

PHYSICAL_LAYER_PACKAGES = {
    'runtime': 1, 'policy': 2, 'storage': 3,
    'orchestration': 4, 'telemetry': 5, 'interfaces': 6,
}
_SKIP_DIRS = frozenset({'dashboard_static', '__pycache__'})
_LAYER_ID_TO_INDEX = {layer['layer_id']: index
                      for index, layer in enumerate(ARCHITECTURE_LAYERS)}
_NON_INIT_OUTER = OUTER_INTERFACE_MODULES - {'__init__'}


def all_architecture_design_refs() -> tuple[str, ...]:
    return tuple(sorted({ref for layer in ARCHITECTURE_LAYERS
                         for ref in layer['design_refs']}))


def classify_module_name(module_stem: str) -> str | None:
    if module_stem in _LAYER_MODULES[5]:
        index = 5
    elif module_stem in _LAYER_MODULES[4] or module_stem.startswith('resource_'):
        index = 4
    elif (module_stem in _LAYER_MODULES[0]
          or module_stem.endswith(('_adapter', '_read_proof', '_read_evidence',
                                   '_read_proof_verify', '_read_ranges'))
          or module_stem.startswith('profile_launch')):
        index = 0
    elif module_stem in _LAYER_MODULES[1] or module_stem.startswith('global_config'):
        index = 1
    elif module_stem in _LAYER_MODULES[2] or module_stem.startswith('store_'):
        index = 2
    elif (module_stem in _LAYER_MODULES[3]
          or module_stem.startswith(('pipeline_', 'project_', 'verification_', 'work_'))):
        index = 3
    else:
        return None
    return ARCHITECTURE_LAYERS[index]['layer_id']


def _discover_python_files(package: Path) -> list[Path]:
    if not package.is_dir():
        return []
    files = []
    for path in package.rglob('*.py'):
        dirs = path.relative_to(package).parts[:-1]
        if any(part.startswith('.') or part in _SKIP_DIRS for part in dirs):
            continue
        files.append(path)
    return sorted(files, key=lambda p: p.relative_to(package).as_posix())


def _module_fqn(parts: tuple[str, ...]) -> str:
    stem = parts[-1][:-3]
    tail = parts[:-1] if stem == '__init__' else parts[:-1] + (stem,)
    return '.'.join(('synodx',) + tail)


def _layer_index_for_parts(parts: tuple[str, ...]) -> int | None:
    if parts[0] in PHYSICAL_LAYER_PACKAGES:
        return PHYSICAL_LAYER_PACKAGES[parts[0]] - 1
    if len(parts) == 1:
        layer_id = classify_module_name(parts[0][:-3])
        return _LAYER_ID_TO_INDEX.get(layer_id)
    return None


def _import_targets(node, package_parts: tuple[str, ...]) -> set[str]:
    if isinstance(node, ast.Import):
        return {alias.name for alias in node.names
                if alias.name == 'synodx' or alias.name.startswith('synodx.')}
    if not isinstance(node, ast.ImportFrom):
        return set()
    if node.level:
        up = node.level - 1
        base = package_parts[:len(package_parts) - up] if up else package_parts
        if not base or base[0] != 'synodx':
            base = ('synodx',)
        target = base + (tuple(node.module.split('.')) if node.module else ())
        candidates = {'.'.join(target)} if node.module else set()
        for alias in node.names:
            if alias.name != '*':
                candidates.add('.'.join(target + (alias.name,)))
        return candidates
    module = node.module or ''
    if module == 'synodx':
        return {f'synodx.{alias.name}' for alias in node.names}
    if module.startswith('synodx.'):
        return {module} | {f'{module}.{alias.name}' for alias in node.names}
    return set()


def _fqn_info(discovered: list[Path], package: Path) -> dict:
    """完整限定名 -> (层级, 相对 POSIX 路径, 是否物理子包模块, 文件名主干)。"""
    info = {}
    for stem in OUTER_INTERFACE_MODULES:
        info[f'synodx.{stem}'] = (6, f'synodx/{stem}.py', False, stem)
    for layer_index, names in enumerate(_LAYER_MODULES):
        for stem in names:
            info.setdefault(f'synodx.{stem}',
                            (layer_index + 1, f'synodx/{stem}.py', False, stem))
    for subpkg, rank in PHYSICAL_LAYER_PACKAGES.items():
        info[f'synodx.{subpkg}'] = (rank, f'synodx/{subpkg}/__init__.py',
                                        True, subpkg)
    for path in discovered:
        parts = path.relative_to(package).parts
        index = _layer_index_for_parts(parts)
        if index is None:
            continue
        rel = 'synodx/' + '/'.join(parts)
        info[_module_fqn(parts)] = (index + 1, rel,
                                    parts[0] in PHYSICAL_LAYER_PACKAGES, parts[-1][:-3])
    return info


def _fallback_target_entry(target: str):
    parts = target.split('.')
    if len(parts) < 2 or parts[0] != 'synodx':
        return None
    if parts[1] in PHYSICAL_LAYER_PACKAGES:
        rank = PHYSICAL_LAYER_PACKAGES[parts[1]]
        stem = parts[-1]
        if len(parts) == 2:
            return (rank, f'synodx/{parts[1]}/__init__.py', True, '__init__')
        rel = '/'.join(parts) + '.py'
        return (rank, rel, True, stem)
    return None


def _dependency_violations_for(path: Path, rel: str, parts: tuple[str, ...], info: dict):
    index = _layer_index_for_parts(parts)
    if index is None:
        return []
    src_rank = index + 1
    is_physical = parts[0] in PHYSICAL_LAYER_PACKAGES
    if parts[-1][:-3] in OUTER_INTERFACE_MODULES and (not is_physical or src_rank == 6):
        return []
    try:
        tree = ast.parse(path.read_bytes(), filename=rel)
    except (OSError, SyntaxError):
        return []
    package_parts = ('synodx',) + parts[:-1]
    found = set()
    for node in ast.walk(tree):
        cands = _import_targets(node, package_parts)
        known = [(t, info[t]) for t in cands if t in info]
        if known:
            concrete = [(t, e) for t, e in known if e[3] != '__init__']
            targets = concrete if concrete else known
        else:
            fallback = [(t, e) for t in cands if (e := _fallback_target_entry(t)) is not None]
            # For ImportFrom with module, prefer the module itself over imported symbol names
            if isinstance(node, ast.ImportFrom) and node.module and fallback:
                min_len = min(len(t.split('.')) for t, _ in fallback)
                fallback = [(t, e) for t, e in fallback if len(t.split('.')) == min_len]
            targets = fallback
        for _target, entry in targets:
            rank_dst, imported, is_physical_dst, dst_stem = entry
            if imported == rel:
                continue
            outer = dst_stem in _NON_INIT_OUTER
            if outer and (not is_physical or src_rank < 6):
                found.add((rel, imported, 'core_imports_outer_interface', 0, 0))
            if rank_dst == src_rank:
                continue
            is_root_init = not is_physical_dst and dst_stem == '__init__'
            if (rank_dst > src_rank and (is_physical or is_physical_dst)
                    and not is_root_init
                    and (rel, imported) not in LEGACY_UPWARD_EDGES):
                found.add((rel, imported, 'upward_layer_import', src_rank, rank_dst))
    return [
        ({'importer': item[0], 'imported': item[1], 'code': item[2],
          'importer_rank': item[3], 'imported_rank': item[4]}
         if item[2] == 'upward_layer_import'
         else {'importer': item[0], 'imported': item[1], 'code': item[2]})
        for item in sorted(found)
    ]


def audit_architecture_catalog_and_imports(root) -> dict:
    package = Path(root) / 'synodx'
    discovered = _discover_python_files(package)
    if not discovered:
        return {'aligned': False, 'total_modules': 0, 'unmapped_modules': [],
                'dependency_violations': [{'code': 'missing_package_dir'}],
                'layers': []}
    modules = {layer['layer_id']: [] for layer in ARCHITECTURE_LAYERS}
    unmapped = []
    violations = []
    fqn_paths = {}
    info = _fqn_info(discovered, package)
    for path in discovered:
        parts = path.relative_to(package).parts
        rel = 'synodx/' + '/'.join(parts)
        fqn_paths.setdefault(_module_fqn(parts), []).append(rel)
        index = _layer_index_for_parts(parts)
        if index is None:
            unmapped.append(rel)
        else:
            modules[ARCHITECTURE_LAYERS[index]['layer_id']].append(rel)
        violations.extend(_dependency_violations_for(path, rel, parts, info))
    duplicates = [
        {'code': 'duplicate_module_identity', 'module': module, 'paths': sorted(paths)}
        for module, paths in sorted(fqn_paths.items()) if len(paths) > 1
    ]
    layers = [
        {'layer_id': layer['layer_id'], 'arch_layer': layer['arch_layer'],
         'module_count': len(modules[layer['layer_id']]),
         'modules': modules[layer['layer_id']],
         'design_refs': list(layer['design_refs'])}
        for layer in ARCHITECTURE_LAYERS
    ]
    return {'aligned': not unmapped and not duplicates and not violations,
            'total_modules': len(discovered),
            'unmapped_modules': sorted(unmapped),
            'dependency_violations': duplicates + violations, 'layers': layers}
