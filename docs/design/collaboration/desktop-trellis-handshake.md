# 多 Agent Desktop、Trellis 规范插件与 MCP 显式握手协同合同

- **范围**：定义常驻 Agent Desktop（Antigravity、Claude Code、Codex Desktop）与后台无头执行器围绕只读 `.trellis/` 图纸开展长程接力、专长分工与显式握手（`role-handshake/1`）的协议状态机、可信会话身份矩阵、双向写集互斥与 `stdio` MCP 工具契约；承接原 `docs/design.md` §5.1、§7.7 及可否决验收判据 #18、#38、#39、#40。
- **维护责任 / 权威**：从属 [docs/design.md](../../design.md#77-角色握手与交接) 与 [AGENTS.md](../../../AGENTS.md)，由协作与会话交接层维护者更新。
- **状态**：有效（`implemented`，已通过 `openai-gpt` 与 `xai-grok` 跨家族方案双审收敛并落地核心五层链路）。
- **来源**：`role_handshake_{policy,transitions}.py`、`store_{role_handshakes,handshake_events}.py`、`desktop_{handshake_service,session_registration,session_relay,session_preflight,plan_hook_runner,hook_directives,host_sync}.py`、`handshake_{wait_service,evidence_verifier}.py`、`trellis_progress_projector.py`、`mcp_{handshake_tools,plan_review_tools,long_horizon_tools}.py`、`cli_desktop_collab_helpers.py`。

## 1. 外部前沿工程实践与架构取舍

异构 Desktop 在同机工作区协同时，常驻会话由人类事件循环驱动，后台守护进程无法经 `subprocess.Popen` 反向拉起；如下：

| 参考先验与开放协议 | 吸收的核心机制 | 规避的已知局限与本仓取舍 |
|---|---|---|
| **Anthropic** 长程 Agent Harness 与本地文件锁信箱（2025–2026） | 只读规格清单与可变进度账本分离（防模型删改验收标准自判成功）；跨会话仅传 `<= 4096B` 摘要与落盘工件 `{path, sha256}` 引用。 | 规避 Token 膨胀与无写集约束的文件覆写；保持 `.trellis/` **严格只读**，将可变握手与进度统一落入 `<repo>/.git/synodx/` 并强制写集互斥。 |
| **Google** Linux Foundation AAIF **A2A 协议** 与 **MCP** 正交分层（2025–2026） | MCP 承担垂直工具/资源访问，有状态任务状态机承担水平跨 Agent 委派，显式区分执行中、`input_required` 中断澄清态与结构化交付工件。 | 规避要求本机每个 Desktop IDE 暴露常驻 HTTP+SSE 监听端口的安全面与配置负担；以 **本地锁安全信箱 + `stdio` MCP 拉取/状态跃迁（Pull-based Mailbox over MCP）** 承载水平协同。 |
| **OpenAI** Harness Engineering、Typed Handoffs 与 Git Worktree 隔离（2025–2026） | 交接执行显式输入裁剪，仓库与机械门禁作为唯一真值；并行写任务结合 Git Worktree，只读审查强制沙箱隔离。 | 规避无事前写集认领的分支合并冲突；在握手 `ack` 与调度 `dispatch` 入口实施双向不相交 `write_set` 互斥，并以能力标签（非硬编码品牌）匹配各 Desktop 专长。 |
| **DeepSeek** R1 / V3.2 多轮工具调用推理上下文与确定性 Verifier 规范（2025–2026） | 单轮工具循环内保留推理链维持连贯，**跨会话/跨 Agent 边界剥离原始 `<think>` 思维链**防上下文膨胀与审稿锚定偏见，终态放行绑定确定性验证证据。 | 握手自由文本字段采用有界词法规则机械拒绝原始 `<think>...</think>` 推理块（含三反引号围栏包裹的整段思维链），仅允许单行行内反引号孤立标签字面量示例；`accepted` 强制绑定独立回执。 |

- **异构 Desktop 与跨交互模式声明式分工（零品牌硬编码）**：内核识别角色、能力声明（`required_capabilities`）、交互模式（`interaction_mode`：`discuss`、`plan`、`code`、`ui_verify`、`review`）、模型家族与权限秩（`discuss`/`review` 锁定 `readonly`，`code` 要求 `>= workspace_write`）；同客户端各模式可登记为独立会话席位握手接力。

## 2. 显式握手状态机、可信身份矩阵与双向写集互斥

### 2.1 状态机拓扑（`role-handshake/1`）

```text
offered ──(ack: 校验目标角色 + 锁定互斥 write_set)──▶ acknowledged
  │                                                      │  ▲
  │                                     (request_input)  ▼  │ (supply_input: 匹配 question_id)
  │                                                input_required (禁直接 deliver / respond)
  │         ┌──(review_request: respond 异族只读会话)─────┤
  │         │                                            ▼ (wp_delegation / handoff_continuation: deliver)
  │         │                                        delivered (固化 output_snapshot_sha256, 未解锁下游)
  │         ▼                                            ▼ (respond: 核验落盘异族回执三方快照一致)
  │      accepted | changes_requested | rejected ◀───────┘
  │
  └──(每次原子迁移入口优先判 now_ts >= expires_at -> expired；发起方/owner -> cancelled)
```

### 2.2 可信主体绑定与动作授权矩阵

禁止采信 MCP 调用方自报的裸 `actor_family`。所有握手主体须先在 `<runtime_dir>/session-ledger.json`（`session-thread-ledger/1`）完成不可变会话登记，服务端从 `(pool, model)` 推导 `origin_family` 并实时核验 `pool_gates`：

| 动作 | 合法来源状态 | 授权调用主体 | 目标状态与核心门禁 |
|---|---|---|---|
| `offer` | 新建（或幂等重放） | 已注册 `from_session_id` | `offered`；校验含 `ttl_seconds` 在内的幂等指纹（同 key 异载拒 `handshake_idempotency_conflict`）、`observe` 门禁与 Trellis 快照锚定 |
| `ack` | `offered` | 匹配 `to_role`（及可选 `target_interaction_mode`）的已注册接收会话 | `acknowledged`；原子固化 `bound_receiver`（含 `interaction_mode`），可写类型执行双向写集互斥并置 `claim_occupancy="held"` |
| `request_input` | `acknowledged` | `bound_receiver.session_id` | `input_required`；分配单调 `question_id`，累计澄清轮次 `<= 3`（超限拒 `handshake_input_rounds_exceeded`） |
| `supply_input` | `input_required` | 原发起会话 `from_session_id` | `acknowledged`；强制匹配当前 `pending_question_id`，不匹配拒 `handshake_question_id_mismatch` |
| `deliver` | `acknowledged` | 可写握手的 `bound_receiver.session_id` | `delivered`；校验落盘工件引用与实时工作树 `output_snapshot_sha256`，**不视作验收通过** |
| `respond` | `review_request` 为 `acknowledged`；可写类型为 `delivered` | `review_request` 为 `bound_receiver`；可写类型限定为 `from_session_id`、`owner` 或已核验回执内 `(pool, model, family)` 精确匹配的正式审监席会话（**严禁实现者自调**） | `accepted` / `changes_requested` / `rejected`；可写握手进 `accepted` 须通过下述三方快照与落盘 `wp-audit-receipt/1` 证据链核验，完成后置 `claim_occupancy="released"` |
| `cancel` | 任意非终态 | `from_session_id` 或 `owner` | `cancelled`；未附带停止证明的在途可写占锁转 `"fenced_stop_unproven"` |
| `release_writer` | `expired` / `cancelled` 且占锁为 `"fenced_stop_unproven"` | `bound_receiver.session_id`（自证已停写）或 `owner` | 保持原业务终态不变，将 `claim_occupancy` 安全置为 `"released"` |

### 2.3 六项安全与并发硬约束

1. **原子入口优先判期与 CAS**：每次跃迁在写锁内先判 `now_ts >= expires_at`；到期即持久化 `state="expired"`（在途可写占锁转 `"fenced_stop_unproven"`）并返 `handshake_expired`，不依赖 `inbox` 轮询。未到期时校验整数 `expected_revision`（失配拒 `handshake_cas_conflict`）。
2. **三方实时快照与异族回执验签（防自审放行）**：可写握手进 `accepted` 时，服务端逐席核对落盘 `working-tree-audit-receipt/1`、`wp-audit-receipt/1` 与原始输出 SHA-256（覆盖法定人数、两两异族且与 `{from_family, bound_receiver.origin_family} ∪ tainted_author_families` 不相交），锁内复算 `live_output_snapshot_sha256 == delivered.output_snapshot_sha256 == verified_receipt.working_tree_sha256`（不等拒 `handshake_deliverable_drifted`）。
3. **同锁双向写集互斥与未证停围栏**：复用 `disjoint_writeset_claims.py` 规范化语义，在同一握手锁内维护 `scheduler_leases`（附 OS 非阻塞 `.lease` 崩溃回收）与 `claim_occupancy`：`scheduler_write_claim_scope` 与握手 `ack` 原子完成冲突检查与写集预留；任意非 `owner` 取消或超时均置 `"fenced_stop_unproven"` 直至 `release_writer`。
4. **`observe` 只读门禁全动作闭合**：项目 `mode == "observe"` 时，`wp_delegation` 与 `handoff_continuation` 在 `offer`/`ack`/`request_input`/`supply_input`/`deliver`/`respond` 全动作一律 fail-closed 拒 `project_observe_only`；`review_request` 恒要求空写集且接收会话 `readonly`。
5. **全局单向锁序**：严格遵循 `Hub._lock → mutation_scope(store) → locked_session_ledger → locked_handshake_ledger`；多 Worktree 共享 `<git-common-dir>/synodx/handshakes/ledger.json`。
6. **返工血缘保留**：终态不可逆；`changes_requested` / `rejected` / `expired` 后重提须经 `supersedes_handshake_id` 创建新单，完整保留历史原件（含 `archived_handshakes` 紧凑墓碑血缘核验）。

## 3. Trellis 只读图纸锚定与长程进度投影

- **不可变图纸锚定（`trellis_pin`）**：绑定 `trellis_task` + `wp_id` 时，`offer` 经 `reject_reparse_chain` 固化 `manifest_path`、`manifest_sha256`、`manifest_bytes`、`spec_context_sha256`、`declared_write_set` 与 `effective_policy_digest`；后续非取消迁移均重读复算哈希，漂移即拒 `handshake_manifest_drift`。
- **零侵入进度投影（`trellis-task-progress/1`）**：Layer 5 `trellis_progress_projector.py` 只读聚合 `.trellis/`、握手账本与语义检查点，按拓扑序投影 `wp_id` 就绪态（仅可写类型未漂移进 `accepted` 才解锁下游 `depends_on`），**绝不写 `.trellis/`**。
- **桌面会话硬寿命防腐与防冲突续接（`desktop-session-relay-packet/1` & `desktop-session-preflight/1`）**：握手账本维护会话单调计数并接入 `session_rotation_policy`：只读协调窗豁免 `stage_boundary`，可写窗交付后或超阈值时新 `ack`/`offer` 拒 `desktop_session_rotation_required`（放行 `deliver`/`release_writer`/`coop_session_rotate`）。
  - `coop_session_rotate` 核验 `rotation_auth_token` 与停写证明，按单向锁序将旧会话置 `superseded`，分配后继会话、单次 `handoff_grant_token` 与 `hs-rot-*` 后继单（保留未决澄清与污染家族），输出含 `launch_contract`（未归档、`RUN_STATE_IDLE`、共享工作树禁自动跑首轮 prompt）的 `<= 4096B` 无 `<think>` 接力包。
  - 拉起新对话前，`desktop_session_preflight.py` 执行四维预检：活动可写会话与 `native_session_id` 唯一性、握手占锁与调度租约、`active-attempts/` `(owner_pid, create_time_ns)` 存活进程及宿主活动对话；存在并发调用或写锁时 `safe_to_auto_execute_prompt=False`，注册锁内阻断 `native_session_id_already_active` 与 `archived_sessions` 复活。
  - 见[本地确认后的 Feature 执行参考](workflow-and-plan-review.md#4-本地确认后的-feature-执行参考feature-execution1)与[sessions-and-handoff.md](sessions-and-handoff.md)：主动确认后启动独立后台进程（`--foreground` 前台，无需 Desktop 在线），非交接包、非原生会话（原生恢复须适配器支持）；断开后读 `<runtime_dir>/feature-runs/<canonical_digest(plan_id)>/progress.json`，暂停后按权威文档 `resume` 续跑，进程停止未证明须保留 `hold`，不得声称自动重启。

## 4. 标准 `stdio` MCP 协同工具契约

Layer 6 在 `mcp_stdio_server.py` 暴露协同入口（包裹于 fail-closed `strict_silence_stdout_and_fd1`，失败即拒 `mcp_stdout_isolation_failed` 以保护两种 JSON-RPC 分帧；全路径阻断重解析点并拒绝未知参数 `unknown_mcp_argument`）：

- `coop_session_register`：零命令行创建不可变会话（校验活跃 `native_session_id` 唯一）、`interaction_mode` 与 `plan_review_policy`（声明已导入项目默认两轮方案双审与五大外部先验要求）；返回 `rotation_auth_token`，持 `handoff_grant_token` 续接时继承授权与污染家族。
- `coop_review_plan`：面向讨论会话与各 Desktop Plan 模式的一键两轮（R1 盲审 + R2 交叉审）异族双审入口，核验五大外部先验并落盘 `plan-approval-receipt/1`（详见 [workflow-and-plan-review.md](workflow-and-plan-review.md)）。
- `coop_session_rotate`：凭 `rotation_auth_token` 原子淘汰旧会话、预留后继会话与单次 `handoff_grant_token`，产出含 `launch_contract` 的 `<= 4096B` `desktop-session-relay-packet/1` 接力包及后继握手单。
- `coop_session_preflight`：拉起新对话前执行四维防冲突预检；CLI 对等提供 `synodx session desktop-{preflight,register,rotate,hook}`、`host-sync` 与 `handshake-*`，在 Antigravity、Codex `@Plan` 与 Claude Code `Plan Mode`（含 `ExitPlanMode` 未双审阻断）触发双审。
- **零子进程 `SessionStart` 提醒（`desktop_hook_directives.py`）**：纯磁盘解析 worktree `HEAD` 与 `lookback/latest-report.json` / `session-chains.json`（`by_state.armed`、`hold_count`、`escalation_count`、`corrupt`），满足 `<30ms`；与架构双审开关独立并故障隔离，仅发非阻塞顾问提醒（`lookback_trigger_scope="manual"` 仅抑制回头看提醒，不抑制续接链提醒；`PreInvocation` 保持不变）。
- `coop_review_working_tree`：支持可选 `trellis_task`，校验工作包写集归属并向异族审监席注入 `.trellis/spec` 规范。
- `coop_trellis_status`：只读返回 `project_spec.trellis` 状态、规范计数及各工作包 DAG 握手与检查点进度。
- `coop_handshake_offer`：按 `kind` 及 `target_interaction_mode`（禁将可写任务投向只读模式）发起幂等握手单；开启 `require_plan_review` 时发起 `wp_delegation` 须携带 `plan_approval_receipt_path`，否则拒 `blocked_by_plan_review`。
- `coop_handshake_inbox`：按角色、状态、交互模式、任务或排除家族查询握手信箱，返回前原子结算到期 `expired` 与未证停围栏。
- `coop_handshake_transition`：按 `action` 执行带 `expected_revision` CAS、会话身份与异族回执门禁的原子跃迁。
- `coop_handshake_wait`：基于 `handshakes/events.jsonl`（`handshake-event/1`，双锁释放后追加、`<= 2000` 条原子截断）与权威账本对账的零 Token 等待原语（`handshake-wait-receipt/1`，最长 `300s`）。
- 提交事件幂等与有界去重：`append_commit_event_if_missing` 以 `project_id:event_type:commit_sha` 写入 `events-meta.json` 的有界 `seen_commit_events`（默认上限 `4096`，超限按插入顺序尾部裁剪），压缩后仍可去重并由 `read_handshake_events` 暴露 `cursor_gap`。
- `coop_handoff_pack` / `coop_session_chain_arm` / `coop_session_chain_watch` / `coop_lookback_audit`：生成 `handoff-pack/1` 交接包（剥离闭合 `<think>` 块并拒残余标签）；在 `active` 下挂载 `session-chain/1` 续接链（含 R12 跨 `expires_at` 已提交重放 vs 未提交转 `expired` 且禁重提）与有界单次轮询（`<= 300s`）；执行只读五轴回头看 `builtin.long_horizon_lookback`（输出 `lookback-report/1` 与三原则评分）；CLI 对等提供 `synodx session handoff-pack`、`chain-arm`、`chain-watch` 与 `synodx lookback`。

## 5. 本域可否决验收判据（承接 #18、#38、#39、#40 及 A01–A17）

- **A01–A08**：双向写集互斥与未证停围栏；绑定身份校验、防自签、原子判期 `expired`；`input_required` 直交必拒。
- **A09–A17**：`implement.jsonl` 与工作树快照漂移必拒；`observe` 禁可写；帧隔离、重解析点拦截、原始 `<think>` 拦截、分层单向依赖与 CAS。
- **R01–R09**：会话寿命熔断与轮换凭证校验；四维预检阻断活跃 `native_session_id` 重复抢绑与紧凑退役会话复活。
- **N01–N04**：提交后追加单调事件并在 `< 0.5s` 唤醒；截断报 `cursor_gap` 且账本兜底；账本损坏输出脱敏告警并降级 `degraded`。
