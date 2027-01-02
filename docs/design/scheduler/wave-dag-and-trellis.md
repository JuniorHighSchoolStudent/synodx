# 波次并行 DAG、写集认领与 Trellis 清单合同

- **范围**：定义工作包（WP）拆解、不相交 `declared_write_set` 认领、拓扑波次并行编排、Trellis 规范上下文投影、外部项目增量验证选择器与原 §11 判据 #8、#11、#47、#48。
- **维护责任 / 权威**：从属 [docs/design.md](../../design.md#7-调度与恢复合同) 与 [AGENTS.md](../../../AGENTS.md)，由编排层维护者更新。
- **状态**：有效（已实现并经跨家族验证）。
- **来源**：`synodx/orchestration/dispatch/business_dag_orchestrator.py`、`synodx/orchestration/dispatch/wave_worktree_integrator.py`、`synodx/storage/fencing/disjoint_writeset_claims.py`、`synodx/interfaces/cli/dispatch_wave.py`、`synodx/interfaces/cli/dispatch_wave_manifest.py`、`synodx/interfaces/remote/mcp_orchestration_tools.py`。

## 1. 不相交写集与波次并行编排

- **物理路径规范化认领（`disjoint_writeset_claims.py`）**：工作包声明结构化 `declared_write_set`，规范化至真实 `worktree_root` 相对路径并拒绝越界、软链与联接点。同一波次内仅允许写集两两不相交的 WP 并行派发；共享索引或上层文档（如 `docs/design.md`）统一排入下游串行波次（Stage B）。
- **DAG 依赖、HEFT 关键路径与参数隔离（`business_dag_orchestrator.py`）**：真实依赖仅阻塞受依赖 WP 的派发或接收点，不串行化无关模块组；`dispatch_ready_wave` 按未完成子图的 HEFT 底部向上秩（`upward_rank = stage_weight + max_succ(upward_rank)`）、未完成依赖出度与声明序确定性排序，优先将有限并发槽位与写集分配给关键路径瓶颈节点（`critical_path_ranks()` 只读暴露）；`free_trial_min_rank`、`task_trait` 等引擎独占参数禁止外部注入；阶段自身 `exec_role` 优先于外部 `"auto"` 哨兵，活跃 claim 内禁止换席。
- **多 WP 隔离工作树与原子波次收割（`wave_worktree_integrator.py`、`dispatch_wave_manifest.py`、`coop_dispatch_wave`）**：
  - 每个并行 writer 在独立临时工作树中基于冻结的 pre-wave dirty overlay 与固定 40 位 `head_commit` 执行；任一 WP 写集越界、校验未通过（强制复用 `_av_verification_ok` 验证 `verification.status == "passed"`）或宿主 `HEAD` 漂移（`ephemeral_worktree_head_drifted`）均整波回滚且宿主工作树零污染；若子进程停止状态不可证（`WaveWpStopUnprovenError`），租约持久化进入 `worktree_isolated` 隔离态，拒绝 `reap_dead_scheduler_leases` 自动回收，须显式证明停止后方能释放。
  - CLI `dispatch --wave-manifest <path> [--wave-max-workers N] [--wave-dry-run]` 支持本地 owner `verify_cmd` 或项目配置白名单 `verifier_id`；远程 MCP 工具 `coop_dispatch_wave` 严格关闭自由 `verify_cmd`（`require_approved_verifier=True`），仅接受项目配置 `approved_verifiers`（纳入 `config_governance_digest`）中预注册的单行命名 `verifier_id`。
- **L6 波次子包分工与兼容门面**：`dispatch_wave.py` 作为薄兼容门面，重导出 `synodx/interfaces/cli/dispatch_wave_{validation,policy,worker}.py` 三个单一职责物理子模块（输入校验与锁守卫/策略快照与候选过滤/波次执行与 worker），保持既有调用方符号对象身份不变。

## 2. Trellis 上下文投影与增量验证边界

- **非侵入 Trellis 自举投影**：通过 `--trellis-task` 读取 `.trellis/tasks/<id>/` 与 `.trellis/spec/` 规范注入上下文，不把业务项目规则硬编码入通用内核；纯 `task_prompt` 复杂度判定不受规范与附件长度污染。
- **增量验证选择器（`GateAdapter`）**：`verify --changed --base <ref>` 按变更域与 AST 影响域路由（详见 [testing-and-ci.md](../governance/testing-and-ci.md)）：纯文档/配置变更走秒级 `VERIFY_MODE=docs_only` 文档与架构真值门禁快车道；Python 模块变更仅跑受影响测试集与全治理门禁；触及核心门禁模块、未知路径或 Python 改动无映射测试（`no_mapped_tests`）时 fail-closed 退回全量验证（`VERIFY_MODE=full_fallback`），绝不将空测试集记为通过。外部项目自定义选择器归属对应 `ProjectAdapter`/`GateAdapter`，无增量能力时如实申报。
- **阶段职责模板约束**：阶段模板（如规划/评审/发布清单）仅按任务激活，不可降低本仓独立审监门槛，任何外部 `ship` 技能自带的 `push`/`merge`/`deploy` 权限不得隐式生效。

## 3. 本域可否决验收判据（原 §11 #8、#11、#47、#48）

- **#8**：外部项目无关主线提交不触发全量重验，相关输入改变按 `GateAdapter` 增量选择器只验受影响范围；所有领域状态仍由原项目权威入口写入。
- **#11**：插件升级、权限策略变化及新增依赖只用于新 attempt；缺能力不降级成 `unrestricted`。
- **#47**：阶段职责模板仅按任务激活；作者自审或同 session 换角色计独立票均不得放行；修复后旧通过票失效，以旧票接收必拒。
- **#48**：发布阶段只输出清单或沿既有授权；上游 `ship` 技能获得的 `push/merge/deploy` 权限不得生效；上游信息性设置不能降低本仓独立审核门槛。

## 授权模块与操作

项目所有者先确认目标和架构。新架构评审可省略具体文件清单。获得正式批准后，使用下列命令把可写模块和权限绑定到当前项目的父方案。旧批准只有在显式授权后才采用模块规则，原审核票、冻结正文和文件清单保留原样。

```sh
python -m synodx plan-review authorize-modules --project . --plan-id my-feature --spec scope.json
```

以下 `scope.json` 为模板。将两个占位值替换为父方案的冻结正文摘要和当前提交号。

```json
{
  "plan_sha256": "<64 位小写十六进制摘要>",
  "expected_head": "<40 位小写十六进制提交号>",
  "previous_grant": null,
  "revision_scope": "linear",
  "usage_scope": "multiple_integrations",
  "modules": [
    {"root": "src/renderer", "extensions": [".py"], "permissions": ["write"]},
    {"root": "public/generated", "extensions": [".css", ".js"], "permissions": ["write", "delete"]}
  ]
}
```

- `root` 指定互不重叠的仓库相对目录。路径逐段匹配，`src/renderer2` 不属于 `src/renderer`。不得传仓库根、通配符、隐藏目录、链接或路径别名。`write` 允许新建与修改。整合时根据真实删除集验证 `delete`。
- `exact_head` 绑定指定提交，`linear` 允许可验证的单父后继。`single_integration` 仅允许一次原子整合，可包含多个并行包，切换阶段不能重置。多轮执行选择 `multiple_integrations`。每次派发仍须持有独立写租约。
- 首次授权使用 `previous_grant: null`。更换边界时填入上一份返回的 `grant_digest`，撤销时同时传入空 `modules`。旧版本、失效的治理策略、被替代的父方案、无法证实的停止状态均不允许继续写入。越界时只申请所缺权限，无需重审未改变的架构。
- Scheduler 从当前模块盘点已有文件，允许提出尚未存在的文件。先检查每包的精确路径与冲突，再按当前版本派发。写回前重新核对授权、基线和实际改动。记录按授权版本隔离，旧进度保留，先前在途执行未完成时禁止切换版本。

## 按验收结果滚动拆包

项目所有者通过[已批准方案的执行入口](../collaboration/workflow-and-plan-review.md#4-本地确认后的-feature-执行参考feature-execution1)确认一次目标。Scheduler 从项目账本验证原方案，读取摘要匹配的冻结正文。每轮只规划有证据支持、当前可以交付的工作。以下是输入模板，使用前需替换父方案身份、作者家族和验收器标识。

```json
{
  "schema": "feature-execution/2",
  "plan_id": "<已批准的方案 ID>",
  "plan_sha256": "<冻结正文摘要>",
  "author_family": ["<实际作者家族>"],
  "acceptance_verifier_id": "<项目注册的目标验收器>",
  "max_workers": 3,
  "max_repairs": 1,
  "max_rounds": 8
}
```

- 项目在 `approved_verifiers` 中注册只读目标验收器和包级验证器。目标验收器在项目根目录执行，成功退出后只输出一个 [`feature-observation/1` 对象](../configuration.md)。事实应包含可用的实际接口、测试结果或产物摘要。仅提供允许传给规划席的信息。按缺口描述区分可执行工作和权限、材料等阻断。
- 只读 PLAN 席收到冻结目标、当前观察、已验收文件摘要、候选路径和可选验证器。它只提交本轮建议。Scheduler 分配工作包身份，检查文件互斥、父授权和执行基线。每个包使用独立隔离工作树并取得新的审核证据。规划席没有审批权。先前已验收的成果保持只读。
- 并发数为 1 至 16。包级修复预算为 0 至 3 次。每轮全部包验收后再检查整体目标，最多规划 1 至 64 轮。即使所有包通过，也必须有独立的目标验收结果才能结束。重复观察无进展、输入漂移、证据不足和超限都会暂停推进。未证明停止的尝试禁止重发。项目适配器只能在确认隔离执行已停止且零写回后诊断拒收原因，修订仍须通过相同授权和复核。
- 本地运行目录的 `feature-runs/<任务摘要>/rolling/progress.json` 记录原文件清单模式的观察、轮次和结果。模块授权使用同目录下的 `scope-<版本>/progress.json`。`steps-<轮次>.json` 记录当前包状态。外部条件解除后，用相同确认文件重新检查。相同任务的并发启动受锁保护，变更目标、基线或策略不能复用旧进度。

模块授权由 `synodx/orchestration/plan_review/module_authorization.py` 校验。滚动执行由 `synodx/orchestration/pipeline/rolling_feature.py` 协调，调用现有的 `run_feature_steps` 和 `FeatureWaveBarrier`。命令适配在 `synodx/interfaces/cli/feature_planning.py`。

### 按工作包复用检查点

模块决定读写边界，授权的提交范围决定能否在当前版本继续。Scheduler 对每个包单独判断哪些成果仍可复用。

1. 模块模式下，规划席为每包提交精确写集 `paths` 和 `metadata`。例如 `{"read_set":["lib/schema.py"],"depends_on":[]}` 表示依赖一个非写入输入。逻辑依赖填写已验收包 ID。读取上游产物时，Scheduler 自动补齐对应依赖。同轮禁止读写交叉。
2. Scheduler 校验路径与依赖，在 `package-checkpoint/1` 中绑定任务、验证器、输入与写前内容摘要及上游证据。验收后，`checkpoints` 按包保存修订号、产物和执行、审核回执的摘要。执行和审核仍绑定当次 HEAD。
3. 恢复时，Scheduler 按依赖顺序重验。无关提交即使发生在同一模块，也不会重跑已验收包。读集或产物变化时，`invalidated` 记录本包与下游的原因，`reusable` 保留独立包。项目验收器重新判断实际缺口，未提交修改仍受保护。回执不一致时停止复用。
4. 旧记录缺少包级依赖时，保留原始验收历史并重新观察目标。规划席须完整声明输入，未声明的隐式依赖由项目验收器检查。

## 派发前纠正、过程监督与集成证明

已开启监督的受管波次在首次尝试启动前，按当前执行者身份复核冷却记录。只有同源池、同型号、同能力档和同执行指纹的有效冷却，才允许一次重选。绑定不可替换或替补费用资格不明时保留阻断。已有执行或停止不明的尝试不能走这条路径。

- 波次过程监督（`dispatch_supervision.py`、`dispatch_wave_supervision.py`）对执行回执运行零模型确定性检查：选中付费执行席（`credit_multiplier > 0`）且候选跳过列表含免费执行候选（`0.0`、排除审计通道与合法排除原因）因空原因或 `probe_budget_deferred`/`unprobed_or_expired`/`quota_evidence_missing` 被跳过时，自动标 `free_skipped_unexplained=True`（`STATUS_SUSPECT`）触发有界 S3→S2 监督。
- S3/S2 监督选席（`_resolve_tier_seat`）显式覆写 `cost_balance_mode="cost_first"` 与 `ranking_preference="cost_first"`，在同档位内恒选最低成本模型，同时保留 `allow_paid=False -> paid_not_allowed` 门禁。

提交后，项目可用 `python -m synodx lookback --project . --mode full --audit-receipt <受管回执路径>` 验证一组已审工作包。多个回执重复传递该选项。回执保留在运行目录中，仓库只提交交付文件。审核快照、首次集成提交与当前文件必须相符，随后修改又改回也会被拒绝。该入口不能混用自报清单或首次引导标记，结果仅覆盖给出的工作包。

### 普通工作包的审核成本

[阶段分组](../../../synodx/orchestration/pipeline/frontier_review.py)负责组合候选和关联证据，[审核入口](../../../synodx/interfaces/cli/dispatch_review_metadata.py)负责识别重复请求。

项目开启常规/合包审核后，调度器按实际文件、任务风险、父授权及 `l1_tier_policy` / `l2_tier_policy` 选席，普通实现包不能仅凭 `milestone` 标签升为 `major`。L1 `routine` 与 L2 `milestone` 统一启用 `cost_first` 最低成本路由：
`free_s1_first` 优先选零倍率（`0.0`）异族 S1、其次 `tier_s2` 并阻断付费或未知费用的 S1 溢出；`s2_only`（或 `legacy` + `prevent_routine_s1_spillover=true`）仅允许 `tier_s2`；`free_s1_only` 仅允许零倍率 `tier_s1`。审监计费（`_audit_credit_resolution`）按归一化真实席位档位与 `model_tier_overrides` 解析，避免将 S2 误按 `tier_s1` 计价；正式席位不足时暂停，零票顾问不顶正式票。

- 未绑定父方案的纯文档和经核验的指标同步先过本地文档门禁。返回 `local-verification/1`，不生成正式审核票。核心门禁和非豁免保护文件仍需集成审核，缺少明确的重大审核请求或父授权时返回 `aggregate_review_required`。
- 未绑定阶段的普通正式审核请求先做本地差异检查与 Python 语法检查，返回 `stage_review_pending` 等待阶段收口（不代替项目验收）。启用阶段审核的滚动执行先对各包独立验证，再按阶段、风险和文件数合并候选：整包超字节预算时先尝试完整统一差异与摘要清单，仍超限时才分片（不截断内容、不扩大读取权限）。
- 阶段审核排除全部作者家族，通过后各成员共享组回执并在检查点核对包版本、文件与依赖摘要；仅重做明确退回的成员，无法定位时暂停。
- 核心审核只读取当前任务目录内同一组的候选、退回意见和原始审核回执。组身份绑定任务、阶段与成员定义，修订号单独记录。跨任务不能共享审核状态，切片名相同也不能推断继承关系。恢复时复验已落盘的组回执，已进入审核却缺少回执时暂停。已核验的退回回执用于生成增量清单，只投递变化文件及原退回意见。移出范围的文件列入移交清单，不能计为已验收。每次签收仍绑定当前完整候选与正式席位要求。缺少可信退回证据时暂停。
- 每份工作树候选按项目、治理策略、当前提交、文件摘要和审核层级预约。相同候选并发只启动一次。重复请求要核对作者、任务、授权及原始席位证据，改名不增加预算。进程在正式派发前退出且没有运行目录时可重新预约。已可能执行但缺少有效回执时保留阻塞。只有写集外漂移允许原绑定再检查一次。
