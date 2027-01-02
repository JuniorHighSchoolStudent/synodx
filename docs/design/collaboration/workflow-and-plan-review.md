# 工作流协同设计与编码前置方案交叉评审合同

- **范围**: `docs/design.md` §8.5(工作流推荐、协同设计与多方评审)、`plan-review`编码前置跨家族门禁与 §11 判据 #31–#34。
- **维护责任 / 权威**: 从属 [docs/design.md](../../design.md#85-工作流推荐协同设计与多方评审) 与 [AGENTS.md](../../../AGENTS.md), 由协作评审层维护者更新。
- **状态**: 有效(`plan-review`引擎/门禁已实现; `workflow-design`通用推荐模板演进中)。
- **来源**: `synodx/orchestration/plan_review/plan_cross_review_engine.py`、`synodx/policy/plan_review/{plan_cross_review_policy,working_tree_quorum_rules}.py`、`working_tree_audit.py`、`handshake_evidence_verifier.py`、`dispatch_working_tree_{scope,runner}.py`、`store_plan_cross_review.py`。

## 1. 编码前置方案交叉评审引擎(`plan-review`, `implemented`)

多文件架构改造、协议变更、安全边界或`require_plan_review:true`项目, 编码前须经冻结方案跨家族`tier_s1`评审:

```text
freeze (semantic-anchor/1) → start-r1 → Blind R1 (独立盲审) → seal-r1
  → Cross-Review R2 (交叉质询收敛) → finalize (plan-approval-receipt/1) → check-gate
```

- **不可变锚点与原件只读**: `freeze`绑定`plan_id`、`plan_sha256`、`base_commit`、`write_set`、`tainted_families`、`required_seats`、`cross_review_mode`(`always`防降级); 修订须冻结后继并声明`supersedes`, **严禁改写历史计划或回执原件**。
- **治理策略绑定**: 冻结正文独立元数据行声明纯 64 位`effective_policy_digest`(匹配`compute_effective_governance_policy_digest()`), 禁行尾附注致`plan_policy_digest_mismatch`。
- **独立性与防多数覆盖**: `tainted_families`(起草/协调家族)不任正式席, 仅可经`submit-advisory`走 0 票权独立通道(`advisory_submissions`); 任一未闭合 Blocker/Major 禁多数票覆盖必需席。
- **机械门禁**: `plan-review check-gate`、`dispatch_governance_gate.py`与`verify_handshake_plan_approval_gate`(拦截`coop_handshake_offer(kind="wp_delegation")`)校验`plan-approval-receipt/1`、`plan_sha256`、`base_commit`与策略摘要; 缺失报`blocked_by_plan_review`, 策略不可读 fail-closed 报`governance_policy_unverifiable`。
- **一键自动两轮异族双审与五大外部先验对标(`coop_review_plan` / `plan-review run` / `POST /api/v1/plan-reviews/run`)**:
  - **已导入项目默认开启**: `onboard`生成配置默认`require_plan_review:true`、`plan_cross_review_mode:"always"`(默认跑满 **R1 独立盲审 + R2 交叉互评** 两轮)。
  - **五大外部先验硬门禁(`validate_architecture_external_priors`)**: 须核验`community`、`openai`、`google`、`anthropic`、`deepseek`五类最新官方文档/先验对标, 缺失 fail-closed 拒`missing_architecture_external_priors`; Prompt 用共享静态前缀对齐 KV Prefix-Cache 并跨边界剥离原始` thinking`块。
  - **自动选席与收敛(`automated_plan_review_runner.py`)**: 排除`author_family`, 新版 `s1_review_mode="dual_s1_or_mixed"` 按纯 `REVIEW` 席分配（2×S1 或 1×S1+2×S2），旧模式 `legacy` 经 `allocate_plan_review_quorum` 分配只读 `tier_s1` 席（可选 `advisory_plus_1r1s` 附 0 票顾问）；统一执行 `freeze → R1 盲审 → seal-r1 → R2 交叉质询 → finalize`，落盘批准与交叉评审回执。
- **四级风险分级方案评审(`L0 -> L1 routine -> L2 milestone -> L3 major`, `review_scope_cascade_rules.py` & `routine_review_scope_policy.py`)**:
  - **逐席收件与恢复**：R1/R2 按完成顺序入账（`parsed`→`committed`），盲审只显计数，收齐后核对摘要发布原文；失败按原席等级/只读/配额/家族替补一次，超时入冷却，顾问不计票；中断保留已入账结果并仅补缺席。
  - **等待和续跑**：`coop_review_plan` 的 `wait_seconds` 默认 180s（0–240），超时返 `running` 与 `plan_id`；`action=status` 盲审期仅返进度，阻塞后原参调 `action=resume` 或 `plan-review run --resume` 仅补缺席且不改已封 R2，进度不代批准回执。
  - **独立内容评审**　启用[新版 S1 评审策略](../configuration.md)后, 重大方案用 REVIEW-1、REVIEW-2 两个 S1 席; 允许短缺补位时先查完整组合, 独立家族不足则 REVIEW-1 用 S1、REVIEW-2/3 用 S2; 缺任一必需席或全部 S1 不可用即暂停。两组合均排除作者、家族两两独立并完整盲审与交叉评审; 三 REVIEW 席共担正式评审, 调度监督不投内容票; 低风险单审/零票顾问保持各自合同。
  - **首席替补**　REVIEW-1 必须是 S1。排除失败执行者、作者和其他正式席家族后，原家族其他合格模型可接替空席。账本保留初选 `s1_review_decision.s1_family`，换家族在 `s1_replacements` 按 `r1`/`r2` 记录。R2 默认沿用 R1 实际家族。缺席保留原轮次，返回 `blocked` 与 `missing_seats`，不签发批准回执。
  - **凭据与重新准入**　方案冻结`s1_review_decision`，绑定项目、方案、作者、策略摘要、选席原因与分配记录；权威账本与回执一致，启用模式符合冻结策略，R1/R2 全部收齐；已退休策略历史证据可查。工作区重大内容评审亦核对角色、能力等级与作者，须另行代码验收。
  - **显式分级与严格 Opt-In 默认**: 入口默认`review_scope="major"`(L3: 强制`always` + `REVIEW+SUP`异族`tier_s1`双审 + R2); `routine_package_review_policy`默认`min_formal_seats=2`、`milestone_enabled=False`、`milestone_max_write_set_files=24`、`milestone_min_formal_seats=2`, 新键默认不改既有自定义配置治理摘要。
  - **L1 常规小包与 L2 阶段里程碑**: L1(`review_scope="routine"`、`review_depth="lightweight"`、`<= max_write_set_files`默认`8`)与 L2(须`enabled:true`且`milestone_enabled:true`, `review_scope="milestone"`、`review_depth="deep"`、`<= milestone_max_write_set_files`默认`24`)非`strict_hold`/`hold`项目显式配`min_formal_seats=1`或`milestone_min_formal_seats=1`且`on_disagreement`时, 允许单席异族`REVIEW-1`(`tier_s2`+)单轮完成。
  - **单席与多席角色边界**: 单席拒`SUP-only`/未知/顾问角色; `strict_hold`/`hold`与`always`强制`>= 2`正式席, 旧模式`major`与`major`授权检查强制`REVIEW+SUP`。
  - **fail-closed 向上升级与禁写拦截**: 显式`milestone`在`enabled=False`或`milestone_enabled=False`时配置锁内先于账本写入拒绝(`milestone_policy_disabled`); 原始`write_set`缺失或越界、超文件上限、命中`protected_paths`、`REVIEW_SCOPE_CORE_GATE_PATHS`或目录前缀时自动升级`major`。
  - **外部先验归因**: Google Small CLs、GitHub CODEOWNERS、NIST SP 800-53B 与 OpenAI/Google/Anthropic/DeepSeek 文档; Opt-In 1R、8/24 与分级格为本地合同。
  - **全消费方项目绑定与实时重算**: `plan_review_scope_binding.py`统一校验单/多席角色构成、各席`(origin_family,capability_tier)`对账、实时整份锚点`write_set`重算与单调分级格(`routine < milestone < major`); `dispatch`、`handshake`、`dispatch_wave_validation`、`gate_plan_and_policy`、`Desktop ExitPlanMode`、`CLI check-gate`、`Trace`(共享 Layer-2 `inspect_manifest_write_set`内部覆盖校验)与`L3 bootstrap`一致。
  - **工作区单审治理、不可变`run-plan.json`与握手核验(`working_tree_quorum_rules.py`、`working_tree_audit.py`、`dispatch_working_tree_{scope,runner}.py`、`handshake_evidence_verifier.py`)**:
    - CLI `--review-scope`与 MCP `coop_review_working_tree`支持`major`/`milestone`/`routine`; 显式`milestone`未启用前置拒绝(`milestone_policy_disabled`), `routine`/`milestone`仅向正式席透传`tier_s2`下限, 0票权顾问恒旗舰`tier_s1`; `advisory_seats_enabled:false`在入口阻断显式`ADVISORY-*`角色(`advisory_seats_disabled`)。
    - 非`strict_hold`/`hold`且`routine_package_review_policy.plan_cross_review_mode = "on_disagreement"`(嵌套`always`禁`1R`; 顶层`plan_cross_review_mode = "always"`可与嵌套`on_disagreement`并存)且显式配`min_formal_seats=1`/`milestone_min_formal_seats=1`时, 工作区审计默认派单席`REVIEW-1`, 单次读 WP 绑定`tier`、`tier_taxonomy_version`、`profile_id`、`wp_receipt_sha256`; 非短缺多席仍强制完整下限, `strict_hold`/`hold`默认与显式来源均强制全量法定人数。
    - 启动前于 staging 规范目录写不可变`run-plan.json`, 冻结`author_families`、`wave_id`(`wt-run:<run_id>`)、`logical_audit_ids`(`wt-seat:<run_id>:<role>`)、`required_formal_roles`、`dispatched_roles`与`shortage_triggered`/`shortage_strategy`; 严格握手核验规范目录、WP 摘要、角色专属判词、家族互斥、同源短缺顾问与准确短缺下限; 旧版无标记多席`major`回执由孤立兼容分支(`resolve_legacy_working_tree_formal_floors`)承接且永不进入`1R`。
    - 失败席恢复与漂移分类见[工作区审查与监督](index.md)。
    - **未提交工作区纯计数同步显式 Opt-In 快车道(`git_metric_diff.py` & `routine_review_scope_policy.py`)**:
      - 仅当`routine_package_review_policy`显式开启`allow_working_tree_metric_sync_exemption:true`(默认`false`; 入`config_governance_digest`, 默认零破坏历史摘要)且调用方为未提交工作区审监(`allow_working_tree_metric_sync=True`), 才对`HEAD`可信、工作区零漂移的`.synodx/doc-governance-policy.json`中`live_metric_assertions`单捕获组整数字段逐字节校验区间外一致性。
      - 要求`HEAD`与 stage-0 `index`严格`"100644"`模式及`unstaged_only`/`staged_only`异或洁净暂存; 核心门禁(含`git_metric_diff.py`、`.synodx/doc-governance-policy.json`)及目录前缀永不豁免; 非工作区入口(`plan-review`/`Trace`/`dispatch`/`dispatch-wave`/`gate_plan_and_policy`)保持关闭; 委派写集须为已批准计划写集子集且回执写集等于委派写集。
      - `freeze_working_tree_run_plan`写盘前重读实时`HEAD`、工作区摘要、stage-0 index 与可信策略(漂移报`working_tree_metric_sync_drifted`), 将`metric_sync_exempt_paths`/`metric_sync_evidence`冻结入`run-plan.json`与回执; `verify_review_receipt_file`先验`run-plan.json`, 均无指标即强制`allow_working_tree_metric_sync=False`(零重发现), 单侧有字段须双端一致并复核, 失配拒`review_receipt_integrity_failed`。
- **收敛与批准参数（`planned`）**：最大自动修订 `N`（首审不计，R1+R2 合为一版）、连续达标 `K`（默认 1，K>1 须同版独立证据）、停滞轮次 `M`（默认 2，完整结算后评估）；技术故障与内容修订分计；预算按任务/阶段/稳定工作对象持久化，换窗口/编号/拆子包不重置；恢复一次性绑定对象/版本/授权者/新增额度。
- **短缺回执新旧兼容**：旧回执沿用原合同且不重解释档位；未升级端拒收新短缺回执；新端核对授权、期限、策略、短缺证据、代次、三席异族与两轮结果。
- **方案评审停滞升级熔断与冻结阈值治理(`plan_review_stall.py` & `plan_cross_review_engine*.py`)**:
  - **冻结阈值不可变与锁序**: `freeze_plan_candidate`在`global -> project -> ledger`锁序下读取并落盘`effective_max_review_stall_rounds`(支持`coordination/project-config.json`遗留 Git 仓及`expected_max_review_stall_rounds`漂移校验); `finalize_plan_review`沿用已冻结阈值(在途评审不受冻结后改配置影响), 无冻结值旧记录回退实时配置。
  - **统一熔断谓词与零探针前置拦截**: `evaluate_plan_stall_blocked`以`min(bound_rounds,live_rounds)`与持久化`escalation_required`锁存拦截`freeze(supersedes)`、`supersede_plan_review`、自动评审前置`preflight_plan_review_supersedes_stall`(停滞零探针零审监且账本原字节不动)及 Dashboard `_run_plan_review_route`(校验`supersedes`)；可替换未完成中断头节点并保留祖先连续计数，`stall_evaluation`暴露`open_blocker_ids`、`zero_blocker_stall`、`stall_escalation_action`。
  - **Owner 授权恢复与 CLI 防覆写**: 停滞恢复仅限 Dashboard `POST /api/v1/plan-reviews/resume-stalled`经`_require_owner`鉴权，校验`changes_requested`、停滞状态与防重复恢复，自定义`ledger_path`限项目根目录；`cli_plan_review_commands.py`拦截`--output`/`--receipt-output`与账本路径碰撞(`output_path_collides_with_ledger`)。
- **物理子包分工**:
  - L4 编排层: `synodx/orchestration/plan_review/{plan_review_primitives,plan_review_scope_binding,plan_review_roster_and_receipt,plan_review_gate_checker,automated_plan_review_seats,automated_plan_review_runner}.py`;
  - L2 策略层: `synodx/policy/plan_review/{plan_review_policy_primitives,plan_review_submissions,plan_review_r2_submissions,plan_review_convergence,plan_review_visibility_and_seats,plan_review_grounding_and_prompts,review_scope_cascade_rules,routine_review_scope_policy,working_tree_quorum_rules}.py`(源模块保留完整兼容门面);
  - L6 消费与工作区审监作用域: `synodx/interfaces/cli/{dispatch_working_tree_scope,dispatch_working_tree_runner}.py`。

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
