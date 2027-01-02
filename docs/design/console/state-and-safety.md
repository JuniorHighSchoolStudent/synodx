# 状态监控、简单模式与身份脱敏安全合同

- **范围**：承接原 `docs/design.md` §7.6（Monitor 六维观测与当前状态维护）、§11.2（简单模式只读投影与必显安全不变量）、跨面 `viewer` 脱敏与权限降级清屏边界及 §11 判据 #15。
- **维护责任 / 权威**：从属 [docs/design.md](../../design.md#76-状态监控) 与 [AGENTS.md](../../../AGENTS.md)，由监控与控制台安全维护者更新。
- **状态**：有效（已实现并经跨家族与 Playwright E2E 验证）。
- **来源**：`synodx/interfaces/dashboard/dashboard_snapshot_service.py`、`synodx/interfaces/dashboard/dashboard_simple_mode.py`、`synodx/interfaces/dashboard/dashboard_viewer_redaction.py`。

## 1. Monitor 六维确定性观测与权责分离（§7.6）

Monitor 消费 runtime 事件、进程句柄、原任务与证据引用，绝不以模型周期自报状态作为数据源；**仅 Scheduler 可改写调度状态或决定重试/取消**。

| 观测维度 | 确定性数据依据 | 严禁混淆的情形 |
|---|---|---|
| 主机与进程 | coordinator 心跳、PID、创建时间、退出码 | PID 存活 ≠ 模型正在推进 |
| 会话活动 | `session_id`、结构化事件、权限等待 | 流输出活跃 ≠ 产物完成 |
| 工作进展 | 原任务阶段、最新提交、有效 artifact/checkpoint | 重复输出或仅心跳不算新进展 |
| 证据当前性 | 输入摘要、review HEAD、receipt digest | 曾通过测试 ≠ 对当前提交仍有效 |
| 依赖与阻断 | 原任务前置、监督意见、owner 与恢复条件 | 等待 owner ≠ 进程卡死 |
| 资源与预算 | claim、源池并发、墙钟与 usage 来源 | `unknown` ≠ 零消耗或空闲 |

- 活跃执行以单调时钟算超时，重启结合 UTC 持久时间对账；缺失标 `unknown`，过期标 `stale`；Monitor 故障导致观测不可信时冻结新写任务。

## 1.1 目标任务页与写命令（四区为 `planned`）

目标任务页顶部固定任务编号、项目、当前版本、预算余量、正在等待的决定和上次事件时间。阶段路线、工作包图、审批与审监设置、收件箱与成本四个区域共用同一事件游标。这一整页仍在分批实施，当前控制台还是活跃任务卡片和快捷回合。

命令写操作校验用户身份、项目权限、期望版本和幂等键（`COMMAND_RETENTION=256` / `PROCESSED_INTENTS_CAP=256` 有界保留）。相同请求返回已记录结果，同键异载拒绝，过期版本必须刷新。工作台、CLI、MCP 和受托端共享 `<runtime_dir>/event-stream/` 跨进程持久事件游标流（`PersistentEventCursorStream`）；事件出现缺口时返回 `resync_required`，先补快照再按游标续读。

收件箱里的倍率为零，只表示本项目的计量口径。不能据此写成供应商零收费。费用未知保持 `unknown`，不按免费显示。

## 2. 默认当前视图退场与不消失红线（L1）

- 默认「当前工作」视图仅呈现有效活动项、未闭合阻断与待用户处置事项，按 `WorkRef` 与语义事件去重；已完成、取消、撤回、合并或被替代项退出默认当前视图并保留原件与 `supersedes/superseded_by` 指针。
- **未闭合阻断不可消失**：单条有效未闭合阻断无论距今多久均保留在当前待办，不因超时或页面清理自动消失；过期观测/评审标 `stale`/`unknown` 退出有效通过票集合。

## 3. 简单模式只读投影与 4 类必显安全警示（§11.2）

- **配置与投影边界**：三层配置声明 `ui_mode`（`simple` / `expert`，默认 `expert`，非法拒为 `ui_mode_invalid`）；`dashboard-simple-mode-view/1` 为纯只读投影，不改写原快照、不放宽内核门禁。模式切换经 CSRF + `expected_sha256` 持久化，失败立即回滚。
- **4 类必显安全与真值警示（`hideable: False`）**：① `permission_request`（权限/人工求助）；② `execution_failure`（执行失败/阻断）；③ `pool_blocked`（整池配额耗尽、能力矩阵损坏 `matrix_corrupt` 或实际调度撞门禁 `scheduler_pool_disabled_by_gate`；仅用户主动停用常态且无配额耗尽/矩阵损坏时抑制静态噪音）；④ `executor_failover` 与实调模型真值 `observed_model_id` / `unknown`。快照失败、身份不匹配或存在任一警示时跨全页签必显；简单模式隐藏 6 个专家治理面板但绝不隐藏安全警示。

## 4. `viewer` 跨面脱敏与权限降级隔离

- **全出口白名单脱敏**：Snapshot、SSE 与游标通道对 `viewer` 统一裁剪敏感明细（`dev_execution_telemetry` 仅留 7 键安全白名单、`cost_breakdown`/`slice_task_summary`/`default_preferred_pool` 与命令基名物理省略、标识符幂等确定性匿名化），禁止通过次级接口回流 Owner 字段。
- **权限降级与跨项目防残留**：从 Owner 降级至 Viewer、收到 401/403、登出、切换项目或收到 HTTP 200 权限漂移游标时，前端各模块按权限代际（`authEpoch`）立即擦除特权草稿、缓存、待办与详情并使旧在途响应失效，防跨项目误操作冷却或重复提交。

## 5. 本域可否决验收判据（原 §11 #15）

- **#15**：人工权限等待、长工具执行、进程假活、无新进展与观测过期在监控中可区分；监控离线不显示全绿，不触发第二 writer。
