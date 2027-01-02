# 工作流协同设计与编码前置方案交叉评审合同

- **范围**: `docs/design.md` §8.5(工作流推荐、协同设计与多方评审)、`plan-review`编码前置跨家族门禁与 §11 判据 #31–#34。
- **维护责任 / 权威**: 从属 [docs/design.md](../../design.md#85-工作流推荐协同设计与多方评审) 与 [AGENTS.md](../../../AGENTS.md), 由协作评审层维护者更新。
- **状态**: 有效。`plan-review` 与分级门禁已实现。S3/S2 自动分级仍按批次验收（`planned`）。`2R+1S` / `SUP` / `advisory_plus_1r1s` 只属于旧合同兼容分支（`legacy`）。
- **来源**: `synodx/orchestration/plan_review/plan_cross_review_engine.py`、`synodx/policy/plan_review/{plan_cross_review_policy,working_tree_quorum_rules}.py`、`working_tree_audit.py`、`handshake_evidence_verifier.py`、`dispatch_working_tree_{scope,runner}.py`、`store_plan_cross_review.py`。
- **图示**: [请求到派发](../../diagrams/03-request-to-dispatch.svg)、[执行与握手](../../diagrams/04-execution-and-handshake.svg)。席位总表见 [index.md](index.md)。

## 1. 新版内容评审主线（优先于旧法定人数）

新项目 `s1_review_mode="dual_s1_or_mixed"`。重大方案与重大工作区审监优先 2×异族 S1 纯 `REVIEW`；缺第二席合格 S1 时为 1×S1+2×S2，三席都投内容票，监督票不计入。0 票权顾问不顶正式席。

| 级别 | 产品预设 | 代码开关 |
|---|---|---|
| L0 | 确定性验证，无模型席 | 每次变更都跑 |
| L1 `routine` | 单名异族轻审（支持 `free_s1_first` / `s2_only` / `free_s1_only`） | 单席显式 `min_formal_seats=1`；可配 `l1_tier_policy` 与 `l1_allow_paid` |
| L2 `milestone` | 单名异族深审（支持 `free_s1_first` / `s2_only` / `free_s1_only`） | `milestone_enabled=true` 且 `milestone_min_formal_seats=1`；可配 `l2_tier_policy` 与 `l2_allow_paid` |
| L3 | 最终快照 Lookback + S1 双轮 | 未达标即停 |
| 重大方案 | `dual_s1_or_mixed` 全套 R1+R2 | 入口默认 `review_scope="major"` |

- **单席与档位门控**：新版 `dual_s1` / `dual_s1_or_mixed` 下，即使顶层 `strict_hold` 启用，嵌套 `on_disagreement` 配合显式席数 `1` 即可运行单席纯 `REVIEW`（仅 `legacy` 模式下 `strict_hold`/`hold` 抬回至少 2 席；嵌套 `always` 仍要求多席交叉评审）。单席拒绝 `SUP-only`、未知角色和零票顾问。`free_s1_first` 在 L1/L2 均优先零倍率（`0.0`）异族 S1、其次 S2，并拦截付费或未知费用的 S1 溢出；`allow_paid=false` 时未知费用候选一律不合格。
- **任务聚合继承（`task_id`）**：`plan-review run --task-id` 与 `coop_review_plan(task_id=...)` 将大任务 `task_id` 持久化于冻结方案记录与 `plan-approval-receipt/1`，跨 `supersedes` 与 `action=resume` 自动继承，不一致显式拒 `plan_task_id_mismatch`。
- **旧合同兼容分支（`legacy`）**：缺字段或显式 `legacy` 时，`allocate_plan_review_quorum` 仍分配只读 `tier_s1`，并可走 `advisory_plus_1r1s` 的 0 票顾问。`major` 保持 `REVIEW+SUP`。这不是新版推荐默认。旧回执不按新档位重解释；未升级端拒收新短缺回执。

多文件架构改造、协议或安全边界变更，以及 `require_plan_review:true`，编码前走：

```text
freeze (semantic-anchor/1) → start-r1 → Blind R1 → seal-r1
  → Cross-Review R2 → finalize (plan-approval-receipt/1) → check-gate
```

- **锚点**：`freeze` 绑定 `plan_id`、`plan_sha256`、`base_commit`、`write_set`、`tainted_families`、`required_seats`、`cross_review_mode`（`always` 防降级）。修订只能冻结后继并声明 `supersedes`，不得改写历史原件。
- **策略摘要**：冻结正文用独立元数据行写 64 位 `effective_policy_digest`。行尾附注导致 `plan_policy_digest_mismatch`。
- **防多数覆盖**：`tainted_families` 不能坐正式席，只能经 `submit-advisory` 走 0 票通道。未闭合 Blocker 或 Major 不能被多数票盖过。
- **机械门禁**：`plan-review check-gate`、`dispatch_governance_gate.py` 与 `verify_handshake_plan_approval_gate` 核验批准回执、摘要与 `base_commit`。`coop_handshake_offer(kind="wp_delegation")` 缺回执时拒 `blocked_by_plan_review`。策略不可读则 `governance_policy_unverifiable`。
- **一键两轮**：`coop_review_plan`、`plan-review run`、`POST /api/v1/plan-reviews/run`。已导入项目默认 `require_plan_review:true` 与 `plan_cross_review_mode:"always"`。`validate_architecture_external_priors` 要求 `community`、`openai`、`google`、`anthropic`、`deepseek` 五类先验，缺则 `missing_architecture_external_priors`。
- **选席**：`automated_plan_review_runner.py` 排除 `author_family`。新版按上表分配纯 `REVIEW`。`REVIEW-1` 必须是 S1。失败执行者、作者和其他正式席家族排除后，原家族合格模型可补位。`s1_replacements` 按 `r1`/`r2` 记录换家族。缺席返回 `blocked` 与 `missing_seats`，不签发批准。
- **收件**：R1/R2 按完成顺序入账。盲审期只显计数。失败席按原等级、只读、配额与家族替补一次。顾问不计票。`wait_seconds` 默认 180（0–240）；超时返回 `running`。`action=resume` 只补缺席，不改已封 R2。
- **向上升级**：显式 `milestone` 在策略未启用时，配置锁内先于账本拒绝（`milestone_policy_disabled`）。写集缺失、越界、超文件上限、命中 `protected_paths`、`REVIEW_SCOPE_CORE_GATE_PATHS` 或目录前缀时升为 `major`。文件上限缺省 8（L1）与 24（L2）。
- **全消费方**：`plan_review_scope_binding.py` 校验角色构成、`(origin_family,capability_tier)`、实时写集与单调格 `routine < milestone < major`。`dispatch`、握手、波次校验、`gate_plan_and_policy`、Desktop `ExitPlanMode`、CLI `check-gate` 与 Trace 使用同一覆盖规则。
- **工作区**：`coop_review_working_tree` 与 `dispatch --working-tree-audit` 接受 `major`/`milestone`/`routine`；CLI 省略 `--review-scope` 且无高风险 trait/元数据时按最小必要分级解析（受保护/核心门禁/目录前缀仍升 `major`）。
- **工作区回执与恢复**：`advisory_seats_enabled:false` 拒显式 `ADVISORY-*`；启动前写不可变 `run-plan.json`；旧多席 `major` 回执只走 `resolve_legacy_working_tree_formal_floors`，失败恢复见 [index.md](index.md)。
- **指标豁免**：仅当显式 `allow_working_tree_metric_sync_exemption:true`（缺省 `false`）且调用方是未提交工作区审监时，才校验 `.synodx/doc-governance-policy.json` 的 `live_metric_assertions`。核心门禁与该策略文件本身不豁免。`plan-review`、Trace、`dispatch` 与 `gate_plan_and_policy` 保持关闭。
- **停滞与同 `task_id` 跨方案连续计量**：`plan_review_stall.py` 在 `global -> project -> ledger` 锁序下冻结 `effective_max_review_stall_rounds`，沿 `supersedes` 链及同 `task_id` 历史方案连续追踪 `consecutive_stall_rounds` 与 `consecutive_non_converged_rounds`（省略 `supersedes` 换新 `plan_id` 不重置计数，已停滞任务禁另起新方案绕过）；
  恢复仅走已鉴权的 `POST /api/v1/plan-reviews/resume-stalled`，绑定 `(target_plan_id, target_plan_sha256, actor_id)` 并支持定量单次增量额度（`added_rounds` / `added_cost_usd`）。
- **子模块**：编排在 `synodx/orchestration/plan_review/`，策略在 `synodx/policy/plan_review/`，工作区作用域在来源所列 CLI 模块。`store_plan_cross_review.py` 保存回执。

## 2. 工作流推荐、业务解耦与多方发布条件(§8.5)

- **设计输入快照与业务解耦**: `ProjectAdapter`生成带 revision/digest 的设计输入快照; 缺必要业务事实阻断依赖发布, 不得用社区模板臆造。通用模板只引用 capability、职责槽位、工件合同与 gate; 跨项目复用不互继承人员/宿主绑定或审核结论。
- **覆盖矩阵与状态四分**: 按「合同条目 → 主审席 → 交叉复核席 → 证据 → 结论」核验; 模型自报“已读完”不算证据。区分`review_passed`(评审通过)、`published`(版本可引用)、`active`(可派发)与`run_succeeded`(实例成功); 任一候选修改使旧通过票失效。
- **策略防自改**: 引导模板或`ReviewPolicy`自身更改须由当前已授权策略审查, 新策略不得批准自身变更; 必需作者交付、必需席位与上游准入不因预算耗尽或事后监督追认免除。

## 3. 本域可否决验收判据(原 §11 #31、#32、#33、#34)

- **#31**: 方案引用可核验项目快照、模板与依据; 缺必要事实不能生成可发布方案; 同一通用模板经两类项目绑定运行且内核不含领域命令或固定宿主角色。
- **#32**: 少于两席独立审核身份、作者自审、同身份重复投票、缺必需席位、存在`blocking`、票据过期或校验失败均不能发布; 结构化入口亦不可跳过门槛。
- **#33**: 候选修改、约束漂移与并发基线冲突不能复用旧票; 超时不视为接受; 超两轮仍有未闭合具名问题时继续, 无恢复依据不盲重跑, 暂停或限额触发时阻断派发。
- **#34**: 引导模板可直接运行不递归设计自身; 候选不能修改审查自己的策略; 前端分开展示已评审、已发布、已激活与实例实际成功。

## 4. 本地确认后的 Feature 执行参考(`feature-execution/1`)

在项目根目录执行 `python -m synodx.interfaces.remote.mcp_plan_review_tools --project . --execute-approved plan.json`。默认启动独立后台进程并返回进度路径。`submitted` 仅说明进程已经启动。加 `--foreground` 可在当前终端等待。

已有固定清单继续使用 `feature-execution/1`。清单绑定 `plan_id`、`plan_sha256`、`author_family`、`stages`、`max_workers` 和 `max_repairs`。阶段声明 `id`、`depends_on` 与 `packages`。每包提供 `wp_id`、`task_markdown`、互斥的 `declared_write_set` 和 `verifier_id`。任务按依赖验收结果释放后继。

新任务可使用同一入口的 [`feature-execution/2` 滚动规划](../scheduler/wave-dag-and-trellis.md#按验收结果滚动拆包)。两种模式都要求活动项目和可继承的父授权。任务暂停后，在途工作可交回结果。后台进程仍在时，`resume` 会唤醒执行。进程退出后通过同一入口重新读取进度，停止未证实的尝试保持隔离。技术验收不会自动提交、合并或发布。
