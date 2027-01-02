# 多项目调度枢纽、审批绑定与扇出确认合同

- **范围**：承接原 `docs/design.md` §11.3（单实例多项目调度路由与审批闭环）、§11.4 第 2–4 条（会话级有界授权、异构 HEAD 扇出确认与能力权重矩阵）及多项目结果查询合同。
- **维护责任 / 权威**：从属 [docs/design.md](../../design.md#113-单实例多项目调度路由可视化配置与审批闭环合同ac-prod-mobile-scheduler-routing) 与 [AGENTS.md](../../../AGENTS.md)，由多项目调度层维护者更新。
- **状态**：有效（已实现并经跨家族审监验证）。
- **来源**：`synodx/orchestration/scheduler/unified_scheduler_hub.py`、`synodx/orchestration/mobile/mobile_task_turn_approval.py`、`synodx/orchestration/scheduler/fanout_confirmation_store.py`。

## 1. `scheduler_routing` 与单实例多项目枢纽

- **三层配置 `scheduler_routing`**：`scheduler_routing_policy.py`（Layer 2 纯裁定，0 条 Layer ≥3 导入）声明 4 键：`default_route`（`direct_turn` / `approval_gated`）、`default_preferred_pool`、`allow_auto_failover: bool`、`max_concurrent_projects: int ∈ [1..8]`（默认 `2`，主项目全局生效 `effective_scope: "hub_primary"`，约束同时活跃项目数而非单池并发）。未知子键 fail-closed 报 `scheduler_routing_unknown_field`。
- **权限与只读门禁**：将项目 `mode` 从 `observe` 升为 `active` 或重复设置 `"active"` 须 `owner` 鉴权并签发 `owner-mode-authorization/1`（`403 owner_required` / `owner_authorization_required`）；`mode_authorization` 不可直接补丁修改（`mode_authorization_immutable`）。`observe` 项目禁止 `work`（`project_observe_only`），`ask` 强制要求执行器声明 `declared_readonly: true`（未声明拒 `executor_readonly_not_declared`）。
- **暂存提交释放与 Hub 启动有界补扫**：可写与只读意图入队前均暂存 `intent_pending_commit`；
  - 暂存期审批动作 `allow_once`/`allow_session` 返 `409 turn_pending_intent_commit`，保留 `deny`；
  - `consume_one_session_intent`（含终态重放）、`consume_pending_session_intents`（消费 `_commit_decisions` 返回的匹配集合）与 `UnifiedSchedulerHub.start` + `tick_once`（`source_ledger_path` 与 `target_project_id` 分离，启动首轮早于 `_thread.start()`，叶锁 `_reconcile_state_lock` 串行化）复用 `_release_committed_staged_turn`。
- **三态源池规范化**：`POST /api/v1/scheduler/dispatch` 区分省略/`__follow_default__`（继承默认偏好池 `pool_pinned=False`）、`"auto"`（按权重选路）与显式 `<pool_id>`（前置拒非法池名 `invalid_pool_id` 并置 `pool_pinned=True`）。
- **对称双约束池容量、跨项目公平欠额与字节逃生阀**：`UnifiedSchedulerHub` 强制 `total_active(pool) < hub_pool_limit` 且 `project_active(project_id, pool) < project_pool_limit`；在 `max_concurrent_projects` 竞争下按跨项目累计派发欠额注入有界虚拟等待（`fairness_wait_bonus_sec`）配合 HRRN 消除单项目垄断；
  - 主动会话轮换除上下文 Token 比例（推荐逃生阀区间 `>= 0.60`，过早轮换触发 `early_compaction_sawtooth_risk` 诊断）外，同步核验请求字节上限（默认 24 MiB `DEFAULT_SAFE_REQUEST_BYTE_CAP` < 30 MB API 极限，超限触发 `request_byte_limit`）；
  - 停止证明未证实（`proven=False`）无论 `ok` 与否均单文件原子落盘 `<turns_dir>/isolation/state.json` 并保留池占用（`ok=True` 零重试）；仅 `owner` 凭精确版本与幂等键经 `/api/v1/scheduler/isolation/clear` 单次原子解除。
- **L4 物理子包拆分与统一阶段预算/暂停门禁**：调度枢纽的辅助函数、轮换与阶段预算门禁拆入 `synodx/orchestration/scheduler/{scheduler_hub_helpers,scheduler_hub_rotation,hub_stage_budget_gate}.py`，外部项目接入拆入 `synodx/orchestration/projects/external_onboard_{inspect,publish,remote}.py`。
  `UnifiedSchedulerHub` 通过 `plan_owner_task_id` 解耦稳定大任务 `task_id` 与演进 `plan_id`（仍阻断跨任务盗用已批方案 `task_plan_mismatch`），统一联锁项目级 `owner-action-inbox` 暂停与单任务 `feature-lifecycle` 暂停，并提供 `reserve_feature_stage_budget` / `settle_feature_stage_budget`（`stage-budget-ledger/1`）在外部派发前原子预留额度、`not_started` 仅记技术重试不扣修订上限。

## 2. 审批前零执行、零 TOCTOU 与有界会话授权

- **不可变审批绑定（`mobile_task_turn_approval.py`）**：15 个创建字段物理不可变，`awaiting_approval` 批准前零执行；仅 `owner` 可经 `/api/v1/scheduler/approve`（`allow_once` / `deny`）放行。启动前 `verify_launch_binding` 一次渲染提示并核验 11 键 `executor_fingerprint`、`frozen_prompt_sha256`、`command_digest`、`resolved_model` 与实时 HEAD，通过后以 UTF-8 原始字节透传 `frozen_prompt`，消除 Windows CRLF 漂移与 TOCTOU。
- **有界会话级授权（`allow_session`，`session-grants/1`）**：`<turns_dir>/grants/state.json` 严格绑定 9 键（`project_id`、`session_id`、`mode`、`approved_pool`、`approved_model`、`executor_fingerprint`、`required_permission`、`revision`、`frozen_effort`），默认 `ttl_sec=1800`（上限 `14400`）、`max_uses=20`（上限 `100`）。
- **授权消费与即时吊销**：同 `turn_id` 幂等不重复扣次，HEAD 漂移/过期/吊销/耗尽安全回落 `awaiting_approval`；支持 `/api/v1/scheduler/grants/revoke` 即时吊销；`{effort}` 槽位仅接受白名单值（非法返 `400 invalid_effort`）。
- **客户端审批防重放**：审批超时、不可信响应或 `409` 冲突后刷新待办并按 `(project_id, turn_id, approval_digest)` 锁定旧摘要，阻断同一旧摘要跨 `allow_once`/`allow_session`/`deny` 重发直至同步取得新有效摘要。
- **移动端跨项目与操作者隔离恢复**：按项目与已核实操作者隔离草稿、附件、预览与恢复入口；启动前及写回前均执行 fail-closed 二次实名核验（不回落历史缓存），操作者切换、注销或身份不可核验时立即中止且不回填原正文与附件；目标路由非 2xx（如 503）或异常时禁用恢复与提交（仅显不含敏感正文的“恢复不可用”提示），直至重新收到可信 2xx 路由与同身份可核验回合后方可重建恢复入口，且绝不覆盖用户新草稿。
- **空输入与损坏/无身份事务防护**：空输入提交仅做纯只读待处理事务检查（保持本地存储零写删、零幂等键申请、零派发请求）；存在损坏事务或无身份旧事务时展示显式清理入口，回滚锁与确认后本地持久化失败维持 fail-closed 阻断重复提交，放弃无身份旧事务后须由当前操作者重新输入并使用新幂等键（前端提示与清理不替代服务端审批）。

## 3. 多项目异构 HEAD 扇出确认与结果查询

- **两阶段确认（`coordinator-fanout-confirmations/1`）**：多目标提案逐项声明独立 `items[*].expected_revision`（暂存期校验实时 HEAD 且零 turn 创建，`ttl_sec ∈ [1..86400]`）；`owner` 经 `POST /api/v1/scheduler/fanout/confirm` 核验 `proposal_digest` 与逐项目实时 HEAD 后按确定性 `deterministic_fanout_turn_id` 幂等入队。任一项目版本漂移时对全部活跃态统一补偿（`queued`/`awaiting_approval` 取消 `fanout_aborted_revision_drift`，`running` 置 `cancel_requested=True`）。
- **只读结果查询（`fanout-result/1`）**：`owner` 经 `GET /api/v1/scheduler/fanout/result` 凭唯一 `fanout_id` 与 `expected_digest` 查询逐项状态；仅已确认且全部证实成功的非空集合可报全部成功，不可读回合标 `unknown`，任一项目不可见或有歧义返 `404`，摘要不符或复核变化返 `409`；查询绝不触发派发、补偿、唤醒或过期写回。
- **跨入口能力矩阵共享**：`<project>/.git/synodx/project-capability-matrix.json` 配合全局 `~/.synodx/turn-executors.json` 回退打通 CLI `dispatch` 与多项目枢纽的加权均衡；只读端点对 `viewer` 执行整响应白名单脱敏（物理省略 `default_preferred_pool`、模型名与命令基名）并前置拦截 `413 payload_too_large`。
