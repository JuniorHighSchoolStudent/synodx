# 级联免费优先调度合同

- **范围**：定义 Layer 2 `cascade_routing_policy` 配置 SSOT、自然下限与额外免费试跑双下限隔离、`free_first_weighted` 统一成本容忍带与欠额评估、按 `task_trait` 隔离的熔断与半开恢复、执行入口默认探测预算、确定性验证驱动单调升级及写集安全 Diff-Aware 交接。
- **维护责任 / 权威**：从属 [docs/design.md](../../design.md#7-调度与恢复合同) 与 [AGENTS.md](../../../AGENTS.md)，由调度器合同维护者更新。
- **状态**：有效（既有级联免费优先基线已合入主线并经跨家族审监验证；统一成本容忍带、时间衰减欠额、全入口 `task_trait` 透传、顶层遥测一致投影与执行席跳过归因通道隔离等协同条款均已实现）。
- **来源**：`synodx/orchestration/dispatch/dispatch_seats.py`、`synodx/interfaces/cli/dispatch_command.py`、`synodx/policy/routing/user_selection_policy.py`、`synodx/policy/allocator/capability_discovery_allocator.py`、`synodx/storage/analytics/analytics_telemetry_write.py`、`synodx/policy/allocator/allocator_selection_diag.py`、`synodx/policy/quorum/roster_audit_diagnostics.py`。

## 1. 核心目标与配置 SSOT

前沿模型负责拆包与规范边界，调度器按成本与能力下限执行级联路由（Cascade Routing）：在可验证的拆解工作包上优先尝试零成本执行席（`EXEC-E3`，`credit_multiplier == 0.0`），仅在调用失败或确定性验收失败后单调升级至付费执行席（`EXEC-E2` → `EXEC-E1`）。

- **唯一配置源（Layer 2 SSOT）**：
  - `user_selection_policy.py` 维护 `DEFAULT_TRAIT_MIN_EXEC_RANKS`、`HARD_FLOOR_TRAITS`（`core_architecture`、`high_risk_contract`，不可降至 rank 3 以下且禁止加入免费试跑列表）与 `default_cascade_routing_policy()` / `normalize_cascade_routing_policy()`；
  - `layered_config_manager.py` 将 `cascade_routing_policy` 注册为 `PROJECT_ONLY` 字典字段，支持按 `trait_min_exec_ranks` 增量合并及传 `None` 恢复单个 trait 默认值；
  - `dispatch_analytics.py:resolve_telemetry_project_id()` 为唯一规范项目身份入口；省略默认字段与显式传入默认值产出一致摘要；未知键、非法类型、越界阈值与降级硬底线一律 fail-closed 拒绝。
- **顾问席法定人数与 ACL 归属**：默认 0 票权顾问席启用开关、法定人数、付费成本上限与源池角色 ACL 归属协作评审合同（详见 [角色分离、法定人数与独立审监合同](../collaboration/index.md)）。
- **选席辅助子包分工**：`synodx/orchestration/dispatch/dispatch_seats.py` 将目录/目标、证据/配额、分配执行、覆盖运行时与选择上下文辅助函数委托给 `synodx/orchestration/dispatch/seat_{catalog_and_targets,evidence_and_quota,allocation_runner,coverage_runtime,selection_context}.py`。

## 2. 自然 `E3` 下限、额外免费试跑与统一目标函数（`implemented`）

`resolve_cascade_floor_plan()` 对每个工作包独立输出两条能力下限，严格区分**自然 `E3` 下限**与**额外免费试跑通道**：

| 场景 / 下限字段 | 适用 trait 与候选 | 约束不变量 |
|---|---|---|
| 自然 `E3` 下限（`baseline_min_rank == 1`） | `test_scaffold`、`fixture_generation` 等默认基线即允许 rank 1 的工作包 | 常规通道与零成本通道均满足 rank 1，按 `cost_balance_mode` 优先免费候选 |
| 额外免费试跑（`baseline_min_rank == 2`, `free_trial_min_rank == 1`） | `domain_module`、`adapter_integration` 等常规需 `EXEC-E2` 的工作包 | 仅精确零成本候选（`credit_multiplier == 0.0`）可借 `free_trial_min_rank=1` 试跑；付费低档 `EXEC-E3` 严禁越界入选 |

- `free_trial_min_rank == 1` 仅在 `free_first_weighted`、`auto_escalate=True`、无显式覆写、非硬底线、基线未升至 rank 3、trait 在 `free_first_try_traits` 且试跑预算未耗尽时生效。
- **抗字数悖论**：结构化工作包进入免费试跑通道时抑制仅由长规范字数触发的误升档，但不放松任何硬底线、显式复杂度/角色或升级后下限。
- **免费优先与统一完整拓扑目标**：`free_first_weighted` 下保留 $c_e = 0$ 免费执行桶硬优先，免费桶与付费桶统一采用完整拓扑成本与三模容忍带：
  - 完整拓扑有效成本 $C_{\text{total}} = C_{\text{formal}} + C_{\text{adv}}$ 覆盖执行席、正式审监席与顾问席，算法细则以 [selection-and-cost.md](selection-and-cost.md) 为 SSOT；
  - `free_first_weighted` 免费桶与付费桶均套用默认 `cost_tolerance_ratio = 0.05`、`cost_tolerance_abs = 0.0` 的成本容忍带；`cost_first` 仅保留精确最小完整成本；`weighted_then_cost` 在全部合规可行拓扑中先最大化欠额覆盖再最小化成本；
  - 带内按时间衰减因子 $0.5^{\Delta t / \text{half\_life}}$ 与持久化按角色域欠额 $D_p(t)$ 均衡选池，半衰期 `deficit_decay_half_life_sec` 默认 `86400s`、裁剪上限 `deficit_clamp_max` 默认 `2.0`；付费 0 票权顾问受 `advisory_paid_cost_cap_ratio`（默认 `0.20`）硬上限约束，逐席写账按实际 `eligible_competing_pools_by_seat[role]` 执行（见 [selection-and-cost.md](selection-and-cost.md)）。
- **同名异价与仅免费时的未知费用**：不同池的同名模型分别定价。同家族的不同池不算异族。只允许免费时，费用 `unknown` 不合格，不得按 `0` 放行。`cost_balance_mode` 优先于旧 `ranking_preference`。项目倍率 `0.0` 只表示本项目计量口径。
- **执行入口默认探测预算与幸存者锁定消除**：执行入口默认 `probe_budget_per_dispatch = 4`，`--probe-budget` 与 `--probe-all-pools` 同时给出时 fail-closed 报错；不再以 0 预算起跑，避免合格免费/低档池长期不可见形成的幸存者锁定。`_should_eager_background_probe()` 默认 `False`，仅在显式 `--probe-all-pools`、`--refresh-stale` 或显式正 `--probe-budget` 时启用后台覆盖探针；其余遵循懒探测与预算内单飞半开恢复（见 [probe-lifecycle.md](probe-lifecycle.md)）。
- **全入口 `task_trait` 透传**：执行、工作包、波次、选席、分配、遥测、熔断与候选统计统一透传 `task_trait`（显式 CLI 优先，其次回执/Trellis 推断）；免费试跑熔断按 `task_trait` 隔离历史样本，`_candidate_trait_stats()` 将调用成功 `ok` 与确定性验收 `verification_ok` 分离统计，`verification_ok=None` 时不冒充确定性验收通过。
- **顶层遥测一致投影**：`dispatch_analytics.py` 与 `synodx/storage/analytics/analytics_telemetry_write.py` 支持显式顶层 `task_trait` 与严格三态 `verification_ok`（`True` / `False` / `None`，非布尔显式值 fail-closed 拒绝）投影：
  - 显式顶层参数优先于嵌套 `scheduling_decision` 同名字段，并同步至记录内嵌套 `scheduling_decision` 副本（不篡改调用方原 dict）；缺省时从嵌套记录无损提取到顶层；
  - `verification_ok=None` 时顶层省略该键，绝不伪造为 `True`；嵌套缺省同样省略；历史仅含嵌套字段的遥测记录读取端仍无损兼容。

## 3. 按 `task_trait` 隔离的熔断与半开恢复

`evaluate_free_trial_circuit()` 仅作用于精确零成本试跑候选，按 `(project_id, pool, model, task_trait)` 基于遥测历史样本独立评估：

- **状态流转**：`closed` → 样本数达到 `circuit_min_samples` 且经 `verification_ok`（缺省回退调用成功 `ok`）计算的失败率触发阈值时转 `open`（跳过免费试跑，直达 `baseline_min_rank`）；达到 `circuit_half_open_cooldown_sec` 冷却到期或实时 `executor_fingerprint` 变更时转 `half_open` 允许探活恢复。熔断半开仍基于遥测窗口的确定性评估；探测层单飞半开锁仅覆盖探测重试（见 [probe-lifecycle.md](probe-lifecycle.md)），不改变熔断状态机。
- **探测过滤与免费优先一致**：`dispatch_seats.py` 将熔断评估与配额可分配性解耦，覆盖探针跳过已熔断免费候选并在跳过/Hold 诊断中保留 `free_trial_circuit_open`；候选评估同时遵守 `pool_model_controls` 禁调/白名单与 `default_auto_call` 池绑定规则。
- **执行席跳过归因通道隔离**：`synodx/policy/allocator/allocator_selection_diag.py` 在 `filtered_out` 增量标注 `"channel": "exec" | "audit"`（按候选权限/证据特征判定，未知通道不标注）；
  `synodx/policy/quorum/roster_audit_gates.py` 与 `synodx/policy/quorum/roster_audit_diagnostics.py` 消费 `filtered_out` 与历史 `filtered_candidates` 时，仅当已选席位全部属于执行通道（`selected_channels == {"exec"}`）才过滤显式 `"channel": "audit"` 行的 `tier_mismatch` 噪声；真实执行档位不足、纯审监、混合派发、历史无通道行、未知席位选择及跨池同名模型归因（按 `(pool, model)` 独立归集）均完整保留。
- **完成时间基准**：未显式指定 `--now-ts` 时以执行与验证完成时间入账，避免长耗时任务提前耗尽冷却窗。

## 4. 单调升级、验证停止证明与写集安全交接

- **严格单调升级**：免费 `EXEC-E3` 失败耗尽试跑预算后关闭免费通道并推进至 `baseline_min_rank`（`EXEC-E2`）；`EXEC-E2` 失败后同步将 `current_min_rank` 升至 `3` 且收窄 `eligible_exec_roles` 为 `('EXEC-E1',)`，绝不回落低档；`EXEC-E1` 失败即终态；`not_started` 不记失败、不耗预算、不污染作者家族。
- **验证失败与冷却解耦**：仅在调用语义成功时执行显式 `--verify-cmd`；验证失败默认触发能力升级而不触发基础设施冷却，遥测分列 `invocation_ok`、`verification_ok`、`exit_code` 与 `task_trait`，验收通过与调用成功分别举证。
- **进程树停止证明与写集快照交接**：显式验证在独立进程组运行，超时递归清理后代进程树并校验退出；未证明停止时置 `qualified_stop_proven=False` 阻断升级与释放 claim。升级交接摘要在 `handoff_max_chars` 内对超长验证输出执行非对称头尾截断（约 `25%` 头部命令/首错 + `75%` 尾部异常栈，保留关键诊断并抑制二次历史膨胀）；升级前按真实 Git 根采集前后快照，写集不可验、出现 `ignored_overflow` 或存在写集外变更时一律 fail-closed（`escalation_snapshot_unverifiable` / `escalation_writeset_polluted`），严禁 `git reset`/`git clean`。
- **升级写集字节码狭义豁免**：仅从 `ignored_entries` 差分豁免 gitignored `__pycache__/*.pyc|*.pyo` 副产物，已跟踪、暂存、未忽略、非字节码文件及 `ignored_overflow` 仍严格 fail-closed，且显式 `--verify-cmd` 缺省设置 `PYTHONDONTWRITEBYTECODE=1`。
