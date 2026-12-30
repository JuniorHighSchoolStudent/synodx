# 审监能力路由、同源零票权顾问预检与离线打包上下文合同

- **范围**：定义 Layer 2 `audit_capability_policy` 真实 11 键 Schema、审监执行器 `ask` 能力边界解析、按 `audit_purpose` 的零品牌硬编码选路、离线 Git 确定性打包与溢出升档门禁、v2 短缺快照对称复算、探测预算/7 天 TTL 贯通、同源 0 票权付费顾问成本上限及并发审监波次子命令 `audit-wave`。
- **维护责任 / 权威**：从属 [docs/design.md](../../design.md#7-调度与恢复合同) 与 [AGENTS.md](../../../AGENTS.md)，由调度器合同维护者更新。
- **状态**：有效（11 键 Schema 与 `user_selection_policy.py` 当前实现逐键一致；审监默认 `eager_background_probe=False`、7 天默认 TTL、同源 0 票权付费顾问 20% 成本上限与显式 `HOLD` 均已实现）。
- **来源**：`synodx/policy/routing/user_selection_policy.py`、`synodx/orchestration/dispatch/dispatch_executor_profile.py`、`synodx/orchestration/dispatch/dispatch_prompt.py`、`synodx/interfaces/cli/dispatch_audit_wave.py`、`synodx/interfaces/cli/dispatch_command.py`。

## 1. Layer 2 `audit_capability_policy` 唯一真实 Schema（11 键）

`user_selection_policy.py`（`default_audit_capability_policy()`、`normalize_audit_capability_policy()`、`resolve_audit_capability_requirement()`、`evaluate_overflow_readonly_promotion()`）定义 `audit_capability_policy` 并在 `layered_config_manager.py` 中注册为 `PROJECT_ONLY` 字典字段，纳入 `effective_policy_digest`：

| 配置键 | 允许类型 / 取值范围 | 默认值 |
|---|---|---|
| `default_context_mode` | `"auto"` / `"inline"` / `"packaged_repo"` / `"readonly_repo"` | `"auto"` |
| `formal_seat_tool_access` | `"any"` / `"readonly_repo"` | `"any"` |
| `advisory_seat_tool_access` | `"inherit"` / `"any"` / `"readonly_repo"` | `"inherit"` |
| `packaged_context_max_bytes` | 整数 `4096..10485760` | `196608`（192 KiB，`DEFAULT_PACKAGED_CONTEXT_MAX_BYTES`） |
| `packaged_context_max_files` | 整数 `1..200` | `20` |
| `allow_attachment_offload` | 布尔 | `true` |
| `max_wave_overflow_reroutes` | 整数 `0..16` | `4` |
| `audit_auto_failover_enabled` | 布尔 | `true` |
| `audit_max_failover_attempts` | 整数 `0..3` | `1` |
| `audit_lazy_reprobe_on_config_changed` | 布尔 | `false` |
| `allow_auto_overflow_to_readonly_repo` | 布尔 | `true`（本切片在单席 `_resolve_audit_attempt_context` 与波次 `_try_wave_failure_recovery` 阻断自动升档；波次未启动 `hold` 槽位释放与工作区预检 `_maybe_promote_overflow_to_readonly` 按切片 2A-2a-2 / 2A-2b 渐进接入） |

- **Schema 逐键核对**：上表 11 键与 `user_selection_policy.py` 当前实现 100% 一致；传入 `None` 返回默认字典，非映射、未知键（`audit_capability_policy_unknown_field`）、显式 `null` 或非法取值均 fail-closed 拒绝（`audit_capability_policy_invalid`）。
- **SSOT 与归一化边界**：Layer 4 打包构建器（`dispatch_prompt.build_packaged_repo_context`、`working_tree_audit.build_working_tree_packaged_context`）共享 `DEFAULT_PACKAGED_CONTEXT_MAX_BYTES = 196608` 默认值；Layer 6 `_audit_capability_policy()` 统一经 `normalize_audit_capability_policy()` 归一化。
- **统一溢出谓词**：Layer 2 `evaluate_overflow_readonly_promotion()` 恒返固定 4 键 `{"applicable", "is_auto_escalation", "allowed", "reason"}`，仅 `requested_context_mode == "auto"` 且 `effective_context_mode == "packaged_repo"` 时 `applicable=True`，已有 `readonly_repo` 下界时 `is_auto_escalation=False`。
- **单席与波次防误升档**：单席已有只读下界溢出时免预算浅拷贝重绑至 `readonly_repo` 并 fail-closed 复检 `p_err2`；波次 `_try_wave_failure_recovery` 以治理否决（`_NON_FAILOVER_STATUSES`/`_NON_FAILOVER_INVALIDATION_REASONS`）为最高优先级，显式识别上游 `overflow_to_readonly_repo_blocked` 并去重记规范原因。
- **波次三态启动、停止证明与顾问排除**：`audit_wave_execution` 严格按 `bool` 透传/投影三态 `process_spawned` 并持久化至 `failover_attempts`；三态解析横跨 `outcome`、`payload` 与 `payload.execution`，仅统计严格 `bool`，任意层级出现 `True`/`False` 冲突时归为 `None`（未知，不授权未启动槽位释放），`qualified_stop_proven is True` 与治理否决最高优先级保持不变；只读下界溢出免预算一次重排（确认未启动时 `exclude_profile=False`）；`audit_wave_seat_selection` 同步消费 `advisory_role` 排除集合。
- **顾问 `hold` 告警与终态汇总**：`_record_advisory_warning` 仅在短缺模式且顾问为 `explicit_required`/`shortage_required` 时追加 `shortage_advisory_required_failed`，可选顾问 `hold` 恒记录可见 `advisory_warnings` 且不污染短缺原因；`_finalize_wave_results_impl` 经 `_apply_advisory_finalization` 对缺席或 `hold` 的必需顾问延期并保留规范归因，同时维持已派发 `explicit_required` 终态 `failed` 与 `optional` `hold` 的 0 票权非阻断语义。
- **波次返回路径原子 `hold` 转换与逐席隔离**：`audit_wave_dispatch_loop` 对带 `Mapping` `payload` 且确认未启动、无治理否决的策略阻断溢出经 `atomic_write_json` 原子覆写暂存回执并转 `hold`，释放并发槽位并回填 4 字段追踪身份；暂存写入遇 `OSError` 挂 `_hold_persist_failed` 仅隔离该席、跳过恢复与发布、清空 `receipt` 且不中断同批兄弟席（必需顾问仍保留延期语义）；付费顾问结算复用三态并在 `True`/`False` 冲突时保守计费。
- **波次异常路径纯函数 `hold` 产出**：`audit_wave_execution._audit_exception_outcome` 零磁盘 IO，仅在 `overflow_to_readonly_repo_blocked` 且严格 `_process_spawned is False` 时输出 `status='hold'`、规范 `reason` 及 4 字段追踪身份（`attempt_idx=0` 归一化为 `1`）。
- **`hold` 回执字段与短写安全持久化**：返回与异常路径共享 `status`/`error_code`/`reason`/`process_spawned`/4 字段与 `failover_attempts`，异常路径额外合成 `execution.{error_code,process_spawned,duration_ms}` 与可选时间戳；`_atomic_write_new_json` 循环写全字节防短写，持久化失败挂 `_hold_persist_failed`（跨卷发布与工作区预检见 2A-2a-3 / 2A-2b）。
- **默认值与 11 键升级双摘要合同**：`selection_policy_evaluator.py` 与 `config_governance_digest.py` 均以“完整归一化字典整体等于默认”决定是否省略 `audit_capability_policy`，因此选择摘要与 `effective_policy_digest` 遵循：
  - ① 省略整个策略（或全部键等于当前 11 键默认）：两项摘要零漂移（`_BASE_POLICY_DIGEST` 不变）；
  - ② 其他字段非默认且省略 `packaged_context_max_bytes` 或 `allow_auto_overflow_to_readonly_repo`：归一化字典含当前默认键值，跨版本升级后两项摘要有意 fail-closed 变化；
  - ③ 显式声明 `{"packaged_context_max_bytes": 65536}`、持久化含 `65536` 的旧版完整 10 键默认字典或显式声明 `{"allow_auto_overflow_to_readonly_repo": false}`：两项摘要变化（注：含 `196608` 的 10 键默认字典升级至 11 键后归一化等于当前默认，两项摘要不变）；
  - ④ 显式声明 `65536` 且同时含其他非默认字段在同版本下保持确定，跨 10→11 键升级后因新增第 11 键进入归一化字典而变化。
- **失配与预算约束**：摘要变化的既有回执由 `plan_policy_digest_mismatch` fail-closed 要求重验/重审，运行中 attempt 保持冻结配置（`policy_drift` 拦截）；`snapshot_bytes + diff_bytes ∈ (65536, 196608]` 仅保证构建器本身不溢出，最终是否升档仍受完整提示与执行器预算约束。
- **支持审监用途（`VALID_AUDIT_PURPOSES`）**：`general`、`plan_review`、`architecture_review`、`spec_contract_audit`、`diff_review`、`repo_audit`、`cross_family_second_opinion`；其中 `plan_review`、`architecture_review`、`spec_contract_audit`、`cross_family_second_opinion` 属于 `INLINE_FIRST_AUDIT_PURPOSES`。
- **执行器 `ask` 能力边界诚实解析**：`dispatch_executor_profile.py`（`validate_readonly_tool_access()`、`resolve_sensitive_read_isolation()`、`resolve_executor_execution_style()`）统一合并执行器基线与 `mode_overrides.ask`，精确区分：
  - `tool_access`（ask 侧）：`"none"` / `"readonly_repo"`（未声明兼容态标 `legacy_unspecified`）；
  - `execution_style`：`"packaged_context_only"` / `"packaged_context_patch_apply"` / `"interactive_tools"`（未声明标 `"unspecified"`）；
  - `sensitive_read_isolation`：`"enforced"` / `"unverified_host_user"`（`tool_access == "none"` 时不适用）。
- **审监波次辅助子包分工**：`synodx/interfaces/cli/dispatch_audit_wave.py` 将选席、子集规划、执行、预检、短缺重绑/恢复/派发与派发循环辅助函数委托给 `synodx/interfaces/cli/audit_wave_{seat_selection,subset_planning,execution,preflight,shortage_rebind,shortage_recovery,shortage_dispatch,dispatch_loop}.py`。

## 2. 能力路由、同源 0 票权顾问与 v2 短缺快照

| 审监角色 / 场景 | 能力要求与路由规则 | 不变量 |
|---|---|---|
| `INLINE_FIRST` 正式席（`plan_review` 等） | 与作者/起草方 `origin_family` 互不相交的独立席位在干净隔离上下文执行；默认 `tool_access >= any`，优先 `inline` 冻结材料 | 严禁品牌硬编码；禁止复用作者对话历史或跨席串扰 |
| `repo_audit` / `diff_review` 正式席 | 按每个 WP 写集、污染家族与实时可用池动态选席；可按策略与预算在 `packaged_repo` 与 `readonly_repo` 间路由 | 仅 `readonly_repo` 调用触发完整 Git 零篡改门禁 |
| `ADVISORY-*` 0 票权同源顾问席 | 作者/起草方同源家族自动排除出正式投票席，仅以 `voting_weight: 0`、`advisory_only: true` 参与；受 `advisory_seat_tool_access` 与 `pool_allowed_roles` 约束 | 永不进正式席、不替补法定席、不稀释法定人数、不豁免 `strict_hold` |

- **同源 0 票权付费顾问成本硬上限**：同源顾问与正式拓扑统一评估；付费顾问成本必须满足 `advisory_paid_cost_cap_ratio`（默认 `0.20`）乘以正式执行+正式审监成本 `(c_e + Σ c_r)` 的硬上限，恰达上限放行、免费顾问恒合规；超限优先免费或合规替代，必需顾问无合规替代时显式 `HOLD`（`advisory_paid_cost_cap_exceeded`）且不更新任何欠额。算法口径以 [selection-and-cost.md](selection-and-cost.md) 为 SSOT。
- **v2 短缺能力快照对称复算**：当审监短缺涉及能力上下文时，短缺快照置 `schema_version: 2`（无能力上下文保持 `schema_version: 1`），显式绑定审监能力需求、`effective_policy_digest` 与精确 `tainted_families`，由 `dispatch_governance_gate.py` 对称复算核验 `effective_quorum`、降级席位与顾问边界。
- **审监探测预算与默认姿态**：
  - `_select_audit_seat_auto()` 与 `audit-wave` 均默认 `eager_background_probe=False`，经 `_should_eager_background_probe(args, effective)` 透传，仅显式 `--probe-all-pools`、`--refresh-stale` 或显式正 `--probe-budget` 时 eager；
  - 两个入口均通过 `with_dispatch_evidence_defaults()` 贯通 7 天默认证据 TTL（禁止 `expires_at=None`）；
  - P2/P3 探针按当前活跃 `audit_roles`、能力档位、`tool_access` 与 `pool_model_controls` 过滤，避免无关模型或低档模型的同步探针污染（生命周期细则见 [probe-lifecycle.md](probe-lifecycle.md)）。

## 3. 确定性离线打包上下文与三类独立预算

`dispatch_prompt.py` 按 `base_commit..code_anchor_commit`（兼容根提交 `diff-tree --root`）采集确定性 Git 上下文并绑定至 `prompt.sha256` 与 `materials[]`，三类预算严格分立：

1. **打包与内联预算**（`packaged_context_max_bytes`、`packaged_context_max_files`）：在预算内且无禁入二进制时优先内联 `packaged_repo` 上下文。
2. **执行器附件卸载预算**（`allow_attachment_offload` + 执行器档案 `attachment_delivery.{max_attachment_bytes,max_total_attachment_bytes,max_attachment_count}`）：内联超限时按执行器声明的附件上限确定性卸载，超限 fail-closed 不降级。
3. **波次溢出升档与故障转移预算**（`max_wave_overflow_reroutes`、`audit_auto_failover_enabled`、`audit_max_failover_attempts`）：打包超限或命中二进制时自动升档需求至 `readonly_repo` 并按波次溢出重选预算重选独立读仓席位；无合格读仓席位返回结构化 Hold 诊断。

## 4. `audit-wave` 并发审监波次与兄弟隔离

- **作者污染溯源（`--author-receipt`）**：单席 `dispatch` 与第 31 个统一 CLI 子命令 `audit-wave` 均支持传入作者派发回执，自动校验 `wp_id`（兼容 `trellis_package.wp_id` 与 `__integration__`）并注入全部 `author_families`；`--author-family` 逗号拼接标记经 `normalize_family_tokens()` 规范化与严格校验。
- **入口默认、TTL 与选席一致性**：`audit-wave` 组合同样使用 `with_dispatch_evidence_defaults()` 填充 7 天默认证据 TTL、经 `_resolve_probe_budget()` 有界预算（默认 `probe_budget_per_dispatch=4`）与 `_should_eager_background_probe` 默认 `False` 调用 `select_seats()`；波次席位选择复用完整拓扑成本、20% 付费顾问上限与逐席竞争集导出，必需顾问超限时显式 Hold 不静默降级。
- **仓外暂存与兄弟隔离**：各并发席位输出先落盘至仓外临时目录 `coop-wave-attempt-*`，全部校验通过后原子发布至目标路径，消除并发兄弟输出污染 `audit_workspace_mutated` 只读快照。
- **有界瞬态故障转移与单席短缺重算**：仅对经 `qualified_stop_proven` 证实停止的瞬态失败（含随机模型内容拒答 `stop_refusal`）在 `audit_max_failover_attempts` 预算内重选，严禁对 `readonly_violation`、`observed_model_mismatch`、`cancelled` 等治理违规静默故障转移；单席失效致异族不足时固定在途/已成功席位执行全量短缺重算并原子写回波次回执。
- **物理子包分工**：`dispatch_audit_wave.py` 拆出 4 个 L6 `synodx/interfaces/cli/audit_wave_{validation,artifacts,advisory_plan,failover}.py`（波次校验、产物发布、顾问计划与瞬态故障转移）；`dispatch_seats.py` 拆出 5 个 L4 `synodx/orchestration/dispatch/seat_{selection_diagnostics,probe_simulation,probe_cooldown,free_first_probe,coverage_probes}.py`（选席诊断、探测模拟、冷却、免费优先与覆盖探针规划），并保留旧签名入口与 `SeatProbeDeps` 显式依赖注入。
- **未提交工作区自举异族审监与临时沙箱隔离**：`working_tree_audit.py` 与 `dispatch_working_tree_runner.py` 支持 `--working-tree` / `--working-tree-audit` 按 `HEAD` 加声明 `write_set` 实时字节计算确定性 40 位快照锚点并自动暂存审监回执，串联多席跨家族法定人数审监并校验审监前后工作区零漂移；`ephemeral_worktree.py` 支持 `--ephemeral-worktree` 在含未提交改动的仓库中创建带脏覆盖层的分离 Git Worktree 沙箱，仅在验证通过、严格落于声明 `write_set` 内且宿主文件 CAS 无并发冲突时原子回写补丁。
- **L4 执行器档案与移动尝试子包分工**：`dispatch_executor_profile.py` 拆分为 `synodx/orchestration/dispatch/executor_profile_{primitives,capabilities,env_paths,resolution,boundaries}.py`（原语/能力/环境与路径/解析/边界五个单一职责物理子模块），`mobile_task_bridge_attempts.py` 拆分为 `synodx/orchestration/mobile/mobile_attempt_{usage_agg,telemetry,lifecycle}.py`（用量聚合/遥测/生命周期三个单一职责物理子模块），并保留原文件作为薄兼容门面。
