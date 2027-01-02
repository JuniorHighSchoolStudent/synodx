# 派发统计、四态成本与任务级 Tracing 合同

- **范围**：承接 `docs/design.md` 多项目统计、四态成本、`pricing-catalog/1`、Token 提取、DAG Trace 归集与 `/api/v1/analytics` DTO。
- **维护责任 / 权威**：从属 [docs/design.md](../design.md#76-状态监控) 与 [AGENTS.md](../../AGENTS.md)，统计与可观测层维护。
- **状态**：有效（已实现并经审监/E2E 验证）。
- **来源**：`dispatch_analytics.py`、`trace_lane_registry.py`、`trace_unified_dto.py`、`unified_analytics_service.py`、`api_analytics_unified_routes.py`。

## 1. 双口径任务统计与共享出口约定

`dispatch_analytics.py` 暴露两个共享四态成本聚合入口：

| 出口函数 | 适用消费面 | 核心输出结构 |
|---|---|---|
| `summarize_dispatch_analytics` | Dashboard `/api/v1/analytics`、实时面板 | `task_summary`、`slice_task_summary`、`cost_breakdown`、`token_summary`、活跃冷却与池分布 |
| `build_execution_cost_report` | CLI `analytics --report`（`md` / `json`） | `free_exec / paid_exec / audit` 分层对齐、四态成本汇总与漂移归因报告 |

- **`task_summary`（`unit="dispatch_group"`）**：以每组最新尝试判定状态，已完成只含成功/失败，取消/等待/执行中/未知分列；移动端可信终态优先。
- **`slice_task_summary`（`unit="slice_task"`, `status_scope="execution_telemetry"`）**：按 `slice_id` 或 Trace 无冲突 `dispatch_slice_map` 归属（冲突/无归属计入 `unattributed_dispatch_count`）；剔除审监/顾问席（含无 verdict 的 `ADVISORY-*`）仅入 `audit_calls` 与成本/Token；同 WP 多次重派取完成时间最新态，按 `failed > in_progress > pending > all_cancelled > all_succeeded > unknown` 归约。
- **可选遥测标量扩展（`record_dispatch_telemetry`）**：支持 `review_scope`、`cost_balance_mode`（缺省从 `scheduling_decision` / `cost_tolerance_band.mode` 投影）、`reasoning_effort`、`prefix_cache_sha256`、`quota_origin` 与布尔 `overflow_promoted`（缺省不落盘，保留 `quota_exhausted=False`）。
- **CLI 只读 Pareto/影子回放**：`analytics --pareto`/`--shadow-replay`/`--now-ts`（`--format text|md|markdown|json`）经 `dispatch_analytics.py` 委托 L2 `pareto_harness_tax.py`，输出三维 Pareto 前沿与严格配对 walk-forward 反事实模拟（空集 `baseline_cost_usd`/`simulated_cost_usd` 返 `null` 不伪造 `0.0`）；与 `--report` 互斥（退出码 `2`）。

## 2. 四态成本、定价目录与 Token 提取对账

- **四态成本模型（`cost_quota_policy.py`）**：输出 `pricing_table`/`public_prior_pricing`、`free_tier_policy`、`total_tokens_unsplit`、`unknown`；`summarize_cost_estimates` 固定 6 键，`summarize_cost_breakdown` 给明细；禁凭 `credit_multiplier==0.0` 推 `$0.0` 或伪造 `0 Token`。
- **三态包含与历史估算校验**：缓存/推理子计数按 `*_known`/`flag` 三态推总量与计价；歧义、缺拆分或 `usage_ambiguous=True` 的历史 `priced` fail-closed 降 `unknown`；费率拒布尔/字符串/负值/非有限与溢出。
- **声明式定价目录（`pricing-catalog/1`）**：项目级覆用户级且 `pool:* > model` 优先，冲突 fail-closed；执行/审监（含 failover）与移动端共享单次冻结价格上下文，Trace 隔离 `global_config_path` 不回退 `~/.synodx`。
- **运行时 Token 对账与 ACP 原生 `usage` 语义（`runtime_usage_extractor.py`/`acp_stdio_client.py`）**：按终态类型解析用量；别名真源（`_KNOWN_USAGE_ALIASES`/`_NATIVE_USAGE_FIELDS`）覆盖 `usage.inputTokens`/`outputTokens`/`cachedReadTokens`/`thoughtTokens` 等 camelCase/snake_case，`cachedWriteTokens`/`size`/`used` 不猜测；
  多轮累加去重保护显式 `totalTokens` 不被无总量 `_meta.usage` 覆写，语义冲突 fail-closed 降级 `total_tokens=null`；部分覆盖子计数标 `usage_ambiguous=True` 防低算；同流 `stderr` 拆分与 `tokens used` 冲突回退。
- **任务级用量汇总与局部小计（`trace_timeline_contract.py`/`trace_unified_dto.py`）**：`summarize_task_usage_and_cost` 区分 `token_covered_count` 与 `total_tokens_covered_count`/`total_tokens_coverage_ratio`：物理调用全有可信 `total_tokens` 才输出完整值，任一缺失置 `total_tokens=null`、另报 `known_total_tokens_subtotal` 与覆盖分母，
  UI 标局部小计与 `partial` 已知成本，不伪装全覆盖。

## 3. 并行多 WP DAG Trace 历史归集、全量导出与脱敏边界

- **DAG 历史归集（`trace_lane_registry.py`）**：单次扫描隔离局部缓存（双读重试不共享，隔离归属与终态预算），无外部父校验、DFS 判环、双向计划摘要校验与跨 manifest 冲突裁定；终态优先 `result.json`，其次取经全量提交祖先、本地 `refs/heads/main` 实证及 64KB 截断校验的 `result.md`（标 `result_md_declared`）。
- **时间基准与审监身份回链**：新记录用毫秒基准（移动端经 `attempt_policy_snapshot.attempt_started_ts_ms` 保真），旧记录按角色归一化（旧 EXEC 作结束时刻）；审监/`audit-wave` 统一回链 `dispatch_id`/`attempt_index`/`wave_id`/`logical_audit_id` 与 `supersedes` 边，监督 `BLOCK` 投影治理节点 `blocked` 而物理执行维持 `ok`。
- **统一边数预算与 `/api/v1/trace/export` 合同**：`MAX_EXPORT_SPANS=10000`、`MAX_EXPORT_FLOWS=20000`、`MAX_EXPORT_BYTES=20 MiB`（导出 JSON 字节），插件收集与推导层共享预算早停。项目级未传 `limit`/`cursor` 默认全量（超限返 `413 trace_scope_too_large`）；显式分页返该页 200 并标 `truncated`；`scope=task` 传 `limit`/`cursor` 仍返 400。
- **无时间戳 Span 保真合同（`viewer` 与 `owner` 一致）**：任务图 `viewer` 时间线（`mode="timeline"`）与 `scope=task` 导出（`mode="export"`）保持无时间戳 Span 为 `ts_ms=None, duration_ms=None`，导出计入 `task_scope.counts.untimed` 且不伪造 `ts=0` 事件；真实 `ts_ms=0` 与 `duration_ms=0` 原样保留。
- **`project_stages` 无时间戳兼容（`/1` 与统一 DTO）**：项目阶段节点缺合法 `ts_ms` 时仅标布尔 `ts_missing: true`，经归一化与 `viewer` 脱敏保留且不含 PII；在 `synodx-trace-unified/2` 中投影为 `ts_ms=None`，排除于 `time_bounds` 外并使触及该节点的 Flow 标 `unresolved_endpoint: true`；显式 `ts_ms=0` 原样保留。
- **分页跨页边与 `viewer` 白名单**：分页保留预算内边并报裁剪前 `pagination.total_flows`（含插件/推导边）及 `cross_page_flows`（前端合并保留）。`/api/v1/analytics` 支持 `days`/`window_days`（冲突返 `400`），CLI `analytics`/`--report` 支持 `--days 0` 与 `project_id` 对齐；`viewer` 脱敏敏感字段、`cross_page_flows` 与 `scheduling_decision.reason_code` 模型后缀。

## 4. 统一 Trace / Analytics DTO 出口（Stage B 已实现）

- **唯一授权出口**：`GET /api/v1/trace/tasks?format=unified`（`synodx-trace-tasks-unified/2`）与 `/api/v1/trace/timeline?format=unified` 或 `?schema=v2`（`synodx-trace-unified/2`）由 `trace_unified_dto.py`（L2）投影、`api_trace_unified_routes.py`（L6）接入；默认 `order=latest`（校验 `latest`/`asc`/`chronological` 并映射 `asc`），非法参数返 `400 invalid_trace_query`，支持 `task_key`+`run_version`，GET 零写 `.runtime/`。
- **统一身份与修订对齐**：`api_trace_unified_routes.py` 与 `dashboard_session_routes.py` 共用 actor 身份（`actor_id` + `role`）解析，确保统一任务、时间线与 `scope=task` 导出的 `visibility_epoch`/`projection_revision` 一致；任务项/时间线顶层透出非空 `projection_revision`（缺失 `None`）。
- **安全分页透传**：`pagination` 为映射时透出 `{limit, offset, total, next_cursor, has_more, drifted, drift_reason}`；`has_more` 优先布尔字段否则 `bool(next_cursor)`，`viewer` 下 `drift_reason` 仅接受封闭枚举 `{invalid_cursor, project_id_changed, filter_digest_changed, projection_revision_changed, source_revisions_changed}`，否则 `None`；无 `pagination` 时顶层 `None`。
- **语义标题归一化**：每个 Task/Span 计算非空 `semantic_title`（`<= 72` 字），按 `display_title → wp_title → task_title → slice_title → task_summary → label` 取首个有效文本并去除 Markdown 粗体/`<br>`/编号噪音，失败回退切片/角色模板；禁裸内部编码作主标签，原始编码入 `raw_ids`。
- **原生统一时间线**：`stage_tracks`/`spans`/`flows`/`cross_page_flows`/`pagination` 与结构化 `empty_state` 同响应；`viewer` 以 L2 进程内随机密钥按 `(project_id, namespace, raw_id)` 派生白名单哈希（`ep-v`/`task-v`/`flow-v`/`raw-v`/`stg-v`/`lane-v`），Span/Flow 两端（含未解析端点）同映射闭合连边，响应零原始 ID/路径/模型名/密钥泄漏。
- **阶段层级分组（真实 `dag.nodes`）**：按 `stages` → `dag.nodes`（`span_ids` 关联 `group_id`/`group_label`）→ Span/Track `stage_id` → 角色/`source_kind` 映射 → 无阶段回退 `执行时间线`（`stage_id=None`）；跨阶段 `track_id` 分阶段建泳道并保持 Span `stage_id`/`lane_id` 一致；孤儿 Span 合成中文泳道，画布零丢 Span。
- **阶段/泳道标签与回退标题**：`viewer=True` 下非规范 `stage_id`/`lane_id` 映射为 `stg-v:`/`lane-v:`，标签仅取规范中文白名单（未知回退 `执行时间线`/`执行泳道`），`role_label` 仅取受控中文白名单；`owner` 标签优先本地化 `display_label`；无时间戳 `project_stage` 回退标题仅 `owner` 区分阶段名称，`viewer` 保持通用脱敏标题。
- **`cross_page_flows` 与端点解析**：项目级非空透传；空且 `dag` 含 `nodes`/`edges` 按 `dag.nodes[].span_ids` 推导：Chrome Trace 导出仅 `state == "satisfied"` 边（余入 `unexported_edges`），UI DTO 含 `pending`/`unknown` `depends_on` 边带 `state`。端点须全节点单 Span（多/无 Span 为 `None`，不以 `node_id` 充 `span_id`）：
  - 当前页单 Span 若 `ts_ms` 非有限非负（含 `ts_ms=None`）返回 `None` 并标触及当前页，恒标 `unresolved_endpoint: true` 且翻页不重解析（合法 `ts_ms=0`/`duration_ms=0` 保留）；
  - 离页单 Span 返回候选 `span_id`（`touches_page=False`），翻页载入后两端经有限非负 `ts_ms` 校验无冲突即提升为页内 Flow。仅至少一端触及当前页的边输出，未解析端点标不可跳转、不连线。
- **Span 安全附加字段与 `viewer` 正白名单**：增补 `role_label`、`token_usage`、`model_attribution`、`evidence_refs`、`subtitle`、`task_context`。`token_usage` 仅保留 6 键，`viewer` 下 `usage_source` 限 `{runtime_reported, unknown}`；`viewer=True` 时 `model_attribution`/`evidence_refs`/`subtitle`/`task_context` 恒为 `None`，`owner` 返回裁剪归因、回执摘要与清洗后切片/WP/摘要/裁决上下文。
- **L2 唯一 `scheduling-evidence/1`（`<= 2048B`）**：由 `project_scheduling_evidence` 投影，仅当 L6 遥测按 `(source_kind, dispatch_id, attempt_index)` 核验到唯一 `scheduling_decision` 时生成；缺失决策、同 ID 异来源、同 dispatch 多 attempt 冲突或歧义一律返 `null`，禁合成回退字典冒充证据；`viewer` 剥离模型名与本地绝对路径。
- **`synodx-analytics-unified/2`**：`GET /api/v1/analytics`（`format=unified` 或 `scope=all`）由 `unified_analytics_service.py` 读同源 Trace 事实流，支持 `scope=project|all`、保留匿名记录（`dispatch_id=None`）、四元组去重（稳定身份+四态成本）、排除 `watched_exec` 非模型调用；`allowed_project_ids` 预裁剪使不可见项目不入 `projects`/`by_project`/`degraded_projects` 与总计，越权返 `403 project_access_denied`。

## 5. 物理子包 L3 Analytics 拆解与诊断分流合同

### 5.1 L3 Analytics 物理子包职责闭包
- 四态成本报告拆入 `synodx/storage/analytics/`（L3，严格 `L3 → L1/L2/L3` 零循环）：
  - `analytics_pricing_catalog.py`、`analytics_report_facts.py`、`analytics_report_strata.py`、`analytics_cost_report.py`（`build_execution_cost_report`）；
  - `analytics_semantic_titles.py`、`analytics_plan_titles.py`、`analytics_timestamps.py`、`analytics_cost_markdown.py`。`dispatch_analytics.py` 保留共享入口/re-export。

### 5.2 `scheduling-evidence/1` 与 `>16 KB` 诊断分流
- **接入点**：`execute_dispatch_subcommand` 出回执前若含合法 `dispatch_id` 且 `.runtime` 可解析，调用 `compact_dispatch_receipt_diagnostics` 按 `inline_threshold_bytes=16384`（`dump_json_bytes` 口径）分流膨胀块；`<= 16384B` 内联，非法 `decision_id` 或路径逃逸 fail-closed 保留原回执。
- **治理等价分流**：诊断膨胀块（`selection_diagnostics`、`retests`、`skipped`、`uncovered_enabled_pools`、`scheduling_decision.{uncovered_enabled_pools,skipped_preferred_models}`、`gate_summary.deselected`、`package_routing.candidates`、`allocation.{selection_diagnostics,package_routing}`）超阈值原子转存至 `.runtime/dispatch-dumps/<decision_id>.json` 并写 `diagnostics_ref`（`{runtime_rel_path, sha256, bytes}`）；
  顶层治理字段与 `allocation` 内 `tainted_families`、`exec_assignments`、`audit_assignments`、`advisory_assignments`、`unoccupied_audit_standbys` 保留；写盘失败不丢字段、不伪造引用并记 `diagnostics_offload_error`。
- **五维 `scheduling-evidence/1`（`<= 2048B`）**：产出 `selected.{pool_id, tier, origin_family}`、`capability_basis`、`policy_basis`、`family_isolation_basis`、`ranking_factors`、`reason_code`、规范化 `rejected_summary`（`[{"reason_code": str, "count": int}]`）与 `full_diagnostics_ref`；
  超预算按序裁剪 `rejected_summary` → `ranking_factors` → `capability_basis` 可选键 → `family_isolation_basis.{author_families,other_audit_families}` → `policy_basis` 可选键并置 `truncated: true`；核心超限抛 `ValueError("scheduling_evidence_core_exceeds_budget")`；禁改写 `full_diagnostics_ref.runtime_rel_path` 或截断 `sha256`/`decision_id`/`effective_policy_digest`。
- **分层裁剪与精确往返**：L5 与 L2 `project_scheduling_evidence` 的 `truncated` 各自独立（允许 L5 `true` 而 L2 `false`）；跨层往返断言 `decision_id`、`role_slot`、`selected.{pool_id, tier, origin_family}`、`policy_basis`（合法标量/映射键）、`family_isolation_basis.disjoint_proven`、`reason_code`、规范化 `rejected_summary` 与 `full_diagnostics_ref`。

## 6. 四阶段闭环任务时间线合同

- **四阶段闭环与审监回执回填**：时间线按 `plan` → `execute` → `audit` → `verify`/集成聚合。审监 Span 无 JSONL 遥测仅从同请求目录非符号链接 `dispatch-receipt/1` 回填时间（`evidence_renewal.recorded_at` 回退 `last_invoked_at`，由 `execution.duration_ms` 推 `ts_ms`）、`origin_family`/`tier`、`token_usage` 与四态成本；缺时间保持 `None`；符号链接/越界路径及 `dispatch_id` 冲突 fail-closed 忽略。
- **方案阶段强门禁**：调用 `check_plan_approval_gate` 校验 `plan_sha256`、`base_commit`、`receipt_digest`、`open_blocker_ids == []`、`superseded_by is None`、Blind R1 与 `viewer` 隔离全部通过（`ok is True`）后拼接已批准方案根节点与已封轮 R1/R2 审监节点，产出时序相容的 `satisfied` `triggers` 边；任一失败保持 `unknown` 且无 `satisfied` 触发边。
- **诚实依赖边与导出边界**：`depends_on` 边仅在上游已完成且 `src_finished_ts_ms <= dst_ts_ms` 时标 `satisfied`，否则按未完成/时间戳缺失或逆序标 `pending`/`unknown`。`pending`/`unknown` 仅在统一 UI DTO 的 `flows`/`cross_page_flows` 投影带 `state`；Chrome Trace 导出仅 `state == "satisfied"` 边，余入 `unexported_edges`。并行或逆时间审监（`from_finished_ts_ms > to_ts_ms`）绝不伪造 `satisfied` `produces` 边（仅显式消费且时序相容时输出）。
- **列表指标与评审计数**：任务列表透传 `duration_ms`（缺失回退 `observed_duration_ms`）与非负整数 `span_count`，`semantic_title` 去模板前缀；计划评审详情规范为非负整数 `r1_count`/`r2_count`/`required_seat_count`，保持 Blind R1 与 `viewer` 脱敏。
