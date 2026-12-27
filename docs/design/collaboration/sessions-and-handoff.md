# 角色握手、会话续接、轮换交接与意图消费合同

- **范围**：承接原 `docs/design.md` §7.7（角色握手与交接）、§7.8（暂停、继续、长程轮换与断续开发）、§11.1（会话线程续接与跨会话消息）、§11.4 第 4 条（`start-intent` 三阶段消费）、单项意图消费及 §11 判据 #18、#37、#38、#39、#40、#46。
- **维护责任 / 权威**：从属 [docs/design.md](../../design.md#77-角色握手与交接) 与 [AGENTS.md](../../../AGENTS.md)，由会话与交接层维护者更新。
- **状态**：有效（会话账本、消息总线、轮换交接与意图消费已实现；终态会话超窗自动折入历史标为 `planned`）。
- **来源**：`synodx/session_thread_handoff.py`、`synodx/cross_session_messenger.py`、`synodx/session_intent_consumer.py`。

## 1. 显式角色握手与暂停/断续开发（§7.7 & §7.8）

- **握手状态机**：`offered → acknowledged → accepted | changes_requested | rejected`；`offered / acknowledged → cancelled | expired`。`ack` 不是评审通过，超时/失联不生成 `accepted`；重复请求按 `idempotency_key` 幂等复用，同 key 异载拒绝；响应通过 `expected_revision` CAS 更新；返工保留前轮完整握手原件。
- **暂停与启动边界串行仲裁**：暂停仅禁止新派发，在途 attempt 继续至安全点，依次投影「暂停请求中 → 已暂停派发，仍有 N 项执行 → 已静止」。项目暂停优先于 run 继续请求；已认领未启动 claim 在启动边界复核暂停态；无法证明旧 writer 已停止时阻断续作，禁止 `git reset`/`clean`。
- **可解释断续开发**：仅引用既有运行库、协议事件与项目证据投影，不另建断点库；原生会话恢复必须是 adapter 已验证能力，否则显式标为「新会话接续」并绑定旧交付/恢复包。

## 2. 会话线程账本、跨会话消息与长程轮换（§11.1 & §7.8）

1. **锁安全持久化与不可变身份**：共享 Layer 3 `store_locked_json.py`（进程内 `RLock` + 跨进程 `.lock` + `mkstemp + fsync + os.replace`）；`validate_session_ledger` 损坏即 fail-closed 抛 `session_ledger_corrupt`。`register_session_thread` 仅允许同 ID 幂等保留，篡改 `project_id`/`pool`/`model`/`permission_set`/`revision` 拒为 `session_identity_conflict`。
2. **权限秩表与有界续接**：唯一权限秩表 `PERMISSION_RANK`（`readonly < workspace_write < network_write < full_write`）禁止提权与自签旁路；`allow_native_resume` 默认 `False`，仅在 `adapter_capability.supports_native_resume is True` 时产出 `native_resume` 并绑定 `capability_digest`；跨执行器摘要严格按 `<= 4096` UTF-8 字节边界截断、不改写原文首尾空白，`summary_sha256` 严格绑定截断后实际携带文本并记录 `source_revision`。
3. **权威跨会话消息策略**：策略落盘于 `ledger["policy"]`（附 `policy_digest`），单次调用禁止放宽（`policy_relaxation_denied`）；默认仅同项目+显式关联可见可发并隐藏对端 `native_session_id`；`body_sha256` 取原始 UTF-8 字节，`parent_message_id` 限定于当前 `{from, to}` 会话对并统一返不透明 `invalid_parent_message`。
4. **长程轮换交接（Stage 1 + Stage 2）**：交接回合 `turn.prompt` 仅存非敏感引用 `session-rotation:v1:<rotation_id>:<envelope_sha256>`，信封严格 `<= 4096B`（超限自动落盘 `rotation-manifests/<rotation_id>.json`）；预备态严格隔离审批与派发，`work` 回合零授权继承；`superseded` 会话拒收新消息与意图；Dashboard 提供 `owner`-only 真幂等 `POST /api/v1/sessions/{continue,rotate,recover-rotation}`，锁序单向 `Hub._lock → mutation_scope(store) → locked_session_ledger`。

## 3. 受限 `start-intent` 三阶段消费与 L4 会话退场

- **零隐式起进程**：`submit_start_session_intent` 仅落盘 `status="pending_scheduler"`、`process_spawned=False` 意图，校验 `prompt_summary <= 4096` UTF-8 字节、队列上限与可选 `idempotency_key` 幂等去重，禁止 `full_write` 与任何提权，不绕过 Scheduler 拉起新会话。
- **批量三阶段受控消费（`implemented`）**：`session consume-intents`（`session_intent_consumer.py`，返回 `session-intent-consume/1`）强制要求活跃 `UnifiedSchedulerHub`（缺失返 `503 scheduler_hub_unavailable` 且零账本改写），按三阶段无嵌套锁校验 `INTENT_ALLOWED_PERMISSIONS`（`readonly`/`workspace_write`/`network_write`）、目标项目实时 `revision` 与 `observe` 只读门禁。
- **入队与拒收状态机**：`observe` 下写意图拒 `project_observe_only`、只读意图校验只读执行器；通过后经 `create_idempotent_turn` 入队（写意图进入 `awaiting_approval`，只读意图进入 `queued` 并触发 `hub.wake_project`，全程 `process_spawned=False`）；拒收项单次标记 `status="rejected"` + `decision_reason` 零死循环重试。
- **单项意图消费（`implemented`）**：`POST /api/v1/scheduler/intents/consume-one` 在解析业务参数前先校验 `owner`，仅接受项目、请求会话、意图 ID 与意图摘要，严禁隐式转调批量消费。
- **L4 终态会话与意图自动退场（`planned`）**：终态（`completed`/`cancelled`/`superseded`）会话与已消费/过期意图在超过保留窗口后自动折入历史视图（保留原件与锚点血缘，不消失未闭合阻断），归属后继状态管理强化切片。

## 4. 本域可否决验收判据（原 §11 #18、#37、#38、#39、#40、#46）

- **#18**：未 ack、ack 后无评审、接收者错、输入 revision 过期或重复 key 冲突均不能解锁下游；返工保留前轮完整握手。
- **#37**：双击启动或过期 revision 启动只产生一次有效派发或被拒，不产生重复 run/writer。
- **#38**：暂停竞态下到达启动边界的 claim 被 Scheduler 重新核验；在途 attempt 按安全点交付且全程可见。
- **#39**：浏览器刷新与后端重启后暂停持久生效且无重复 writer；重启先对账旧 writer，断线不误判暂停。
- **#40**：继续开发时工作树/HEAD 或输入变化触发重验；无原生恢复时明示「新会话接续」；旧评审不套新 HEAD。
- **#46**：当前视图与交接摘要按同 revision、WorkRef/事件去重，只携有效当前工作与必要引用；重复心跳/旧失败不无限累积或误计当前阻断，有效旧约束不单凭年龄丢弃。
