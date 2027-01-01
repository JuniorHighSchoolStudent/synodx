# 工作流协同设计与编码前置方案交叉评审合同

- **范围**：承接原 `docs/design.md` §8.5（工作流推荐、协同设计与多方评审）、`plan-review` 编码前置跨家族门禁合同与 §11 判据 #31、#32、#33、#34。
- **维护责任 / 权威**：从属 [docs/design.md](../../design.md#85-工作流推荐协同设计与多方评审) 与 [AGENTS.md](../../../AGENTS.md)，由协作评审层维护者更新。
- **状态**：有效（`plan-review` 引擎与门禁已实现；通用 `workflow-design` 自动化推荐模板持续演进）。
- **来源**：`synodx/orchestration/plan_review/plan_cross_review_engine.py`、`synodx/policy/plan_review/{plan_cross_review_policy,working_tree_quorum_rules}.py`、`synodx/orchestration/dispatch/working_tree_audit.py`、`synodx/orchestration/sessions/handshake_evidence_verifier.py`、`synodx/interfaces/cli/dispatch_working_tree_{scope,runner}.py`、`synodx/storage/ledgers/store_plan_cross_review.py`。

## 1. 编码前置方案交叉评审引擎（`plan-review`，`implemented`）

多文件架构改造、协议变更、安全边界或启用 `require_plan_review: true` 的项目在编码派发前须完成冻结方案的跨家族 `tier_s1` 评审：

```text
freeze (semantic-anchor/1) → start-r1 → Blind R1 (独立盲审) → seal-r1
  → Cross-Review R2 (交叉质询收敛) → finalize (plan-approval-receipt/1) → check-gate
```

- **不可变锚点与原件只读**：`freeze` 绑定 `plan_id`、`plan_sha256`、`base_commit`、`write_set`、`tainted_families`、`required_seats` 与 `cross_review_mode`（`always` 防降级）。修订时必须冻结后继版本并声明 `supersedes`，**严禁改写历史冻结计划或回执原件**。
- **治理策略摘要绑定**：冻结计划正文须以独立元数据行声明纯 64 位 `effective_policy_digest`（匹配 `compute_effective_governance_policy_digest()`），严禁行尾附注导致 `plan_policy_digest_mismatch`。
- **独立性与防多数覆盖**：`tainted_families`（起草/协调家族）排除出正式席，仅可经 `submit-advisory` 走 0 票权独立通道（`advisory_submissions`）；存在任一未闭合 Blocker/Major 时严禁以多数票覆盖必需席位。
- **机械门禁校验**：`plan-review check-gate`、`dispatch_governance_gate.py` 与 `verify_handshake_plan_approval_gate`（拦截 `coop_handshake_offer(kind="wp_delegation")`）校验 `plan-approval-receipt/1`、`plan_sha256`、`base_commit` 与策略摘要；缺失报 `blocked_by_plan_review`，策略不可读一律 fail-closed 报 `governance_policy_unverifiable`。
- **一键自动两轮异族双审与五大外部先验对标（`coop_review_plan` / `plan-review run` / `POST /api/v1/plan-reviews/run`）**：
  - **已导入项目默认开启**：`onboard` 生成项目配置默认设置 `require_plan_review: true` 与 `plan_cross_review_mode: "always"`（默认跑满 **R1 独立盲审 + R2 交叉互评** 两轮）。
  - **五大外部技术先验硬门禁（`validate_architecture_external_priors`）**：架构方案讨论与双审强制核验 `community`（社区最新实践）、`openai`、`google`、`anthropic`、`deepseek` 五类最新官方技术文档/先验对标，缺失一律 fail-closed 拒 `missing_architecture_external_priors`；Prompt 采用共享静态前缀对齐 KV Prefix-Cache 并跨边界剥离原始 `<think>` 块。
  - **自动选席与两轮收敛（`automated_plan_review_runner.py`）**：自动排除起草者 `author_family`，经 `allocate_plan_review_quorum` 在旧模式下分配至少 2 席两两异族的只读 `tier_s1` 旗舰席位（支持 `advisory_plus_1r1s` 附 0 票权顾问），并发完成 `freeze → R1 盲审 → seal-r1 → R2 交叉质询 → finalize` 并落盘 `plan-approval-receipt/1` 与 `automated-plan-cross-review-receipt/1`。
- **四级风险分级方案评审（`L0 -> L1 routine -> L2 milestone -> L3 major`，`review_scope_cascade_rules.py` & `routine_review_scope_policy.py`）**：
  - **盲审故障恢复**。执行或解析失败只影响该席。调度器按冻结的角色下限、只读能力、配额和家族约束为每个缺席的正式席选择一次替补，排除原执行者、作者家族及其余正式席家族。超时按项目和具体模型进入临时冷却。所有盲审调用结束后独立收件，未满员时返回 `state=blocked` 和 `missing_seats`，账本保留 `r1_blind`，不封卷、不签发批准回执。顾问不可用不改变正式法定人数。
  - **等待和续跑**。`coop_review_plan` 的 `wait_seconds` 默认为 180 秒，可设为 0 至 240 秒。等待结束仍在运行时返回 `running` 和 `plan_id`。用相同项目、作者家族和编号调用 `action=status`，盲审期间只返回进度。阻塞后以原参数和原编号调用 `action=resume`，或执行 `plan-review run --resume`。续跑重新核对冻结文本、基线、策略、法定席位和已收件身份，只调用缺席席位。已有 R2 封卷保持不变。运行状态及进度均不得替代批准回执。
  - **独立内容评审**　项目启用[新版 S1 评审策略](../configuration.md)后，重大方案使用 REVIEW-1、REVIEW-2 两个 S1 席位。允许短缺补位时，调度器先检查完整组合，若独立家族不足则改为 REVIEW-1 使用 S1，REVIEW-2 与 REVIEW-3 使用 S2。缺少任一必需席或全部 S1 不可用时暂停。两种组合均排除作者、保持家族两两独立，完整执行盲审和交叉评审。三个 REVIEW 席共同承担正式评审，调度监督不投内容票。低风险单审与零票顾问保持各自合同。
  - **凭据与重新准入**　方案冻结 `s1_review_decision`，绑定项目、方案、作者、策略摘要、选席原因和分配记录。权威账本和审批回执必须一致，启用的模式必须仍符合冻结策略，R1 及 R2 必须全部收齐。已退休策略的历史证据仍可查阅。对工作区的重大内容评审同样核对实际角色、能力等级和作者，仍须另行取得代码验收证据。
  - **显式分级与严格 Opt-In 默认**：入口默认 `review_scope="major"`（L3：强制 `always` + `REVIEW+SUP` 异族 `tier_s1` 双审 + R2）；`routine_package_review_policy` 默认维持 `min_formal_seats=2`、`milestone_enabled=False`、`milestone_max_write_set_files=24`、`milestone_min_formal_seats=2`，且默认新键不改变既有自定义配置的治理摘要。
  - **L1 常规小包与 L2 阶段里程碑**：L1（`review_scope="routine"`、`review_depth="lightweight"`、`<= max_write_set_files` 默认 `8`）与 L2（需同时开启 `enabled: true` 与 `milestone_enabled: true`，`review_scope="milestone"`、`review_depth="deep"`、`<= milestone_max_write_set_files` 默认 `24`）在非 `strict_hold`/`hold` 项目显式配置 `min_formal_seats=1` 或 `milestone_min_formal_seats=1` 且 `on_disagreement` 时，允许单席异族 `REVIEW-1`（`tier_s2`+）单轮完成。
  - **单席与多席角色边界**：单席拒绝 `SUP-only`、未知或顾问角色；`strict_hold`/`hold` 与 `always` 强制保留 `>= 2` 正式席，旧模式的 `major` 与 `major` 授权检查强制 `REVIEW+SUP`。
  - **fail-closed 向上升级与禁写前置拦截**：显式 `milestone` 在 `enabled=False` 或 `milestone_enabled=False` 时在配置锁内先于账本写入直接拒绝（`milestone_policy_disabled`）；原始 `write_set` 缺失或越界、超文件上限、命中 `protected_paths`、`REVIEW_SCOPE_CORE_GATE_PATHS` 或目录前缀时自动升级 `major`。
  - **外部先验归因**：风险分层、路径路由与思考深度原则参考 Google Small CLs、GitHub CODEOWNERS（`https://docs.github.com/en/repositories/managing-your-repositorys-settings-and-features/customizing-your-repository/about-code-owners`）、NIST SP 800-53B、OpenAI Reasoning Guide、Google Gemini Models、Anthropic Building Effective Agents 与 DeepSeek Thinking Mode；Opt-In 1R 阈值、8/24 上限与分级格为 SynodX 本地治理合同。
  - **全消费方项目绑定与实时重算**：`plan_review_scope_binding.py` 统一校验单席/多席角色构成、每席 `(origin_family, capability_tier)` 对账、实时整份锚点 `write_set` 重算及单调分级格（`routine < milestone < major`）；`dispatch`、`handshake`、`dispatch_wave_validation`、`gate_plan_and_policy`、`Desktop ExitPlanMode`、`CLI check-gate`、`Trace`（共享 Layer-2 `inspect_manifest_write_set` 内部覆盖校验）与 `L3 bootstrap` 全链一致。
  - **工作区单审治理、不可变 `run-plan.json` 与握手核验（`working_tree_quorum_rules.py`、`working_tree_audit.py`、`dispatch_working_tree_{scope,runner}.py`、`handshake_evidence_verifier.py`）**：
    - CLI `--review-scope` 与 MCP `coop_review_working_tree` 支持 `major`/`milestone`/`routine`；显式 `milestone` 未启用时前置拒绝（`milestone_policy_disabled`），`routine`/`milestone` 仅向正式席透传 `tier_s2` 下限，0 票权顾问席始终保持旗舰 `tier_s1`；`advisory_seats_enabled: false` 在入口即阻断显式 `ADVISORY-*` 角色（`advisory_seats_disabled`）。
    - 非 `strict_hold`/`hold` 且 `routine_package_review_policy.plan_cross_review_mode = "on_disagreement"`（嵌套 `always` 禁用 `1R`，顶层 `plan_cross_review_mode = "always"` 可与嵌套 `on_disagreement` 并存）且显式配置 `min_formal_seats=1` / `milestone_min_formal_seats=1` 时，工作区审计默认派发单席 `REVIEW-1`，单次读取 WP 绑定 `tier`、`tier_taxonomy_version`、`profile_id` 与 `wp_receipt_sha256`；非短缺多席组合仍强制完整配置下限，`strict_hold`/`hold` 在默认与显式配置来源均强制全量法定人数。
    - 席位启动前在规范 staging 目录写入不可变 `run-plan.json`，冻结 `author_families`、`wave_id`（`wt-run:<run_id>`）、`logical_audit_ids`（`wt-seat:<run_id>:<role>`）、`required_formal_roles`、`dispatched_roles` 与 `shortage_triggered`/`shortage_strategy`；严格握手据此核验规范目录、WP 摘要、角色专属判词、家族互斥、同源短缺顾问与准确短缺下限，旧版无新标记多席 `major` 回执由孤立兼容分支（`resolve_legacy_working_tree_formal_floors`）承接且永不进入 `1R`。
    - 失败席的恢复与漂移分类见[工作区审查与监督](index.md)。
    - **未提交工作区纯计数同步显式 Opt-In 快车道（`git_metric_diff.py` & `routine_review_scope_policy.py`）**：
      - 仅当项目在 `routine_package_review_policy` 显式开启 `allow_working_tree_metric_sync_exemption: true`（默认 `false`；纳入 `config_governance_digest` 且默认值零破坏历史摘要）且调用方为未提交工作区审监（`allow_working_tree_metric_sync=True`）时，才对 `HEAD` 可信且工作区零漂移的 `.synodx/doc-governance-policy.json` 中 `live_metric_assertions` 单捕获组整数字段执行区间外逐字节一致校验。
      - 要求 `HEAD` 与 stage-0 `index` 严格 `"100644"` 模式及 `unstaged_only`/`staged_only` 异或洁净暂存；核心门禁（含 `git_metric_diff.py` 与 `.synodx/doc-governance-policy.json`）与目录前缀永不豁免；非工作区入口（`plan-review`/`Trace`/`dispatch`/`dispatch-wave`/`gate_plan_and_policy`）保持关闭，委派写集须为已批准计划写集子集且回执写集须与委派写集相等。
      - `freeze_working_tree_run_plan` 在写盘前全量重读实时 `HEAD`、工作区摘要、stage-0 index 与可信策略（漂移报 `working_tree_metric_sync_drifted`）并将 `metric_sync_exempt_paths`/`metric_sync_evidence` 冻结入 `run-plan.json` 与回执；`verify_review_receipt_file` 先验 `run-plan.json`，双方均无指标字段时强制 `allow_working_tree_metric_sync=False`（零现场重发现），任一侧存在字段时要求双端严格一致并通过实时复核，失配一律拒 `review_receipt_integrity_failed`。
- **方案评审停滞升级熔断与冻结阈值治理（`plan_review_stall.py` & `plan_cross_review_engine*.py`）**：
  - **冻结阈值不可变与锁序**：`freeze_plan_candidate` 在 `global -> project -> ledger` 锁序下读取并落盘 `effective_max_review_stall_rounds`（支持 `coordination/project-config.json` 遗留 Git 仓及 `expected_max_review_stall_rounds` 漂移校验）；`finalize_plan_review` 严格沿用已冻结阈值（在途评审不受冻结后改配置影响），无冻结值的旧记录回退实时配置。
  - **统一熔断谓词与零探针前置拦截**：`evaluate_plan_stall_blocked` 以 `min(bound_rounds, live_rounds)` 与持久化 `escalation_required` 锁存统一拦截 `freeze(supersedes)`、`supersede_plan_review`、自动评审前置 `preflight_plan_review_supersedes_stall`（停滞时零探针零审监且账本原字节不动）及 Dashboard `_run_plan_review_route`（透传并校验 `supersedes`）；允许替换未完成中断头节点并保留祖先连续计数，`stall_evaluation` 暴露 `open_blocker_ids`、`zero_blocker_stall` 与 `stall_escalation_action`。
  - **Owner 授权恢复与 CLI 防覆写**：停滞恢复仅限 Dashboard `POST /api/v1/plan-reviews/resume-stalled` 经 `_require_owner` 鉴权执行，校验 `changes_requested` 状态、停滞状态与防重复恢复，并对自定义 `ledger_path` 执行严格项目根目录约束；`cli_plan_review_commands.py` 拦截 `--output` / `--receipt-output` 与显式/默认/`check-gate` 同级账本路径碰撞（`output_path_collides_with_ledger`）。
- **物理子包分工**：
  - L4 编排层：`synodx/orchestration/plan_review/{plan_review_primitives,plan_review_scope_binding,plan_review_roster_and_receipt,plan_review_gate_checker,automated_plan_review_seats,automated_plan_review_runner}.py`；
  - L2 策略层：`synodx/policy/plan_review/{plan_review_policy_primitives,plan_review_submissions,plan_review_r2_submissions,plan_review_convergence,plan_review_visibility_and_seats,plan_review_grounding_and_prompts,review_scope_cascade_rules,routine_review_scope_policy,working_tree_quorum_rules}.py`（源模块保留完整兼容门面）；
  - L6 消费与工作区审监作用域：`synodx/interfaces/cli/{dispatch_working_tree_scope,dispatch_working_tree_runner}.py`。

## 2. 工作流推荐、业务解耦与多方发布条件（§8.5）

- **设计输入快照与业务解耦**：`ProjectAdapter` 生成带 revision/digest 的设计输入快照；缺必要业务事实时阻断依赖发布，不得用社区模板臆造项目事实。通用模板只引用 capability、职责槽位、工件合同与 gate；不同项目复用同一模板时互不继承人员/宿主绑定或审核结论。
- **覆盖矩阵与状态四分**：评审按「合同条目 → 主审席 → 交叉复核席 → 证据 → 结论」核验；模型自报“已读完”不算证据。明确区分 `review_passed`（评审通过）、`published`（版本可引用）、`active`（可供派发）与 `run_succeeded`（实例成功）；任何候选修改均使旧通过票失效。
- **策略防自改**：对引导模板或 `ReviewPolicy` 自身的更改必须由当前已授权策略审查，新策略不得批准自身变更；必需作者交付、必需席位与上游准入不因预算耗尽或事后监督追认而免除。

## 3. 本域可否决验收判据（原 §11 #31、#32、#33、#34）

- **#31**：推荐方案引用可核验项目快照、模板与依据；缺必要事实不能生成可发布方案；同一通用模板经两类项目绑定运行且内核不含领域命令或固定宿主角色。
- **#32**：少于两席独立审核身份、作者自审、同身份重复投票、缺必需席位、存在 `blocking`、票据过期或校验失败均不能发布；结构化入口亦不可跳过门槛。
- **#33**：候选修改、约束漂移与并发基线冲突不能复用旧票；超时不视为接受；超过两轮仍有未闭合具名问题时继续，无恢复依据不盲重跑，暂停或限额触发时阻断派发。
- **#34**：引导模板可直接运行不递归设计自身；候选不能修改审查自己的策略；前端分开展示已评审、已发布、已激活与实例实际成功。
