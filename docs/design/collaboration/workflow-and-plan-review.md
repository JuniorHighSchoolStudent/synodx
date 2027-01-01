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
  - **自动选席与收敛(`automated_plan_review_runner.py`)**: 排除`author_family`, 经`allocate_plan_review_quorum`旧模式分配 >=2 个两两异族只读`tier_s1`旗舰席(支持`advisory_plus_1r1s`附 0 票权顾问), 并发`freeze → R1 盲审 → seal-r1 → R2 交叉质询 → finalize`, 落盘`plan-approval-receipt/1`与`automated-plan-cross-review-receipt/1`。
- **四级风险分级方案评审(`L0 -> L1 routine -> L2 milestone -> L3 major`, `review_scope_cascade_rules.py` & `routine_review_scope_policy.py`)**:
  - **盲审故障恢复**。执行/解析失败仅影响该席; 按冻结角色下限、只读能力、配额与家族约束为缺席正式席各选一次替补, 排除原执行者、作者家族及其余正式席家族; 超时按项目与模型入临时冷却。盲审后独立收件, 未满员返回`state=blocked`与`missing_seats`, 账本保留`r1_blind`, 不封卷、不签发批准回执; 顾问不可用不改正式法定人数。
  - **等待和续跑**。`coop_review_plan`的`wait_seconds`默认 180 秒(0–240); 等待结束仍运行返`running`与`plan_id`。同项目、作者家族与编号调用`action=status`, 盲审期只返进度; 阻塞后以原参数/编号调用`action=resume`或`plan-review run --resume`, 续跑重核冻结文本、基线、策略、法定席位与已收件身份, 仅调缺席席位, 已有 R2 封卷不变; 运行状态与进度不代批准回执。
  - **独立内容评审**　启用[新版 S1 评审策略](../configuration.md)后, 重大方案用 REVIEW-1、REVIEW-2 两个 S1 席; 允许短缺补位时先查完整组合, 独立家族不足则 REVIEW-1 用 S1、REVIEW-2/3 用 S2; 缺任一必需席或全部 S1 不可用即暂停。两组合均排除作者、家族两两独立并完整盲审与交叉评审; 三 REVIEW 席共担正式评审, 调度监督不投内容票; 低风险单审/零票顾问保持各自合同。
  - **凭据与重新准入**　方案冻结`s1_review_decision`, 绑定项目、方案、作者、策略摘要、选席原因与分配记录; 权威账本与审批回执一致, 启用模式符合冻结策略, R1/R2 须全部收齐; 已退休策略历史证据可查。工作区重大内容评审亦核对角色、能力等级与作者, 须另行代码验收。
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
      - `freeze_working_tree_run_plan`写盘前全量重读实时`HEAD`、工作区摘要、stage-0 index 与可信策略(漂移报`working_tree_metric_sync_drifted`), 将`metric_sync_exempt_paths`/`metric_sync_evidence`冻结入`run-plan.json`与回执; `verify_review_receipt_file`先验`run-plan.json`, 均无指标字段即强制`allow_working_tree_metric_sync=False`(零重发现), 一侧有字段须双端一致并实时复核, 失配拒`review_receipt_integrity_failed`。
- **方案评审停滞升级熔断与冻结阈值治理(`plan_review_stall.py` & `plan_cross_review_engine*.py`)**:
  - **冻结阈值不可变与锁序**: `freeze_plan_candidate`在`global -> project -> ledger`锁序下读取并落盘`effective_max_review_stall_rounds`(支持`coordination/project-config.json`遗留 Git 仓及`expected_max_review_stall_rounds`漂移校验); `finalize_plan_review`沿用已冻结阈值(在途评审不受冻结后改配置影响), 无冻结值旧记录回退实时配置。
  - **统一熔断谓词与零探针前置拦截**: `evaluate_plan_stall_blocked`以`min(bound_rounds,live_rounds)`与持久化`escalation_required`锁存拦截`freeze(supersedes)`、`supersede_plan_review`、自动评审前置`preflight_plan_review_supersedes_stall`(停滞零探针零审监且账本原字节不动)及 Dashboard `_run_plan_review_route`(透传并校验`supersedes`); 可替换未完成中断头节点并保留祖先连续计数, `stall_evaluation`暴露`open_blocker_ids`、`zero_blocker_stall`、`stall_escalation_action`。
  - **Owner 授权恢复与 CLI 防覆写**: 停滞恢复仅限 Dashboard `POST /api/v1/plan-reviews/resume-stalled`经`_require_owner`鉴权, 校验`changes_requested`、停滞状态与防重复恢复, 自定义`ledger_path`严格约束项目根目录; `cli_plan_review_commands.py`拦截`--output`/`--receipt-output`与显式/默认/`check-gate`同级账本路径碰撞(`output_path_collides_with_ledger`)。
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

- **入口**:项目根运行`python -m synodx.interfaces.remote.mcp_plan_review_tools --project . --execute-approved plan.json`; `--foreground`前台, 否则写`worker-*.log`、返回`submitted`/进度路径。链路`mcp_plan_review_tools._feature_main` → `run_approved_feature` → `compile_feature_stages`/`FeatureWaveBarrier` → `run_feature_steps`。
- **清单字段**: 顶层仅`schema`(`feature-execution/1`)、`plan_id`、`plan_sha256`、`author_family`(非空无首尾空白字符串列表)、`stages`、`max_workers`(1–16)、`max_repairs`(0–3), 多缺拒`invalid_feature_execution`。阶段含`id`、`depends_on`、`packages`; 包含`wp_id`、`task_markdown`、`declared_write_set`(非空互斥)、`verifier_id`; `compile_feature_stages`验无环依赖与写集冲突, 并展开前置阶段为包`needs`。
- **前置与状态**: 父锚点继承子项且`plan_sha256`一致, 项目须`active`, 各`verifier_id`在`approved_verifiers`中且路由预检命中同一起始`HEAD`。运行目录:`feature-runs/<canonical_digest(plan_id)>/`(项目运行时下); `progress.json`记各包步骤、修订号与状态, 每包按摘要落盘`execution-<n>.json`、`review-<n>.json`、`candidate.json`、`accepted.json`、`feedback.json`。本地确认仅绑定任务台账`plan_bound`(`active → plan_bound ↔ paused`), 不重置恢复/异绑定任务; 启动前`can_start`校验绑定与策略。
- **修复与暂停边界**: 正式席均`PASS`/`CHANGES_REQUESTED`且要求变动时进`repair`, 修订号递增、审核意见作为数据附任务文本; `max_repairs`用尽、锚点或候选漂移即`hold`, 不覆盖历史版本。`pause`后不启新步骤并报`paused`, `resume`可从`progress.json`续跑。分派/审核回执不全、`HEAD`变更、绑定或策略变化、在途崩溃均`hold`; `accepted`仅示执行与评审通过, 返回恒带`business_accepted=False`, 不代表自动提交、合并或业务验收, 不接受任意文本自动转工作包。
