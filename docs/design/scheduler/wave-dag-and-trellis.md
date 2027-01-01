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
- 本地运行目录的 `feature-runs/<任务摘要>/rolling/progress.json` 记录观察、轮次和结果，`steps-<轮次>.json` 记录当前包状态。外部条件解除后，用相同确认文件重新检查。相同任务的并发启动受锁保护，变更目标、基线或策略不能复用旧进度。

滚动执行由 `synodx/orchestration/pipeline/rolling_feature.py` 协调，调用现有的 `run_feature_steps` 和 `FeatureWaveBarrier`。命令适配在 `synodx/interfaces/cli/feature_planning.py`。
