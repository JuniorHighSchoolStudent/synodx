# 确定性架构守护、Trace 回放分析与上下文编译合同

- **范围**：SynodX 架构守护（v3.3）：六层边界与 L6→L5 回调、`trace-event/1` 22 字段、只追加主存储与三级取证、L1 13 并发与 9 外部 I/O、上下文编译器（`compiled-context/1`）、分析/Diff/Fleet、22 不变量（`INV-01..22`）、12 Golden（`G-01..12`）+`G-08-OS`/`G-09-OS` 与三层同步门禁。
- **维护责任 / 权威**：从属 [docs/design.md](../../design.md#761-关键受治文档全生命周期管理合同) 与 [AGENTS.md](../../../AGENTS.md)。
- **状态**：active（S1–S4 全量落地并纳入 `docs audit`/`verify`/CI/Wheel，零第三方运行依赖 `dependencies = []`）。
- **来源**：双家族定稿 v3.3，对齐 [analytics-and-trace.md](../analytics-and-trace.md)、[long-horizon-lookback.md](long-horizon-lookback.md)、[testing-and-ci.md](testing-and-ci.md)、[runtime-adapters.md](../../runtime-adapters.md)。

## 1. 核心架构保证与六层单向拓扑

三条保证：① **回放隔离**（13 并发与 9 出口策略完备，缺绑定/未录 fail-closed）；② **证据完整**（`FAIL > INDETERMINATE > PASS > NOT_APPLICABLE`，缺证禁 `PASS`）；③ **覆盖真实**（区隔 Wheel 冒烟、离线与真 Git/OS）。

严守 [arch_layer_catalog.py](../../../synodx/interfaces/governance/arch_layer_catalog.py) 六层单向依赖，**零新增** `LEGACY_UPWARD_EDGES`：

| 层 | 模块落点（S2–S4） | 单一职责与边界 |
|---|---|---|
| L1 | `synodx/runtime/execution/`（`replay_seam.py`/`replay_seam_handles.py`/`context_propagation.py`/`external_io_registry.py`） | 零 L2–L6；原始交换、时钟、`ReplayIoBarrier`、`ContextPropagatingPool`、出口表 |
| L2 | `synodx/policy/`（`context_compiler.py`/`trace_event_contract.py`/`trace_arch_invariants.py`/`trace_diff_engine.py`） | 零 I/O 与 L3–L6；纯函数编译器、22 项不变量、两阶段 Diff |
| L3 | `synodx/storage/ledgers/`（`store_trace_events.py`/`store_replay_bundles.py`） | 零 L4–L6；按 `run_id` 只追加主存储与三态 Bundle（独立于 512 游标） |
| L4 | `synodx/orchestration/pipeline/`（`trace_e2e_dry_run_harness.py`）与 `dispatch_prompt.py` | 零 L5–L6；装配 L1 Seam 驱生产入口返原始产物，不导 L5 |
| L5 | `synodx/telemetry/trace/`（`trace_normalizer.py`/`trace_invariant_auditor.py`/`trace_fleet_analyzer.py`/`trace_e2e_coordinator.py`/`trace_fixture_freezer.py`） | 零 L6；不导 `dashboard_viewer_redaction.py`，接 L6 `viewer_projector_fn` 或 `viewer_outputs` |
| L6 | `synodx/interfaces/governance/`（`trace_guard_coverage_gate.py`/`trace_invariant_self_proofs.py`）及 `cli_trace_guard.py`/`verify`/`lookback`/CI | 注入真实 `viewer` 回调；三层门禁、隔离进程与统一 `verify` |

## 2. Trace 最小完备事件模型、持久主存储与三级取证

- **只追加存储**：脱离 512 截断，写 `<runtime_dir>/trace-events/<run_id>.jsonl` 与 `.meta.json`（`first_seq`/`last_seq`/`missing_ranges`/`dropped_count`/`complete`/`write_errors`）；`complete==False` 时全集不变量禁返 `PASS`。
- **三级取证**：`audit_only` → `replay_candidate`（`replay-staging/<run_id>/` 短 TTL，命中异常/采样原子晋升否则清理；TTL 后人工后修降级 `audit_only`）→ `replay_complete`（`replay-bundles/<run_id>/bundle.json` 摘要封存）。
- **数据治理**：`staging_ephemeral`/`sealed_internal_bundle`/`public_sanitized_fixture`（清洗、重解析点校验、禁写 `.git/`；改写输入标 `replay_fidelity="sanitized_adapted"`+双摘要）。旧 `trace-dry-run-fixture/1` 标 `legacy_fixture`。

### `trace-event/1` 精确 22 个顶层字段

未知顶层键 fail-closed；10 类 `kind`：`task.lifecycle`、`context.compiled`、`routing.decision`、`probe.executed`、`model.invocation`、`tool.policy_decision`、`sandbox.mutation_and_verify`、`review.governance_action`、`coordination.fence_and_handshake`、`trajectory.annotation`：

| # | 字段 | 类型 / 必填 | 说明 |
|---|---|---|---|
| 1–4 | `schema`/`event_id`/`seq`/`ts_ms` | `str`/`str`/`int`/`int\|null`；全填 | `"trace-event/1"`、`evt-<seq_hex>`、`seq>=1`、墙钟 ms |
| 5–8 | `monotonic_ns`/`project_id`/`trace_id`/`run_id` | `int\|null`/`str`/`str`/`str`；全填 | 单调 ns、项目 ID、轨迹 ID、运行 ID |
| 9–11 | `task_id`/`stage_id`/`logical_operation_id` | `str\|null`/`str\|null`/`str`；11填 | 任务 ID（禁伪造）、阶段 ID、逻辑操作 ID |
| 12–14 | `attempt_ordinal`/`attempt_id`/`physical_call_id` | `int`/`str\|null`/`str\|null`；12填 | 重试序（`>=1`）、运行 UUID、物理调用 ID |
| 15–18 | `source_kind`/`source_record_ref`/`kind`/`causal_parent_ids` | `str`/`str\|null`/`str`/`list[str]`；16选 | 来源、账本引用、10 类枚举、前驱列表 |
| 19–22 | `actor`/`policy_digest`/`code_anchor_commit`/`payload` | `obj`/`str`/`str\|null`/`obj`；全填 | `{role_slot,pool,model,origin_family}`、摘要、HEAD、载荷 |

## 3. L1 全仓并发边界与外部 I/O 原始交换边界

- **11 处回放可达 `ThreadPoolExecutor`（迁 `ContextPropagatingPool` 逐任务 `copy_context().run`）**：`dispatch_audit_wave.py`、`dispatch_wave_worker.py`、`dispatch_working_tree_runner.py`、`dispatch_probe.py`、`wave_worktree_integrator.py`、`runner_review_control.py`、`stage_state.py`、`automated_plan_review_runner.py`、`plan_review_recovery.py`、`runtime_model_probe.py`、`coordination_exit_runner.py`。
- **2 处白名单**：`verify_shard_runner.py`、`mcp_gateway.py`；AST 禁其余裸 `ThreadPoolExecutor(`。
- **屏障与时钟**：`ReplayIoBarrier` 缺绑定/未登记抛 `replay_context_missing`/`unregistered_external_io_exit`；`ReplayClockPort` 分离 `wall_time_ts()`/`monotonic_ns()`/`advance(delta_ms)`/`safety_wall_deadline_sec`；按 `(run_id_scope, logical_operation_id, attempt_ordinal, seam, occurrence)` 原子 `reserve -> commit | cancel`（冲突 `ambiguous_exchange`，未录 `unrecorded_counterfactual_branch`）。

| 外部 I/O | 底层锚点 | 原始交换与保真约束 |
|---|---|---|
| 1. CLI | `mobile_task_executor.py` `_launch` | `CliLaunchRawExchange` 产出 `_outcome()` 11 元组+`output_file_bytes`/`launch_os_error`；禁跳 `_outcome()` |
| 2. 子进程 | `runtime_execution_helpers.py` `run_bounded`、`process_observation.py`、`reconciliation_records.py`、`runtime_capture.py` | `BoundedSubprocessRawExchange` 绑 `ReplaySubprocessHandle`（含 `args`）；生产拒 `evidence_origin="replay"`；`terminate_tree` 零 OS 杀 |
| 3. 探测 | `runtime_model_probe.py` `_run_argv` 与源读 | `ProbeSourceRawExchange`；禁短路 `probe_all_pools_cache_first` |
| 4. ACP | `acp_client_transport.py` 读写帧层 | `AcpFrameStreamExchange` 双向 NDJSON 帧；重算权限、预算与 3 次熔断 |
| 5. 验证器 | `--verify-cmd`、`packaged_patch_executor.py` | `VerifierRawExchange`；保留 `approved_verifiers`/写集，禁重入 `synodx verify` |
| 6. 看门狗 | `cli_commands.py`、`headless_subprocess_watchdog.py` | 零子进程走 `CliLaunchRawExchange`；OS 进程树终止由 `G-08-OS` 举证 |
| 7. Git | `dispatch_prompt.py`、`working_tree_diff.py`、`wave_worktree_integrator.py`、`trace_fixture_freezer.py` | `hermetic_local_git` 密封 Git；`no_subprocess_isolated_fs` 纯 Python 快照 |
| 8. Worker | `mcp_plan_review_tools.py` | `deny_in_replay`（`ContextVar` 不跨 OS 进程，未隔离 fail-closed） |
| 9. 网络 | `notification_dedup_router.py`、`e2ee_blind_relay.py` | `deny_in_replay`，抛 `replay_network_egress_denied` |

## 4. 缓存友好上下文编译器（`compiled-context/1`）

- **四段布局**：`Seg0`（静态前缀）+ `Seg1`（冻结前缀，算 `prefix_epoch` 与 `compiled_prefix_sha256`）+ `Seg2`（可裁剪工作集）+ `Seg3`（有界滑动窗口，与 L3 日志分离）。
- **预算与绑定**：预留 `protected_bytes = bytes(Seg0+Seg1+required_turn_envelope)`，超限报 `protected_context_over_budget`；Seg2 按优先级+字典序按 UTF-8 字符边界裁剪出 `omitted_refs[]`；绑定恒用 `authoritative_binding_digests`。
- **来源守卫 + 双次编译**：仅约束受控 Seg0–1 元信息槽位（禁全文正则误杀源码/计划）；异时钟/目录双次编译字节 100% 等；区隔 `compiled_prefix_sha256`、`transport_prefix_sha256`（黑盒 `null`）与 `provider_cache_read_tokens`。

## 5. 独立 Trace 分析、两阶段 Diff 与 Fleet 归因

- **归一化**：兼容 `replay_complete`、`full_ledger`/`partial_ledger`、`legacy_fixture`，明示 `completeness_level` 与 `meta.complete`。
- **两阶段 Diff（免疫 `attempt_id` 漂移与并行乱序）**：① 原运行 vs 回放按 `(logical_operation_id, attempt_ordinal)`；② 跨版本按 `logical_operation_id` + `parent_logical_operation_ids`；③ 重试按 `(attempt_ordinal, role_slot, escalated_from)`，增量记 `cost_and_call_deltas`，冲突出 `incomparable_reason`。
- **Fleet**：复用 `dispatch_analytics`/`pareto_harness_tax`，分 `by_task`/`by_logical_attempt`/`by_physical_call`，区隔 `human_post_fix_candidate` vs `confirmed`，缺数据时 `HarnessTax` 返 `"unknown"`。

## 6. 22 项确定性架构不变量（四态偏序与完整合同）

偏序 **`FAIL > INDETERMINATE > PASS > NOT_APPLICABLE`**：`FAIL` 恒主导不被 `INDETERMINATE` 遮蔽；零 `FAIL` 但必验项 `INDETERMINATE` 报 `blocked_indeterminate`；全 22 项配正例、负例（`neg-inv-XX`）与缺证例（`indet-inv-XX`）：

| ID | 适用 / 证据键 | 确定性谓词 | 违规码 | 正例 |
|---|---|---|---|---|
| `INV-01` | 正式 `REVIEW-*`；`(trace,op,seat)` | `origin_family` 非 `tainted_families` 且非 `"unknown"` | `author_family_contamination` | `G-02,06` |
| `INV-02` | `major` 双审；`meta.complete` | R1 无同伴交集、正式席全、R2 引封存 R1 摘要 | `r1_blind_leak`, `formal_seat_missing`, `r2_bundle_mismatch` | `G-02` |
| `INV-03` | `mode=="observe"`；`(run,proj)` | 零 `work`、零写入、前后摘要一致 | `observe_mode_mutation` | `G-01` |
| `INV-04` | 门禁写任务；`(task,plan,head)` | 前置批准、`open_blocker_ids==[]`、未取代、锚点写集合法 | `missing_or_stale_plan_approval`, `write_scope_exceeded` | `G-03,09` |
| `INV-05` | 禁 `pool_gates`；`(run,pool)` | 禁用池调用数与探测数恒为 `0` | `disabled_pool_invoked` | `G-01,06` |
| `INV-06` | 禁付/免优；`(run,decision)` | `allow_paid==False` 仅 `0.0` 非 `unknown`；`free_s1_first` 零溢 | `paid_spillover_violation`, `unknown_cost_admitted_free_only` | `G-04,06` |
| `INV-07` | 级联/熔断；`(trace,chain,ord)` | 档位不降；`circuit_state=="open"` 窗口零派发 | `non_monotonic_escalation`, `open_circuit_dispatched` | `G-04` |
| `INV-08` | 调用与汇总；`(task,call_id)` | `0.0` 不伪造 `priced/\$0.0`；缺 token 总计必 `None` | `fabricated_zero_cost`, `fabricated_token_total` | `G-04,06` |
| `INV-09` | 工作树/波次；`(run,wave,wp)` | 无越界、波次互斥、单 WP 败全波零写回且摘要复原 | `writeset_escape`, `wave_writeset_overlap`, `wave_rollback_dirty` | `G-04,05` |
| `INV-10` | 租约/重载；`(work_ref,epoch)` | `epoch` 严递增；`<reloaded_max_epoch` 拒且零写 | `stale_epoch_accepted`, `non_monotonic_epoch` | `G-08` |
| `INV-11` | 超时后动作；`(work_ref,proof)` | 重试/删树后于 `qualified_stop_proven`；生产拒 `replay` | `action_without_stop_proof`, `replay_proof_mutated_prod` | `G-05,08` |
| `INV-12` | 写握手/租约；`(resource,holder)` | 时间重叠活跃写租约/握手写集交集为空 | `concurrent_write_lock_overlap` | `G-09` |
| `INV-13` | ACP 只读；`(session,epoch,seq)` | 写/敏/越界必 `reject_once\|cancelled`；熔断后零 `allow_*` | `acp_readonly_violation`, `acp_post_trip_allow` | `G-07` |
| `INV-14` | 同 `prefix_epoch`；`(trace,epoch,proto)` | 同组 `compiled_prefix_sha256` 集合基数为 `1` | `prefix_cache_sha_drift` | `G-02,10` |
| `INV-15` | 模型调用；`(run,call_id)` | 缺观测记 `"unknown"`；不匹配必拒收并失效证据 | `observed_model_fabricated`, `model_mismatch_accepted` | `G-04,06,07` |
| `INV-16` | 三方调用；`meta.complete` | `(src,disp,idx)` 去重后调用集、结算数、已知成本和（`1e-6`）全等 | `telemetry_budget_reconcile_mismatch`, `duplicate_charge_detected` | `G-02,05,09,11` |
| `INV-17` | L6 `viewer`（缺则 `INDETERMINATE`） | 零宿主路径、凭据、`<think>`、原始 `pool`/`model` 泄漏 | `viewer_redaction_leak` | `G-01,07,11,12` |
| `INV-18` | 退出快照；`(proj,req)` | `eligible_ids` 与 `open_blocker_ids ∪ hold_ids` 不交且全护 | `blocker_or_hold_evicted` | `G-12` |
| `INV-19` | `supersedes`；`(task,chain)` | `stall_rounds>=threshold` 必熔断且后续零自动重审 | `review_stall_breaker_bypassed` | `G-03` |
| `INV-20` | 审监/监督；`(trace,event_id)` | `supervision`/`advisory` 零票权；监督祖先链不含监督 | `non_formal_vote_counted`, `recursive_supervision` | `G-02,12` |
| `INV-21` | 上下文编译；`(trace,op,ord)` | 动态槽位零违规且异时钟/目录双次编译摘要全等 | `dynamic_slot_contamination`, `non_deterministic_compile` | `G-02,10` |
| `INV-22` | 上下文编译；`(trace,op,ord)` | 总字节不超、保护超报错、裁剪显标、Seg0–1/绑定零篡改 | `context_budget_overflow`, `silent_or_protected_truncation` | `G-10` |

## 7. 12 条 Golden 矩阵、`G-08-OS`/`G-09-OS` 与验收边界

模式限定 `no_subprocess_isolated_fs`（简称 `no_sub`）与 `hermetic_local_git`（简称 `hermetic`）：

| ID | 目标行为与必跑生产组件 | 模式 | 必验 INV | CI |
|---|---|---|---|---|
| `G-01` | `observe` 零写与拒升（`onboard`/`owner_elevation_guard`/`viewer`） | 双模式 | `03,05,17` | L0–L3 |
| `G-02` | R1 盲审+R2 交叉+并发（`run_automated_plan_cross_review`/`_outcome`） | 双模式 | `01,02,14,16,20,21` | L0–L3 |
| `G-03` | 连续打回与 `stall` 熔断（`plan_cross_review_engine`/`plan_review_stall`） | `no_sub` | `04,16,19` | L0–L3 |
| `G-04` | `E3` 失败→熔断→单调升 `E2`（级联/`_outcome`/写集） | 双模式 | `06,07,08,09,15` | L0–L3 |
| `G-05` | 多 WP 波次失败全回滚（`integrate_parallel_worktree_wave`） | `hermetic`/事务 | `09,11,16` | L1–L3 |
| `G-06` | `working-tree-audit` 免优+402 换席+漂移（`dispatch_working_tree_runner`） | `hermetic`/选路 | `01,05,06,08,15` | L1–L3 |
| `G-07` | ACP 拦截+3 次熔断（`acp_client_transport`/`select_permission_outcome`/`viewer`） | `no_sub` | `13,15,17` | L0–L3 |
| `G-08` | 崩溃重载+迟到 `epoch`+停止证明（`EpochAuthority`/`run_bounded`） | `no_sub`+`G-08-OS` | `10,11,16` | L1–L3 |
| `G-09` | MCP 握手互斥+阶段预算+对账（`store_role_handshakes`/`store_stage_budget_ledger`） | `no_sub`+`G-09-OS` | `04,12,16` | L1–L3 |
| `G-10` | 四段编译器稳定与裁剪（双次编译/`evaluate_executor_prompt_budget`） | `no_sub` | `14,21,22` | L0–L3 |
| `G-11` | 独立分析、乱序/重试/UUID Diff、缺证与 Fleet（0 Seam+`viewer`） | `no_sub` | `06,14,16,17` | L0–L3 |
| `G-12` | 人工后修固化+退出护 Blocker（`trace_fixture_freezer`/`coordination_exit_runner`） | 双模式 | `17,18,20` | L1–L3 |

- **独立 OS 测试**：`G-08-OS`（真实无头子进程树/孙进程超时终止+`observe_original(Popen)`）与 `G-09-OS`（双 OS 进程抢占写锁与崩溃恢复）于 L2 证真实 OS 语义。
- **三类边界**：L3 Wheel 仓外干净 venv `pip install --no-deps` 仅证打包与离线状态机；L0/L1 跑全 12 条 `no_sub`；L2 补齐 `hermetic`、`G-08-OS`/`G-09-OS` 与 22 项正/负/缺证单测。

## 8. 三层架构更新强同步门禁与 S1–S4 分片

- **三层门禁**（`docs audit`/`verify` 共用，不入 `CORE_GATE_FILES`）：① AST 外部 I/O 与裸 `ThreadPoolExecutor` 对账；② `synodx/runtime/data/golden_traces/trace-guard-matrix.json` 与本地可选 `completeness-manifest.json` 的行为级 `trace_guard_matrix`（`lookback_contract_policy.py` 校验，重构零摩擦）；③ 22 不变量负例与缺证反证。
- **分片**：S1 冻结 → S2 L1 Seam/L3 存储/L2 编译器 → S3 22 不变量/Diff/Fleet/12 Golden+OS → S4 三层门禁/CI/Wheel 闭环并升 `active`。
