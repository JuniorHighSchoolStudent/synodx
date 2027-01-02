# 调度器触发权威、周期、资源与预算合同

- **范围**：承接原 `docs/design.md` §7.1（单项目触发权威）与 §7.3（资源与预算）核心合同，以及 §11 调度核心否决判据（#1、#6、#9、#10、#16、#49）。
- **维护责任 / 权威**：从属 [docs/design.md](../../design.md#7-调度与恢复合同) 与 [AGENTS.md](../../../AGENTS.md)，由调度器内核维护者更新。
- **状态**：有效（核心约束与按池 AIMD 并发已实现；完整常驻守护触发器持续演进）。
- **来源**：`synodx/orchestration/pipeline/runner.py`、`synodx/policy/routing/scheduler_priority_queue.py`、`synodx/orchestration/scheduler/scheduler_hub_capacity.py`。

## 1. 一个项目一个触发权威

OS 计划任务仅用于拉起/守护 coordinator，**工具自身持久 Scheduler 才是唯一派发权威**；模型只提交提案或受派工作，不得自行抢锁或改写队列。

- **六类触发**：手动 `run`、固定 `interval`、带时区 `cron`、上游交付事件、`retry_due` 与 `unblock`。优先事件驱动，定时 tick（如默认示例 60 秒确定性检查）仅作恢复与外部条件复查，未变化不调用模型、不发消息。
- **Tick 确定性顺序**：核对存活与 claim → 验证配置 → 读取原任务及依赖 → 合并重复触发 → 资源准入 → 派发有限 attempt → 发布变化事件。配置失败停止新派发但继续观察与取消在途任务。
- **去重与防饥饿**：语义去重键 `(project, work_ref, action, input_digest)` 持久化于 UTC；睡眠/宕机错过的多次定时合并检查一次（`coalesce`）。就绪选择按「满足前置的接收/复核 → 阻断解除续作 → 常规实现」排序，采用优先级加权 HRRN（最高响应比优先，$R = w_c(1 + W_{\text{eff}}/\hat{S})$，`max_aging_boost=2`）连续单调老化，确保 `execution_wave` 与 `background_gc` 不抢占 `P0` 但永不被 `P1/P2` 永久饿死。
- **具名未派发原因**：未派发必返精确原因：`dependency_pending` / `opinion_blocking` / `account_busy` / `workspace_busy` / `awaiting_owner` / `budget_exhausted` / `capability_missing` / `project_paused`。到期的真实义务即使无内容变化也生成待处理事件，模型判断不得吞掉必需事件。

## 2. 资源互斥、按池 AIMD 并发与预算

| 资源/预算维度 | 约束合同 | 不变量 |
|---|---|---|
| 容量声明 | 支持 `account:<group>`、`worktree:<path>`、`project:<id>:integration`、`device:<resource_id>` | `scheduler.max_parallel` 默认 `4` 且可配正整数；严禁暗设固定 2 路瓶颈 |
| 单树单写 | 单 writer/工作树、单 integration writer；同一会话不可并发续接 | 调低容量上限仅停止补发，不强杀在途 attempt |
| 按池 AIMD 与延迟梯度 | 按 `backend_pool_id` 独立维护自适应并发（`default_limit=4`，429 乘性退避、Gradient2 非对称 EWMA 延迟膨胀与超时温和降载、成功加性恢复，支持 `export_state`/`restore_state` 跨进程快照） | 共享同一后端源池的多模型共用额度与权重，不重复获配额 |
| 预算与计量 | 硬执行单次墙钟、并发与显式成本/调用限额；运行时不可计量时标 `unknown` | 要求硬上限但 `unknown` 时拒派；不将 `unknown` 视为 `0`；额度耗尽转 `awaiting_owner` 不静默换模型 |

- **目标达成停止原则**：审核与修复以目标达成和未决 finding 独立关闭为停止条件，不硬编码轮次或总调用数；瞬时通信错可退避重试，权限拒绝、输入变更与断言失败不盲重跑。
- **全量池重选与合法等待**：每个阶段从当前启用的全量池重新选席，先核池开关、角色、权限、家族、证据、额度和预算。同一就绪集合内比较可行组合，避免低档任务占住唯一 E1。配额、写锁或等待用户决定是合法等待，不得记成漏派。跨包联合预留随工作台 P2 验收，不写成已经全部实现。现行具名未派发原因已经落地。

## 3. 本域可否决验收判据（原 §11 #1、#6、#9、#10、#16、#49）

- **#1**：同一任务重复触发及两个 coordinator 同时启动只产生一个有效 claim；新配置不改变在途身份。
- **#6**：共享同一后端源池的多模型 profile 共用配额容量与频度权重；源池停用、模型不可用、`usage unknown`、认证过期均可明确阻断并解释原因。
- **#9**：外部裁定阻断允许切换无依赖备用包；无就绪任务不反复调用 LLM“继续”。
- **#10**：工作机睡眠/重启后合并错过 tick；含空格与中文路径、Windows 进程树及 stdin UTF-8 均实际验证。
- **#16**：`why` 的等待原因、下一调度与 Scheduler 实际决定一致；暂停仍可观测；定时与事件同时触发不重复执行；老任务不永久饥饿。
- **#49**：到期的真实义务无内容变化时仍触发；模型判断吞掉必需事件、把 60 秒当模型调用周期或新增第二套调度系统均不得接收。

## 4. 子域路由

- 租约、围栏与崩溃恢复：[lease-and-recovery.md](lease-and-recovery.md)
- 波次并行 DAG 与写集：[wave-dag-and-trellis.md](wave-dag-and-trellis.md)
- 候选选路与成本均衡：[selection-and-cost.md](selection-and-cost.md)
- 探测证据与冷却周期：[probe-lifecycle.md](probe-lifecycle.md)
- 级联免费优先路由：[cascade-free-first-routing.md](cascade-free-first-routing.md)
- 审监能力路由与波次：[audit-capability-routing.md](audit-capability-routing.md)
- 多项目调度枢纽：[multi-project-hub.md](multi-project-hub.md)
