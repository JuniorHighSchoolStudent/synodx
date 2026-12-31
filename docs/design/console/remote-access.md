# 扫码配对、移动端互联、语音输入与盲中继合同

- **范围**：承接原 `docs/design.md` §8.4 本地监听安全、跨设备扫码配对、30 天持久化会话吊销、3 层本地优先语音输入、公网 HTTPS 隧道与可选零知识 E2EE 盲中继合同。
- **维护责任 / 权威**：从属 [docs/design.md](../../design.md#8-配置与命令草案) 与 [AGENTS.md](../../../AGENTS.md)，由移动端与传输安全维护者更新。
- **状态**：有效（已实现并经跨家族与 E2E 验证）。
- **来源**：`synodx/interfaces/remote/{mobile_quick_connect,e2ee_blind_relay,public_tunnel_manager,mcp_stdio_server,mcp_orchestration_tools,mcp_plan_review_tools,mcp_handshake_tools,mcp_long_horizon_tools,desktop_plan_hook_runner,desktop_hook_directives,desktop_host_sync}.py`、`synodx/interfaces/api/api_mobile_feed_routes.py`、`synodx/storage/ledgers/event_stream_cursor.py`。

## 1. 本地默认绑定与扫码配对鉴权

- **默认回环与 fail-closed 非回环保护**：控制台默认仅监听 `127.0.0.1` loopback，仅对无代理转发头的本机直连赋予启动会话凭据；非回环绑定在未显式启用设备配对与安全传输时 fail-closed 拒绝启动。只读工件与 Diff 读取严格限定于已注册项目获准路径。
- **60 秒一次性扫码配对与长期会话**：`pair`（含 `quick-connect`）生成 60 秒一次性挑战码与标准 URL 二维码，支持 Android 系统相机免装 App 一扫即控；分级角色为 `viewer` / `operator` / `owner`，远端 HTML 绝不内嵌写令牌。
- **防泄露与即时吊销**：前端读取一次性参数后立即经 `history.replaceState` 抹除 URL 凭证并换发 30 天持久化 `HttpOnly; SameSite=Strict` Cookie；支持手机端 `/api/v1/devices/logout` 主动退出吊销及桌面端随时踢下线。
- **增量同步与离线边界**：多端经 `epoch:seq` 游标 SSE（`Last-Event-ID` 断点增量回放）与 `expected_revision` CAS 幂等意图共享同一后端；PWA Service Worker 对 `/api/*` 强制 `NetworkOnly`，断连显式冻结为 `stale`。手机端 `owner` 批复仅处置 `awaiting_owner` 求助握手并可选产出未核验 `draft Lesson`，绝不绕过异族审监门禁。

## 2. 三层本地优先语音口述（`voice`）

参考 `AGIHunt/blurt`（MIT）实现 3 层本地优先语音入口：

| 层级 | 传输与能力路径 | 隐私与失败语义 |
|---|---|---|
| 第 1 层 | 通用移动输入法语音键盘口述框（全场景 HTTP/HTTPS 可用） | 纯用户输入文本，无后台音频外发 |
| 第 2 层 | HTTPS / `localhost` 浏览器原生 `SpeechRecognition` | 按浏览器能力显式启用 |
| 第 3 层 | 本机开源离线 STT 转写（`voice transcribe`） | 缺失本地 STT 时 fail-closed 返回 `capability_missing`，**绝不静默上传第三方云** |

- 所有语音入库强制保留不可变 `raw_transcript` 与整理后 `cleaned_text`，支持追溯与审阅。

## 3. 公网接入、Remote Control Protocol v1 与可选零知识 E2EE 盲中继（`relay`）

- **直连与隧道通道**：默认优先局域网 / 私有 Tailnet HTTPS（`tailscale_serve`，仅限私有 Tailnet 访问，与公网 `tailscale_funnel` 明确区分）/ 公网 HTTPS 隧道或自有服务器子路径反代（前端全路径兼容 `window.__SYNODX_BASE_PATH__` 子路径前缀），不建设多租户公有云平台。
- **移动端聚合读投影与脱敏事件摘要**：由 `api_mobile_feed_routes.py` 面向独立远程套件（如 `synodx-remote`）暴露 `GET /api/v1/mobile/feed?project=<id>`（`schema: "synodx-mobile-feed/1"`，严格复用 `authorize_read`、`allowed_project_ids` 与 `viewer` 白名单脱敏），并在 `event_stream_cursor.py`（`EventCursorBuffer`）的 4 类关键事件（`help_request_opened`、`turn_awaiting_approval`、`execution_failed`、`wave_completed`）中附带仅含 7 个白名单字段的脱敏 `notify_summary`（严禁夹带源码、Diff、本机路径或密钥）。
- **可选零知识盲中继（`relay`）**：按需启用可选 `[mobile-crypto]` 自托管端到端加密盲中继，中继节点仅转发密文信封，不持有明文密钥或项目状态权威。

## 4. 标准 `stdio` MCP 宿主协同协议与工具契约（`mcp`）

`synodx/interfaces/remote/{mcp_stdio_server,mcp_orchestration_tools,mcp_plan_review_tools,mcp_handshake_tools,mcp_long_horizon_tools}.py` 基于 JSON-RPC 2.0（兼容行帧与 `Content-Length` 帧）暴露标准 `stdio` MCP 工具集，与控制台共享同一状态权威；工具总数与逐工具契约以实时 `build_default_mcp_tools()["specs"]` 为唯一事实来源，由 `desktop_host_sync.py` 动态计算 `canonical_digest` 目录指纹与只读缓存漂移诊断。

所有项目态工具均支持显式传入 `project_root` 或已注册 `project_id` 定位目标仓库（执行 Windows Junction / Symlink 重解析点阻断），并在编排/验证/握手期间经 fail-closed `strict_silence_stdout_and_fd1` 隔离 `sys.stdout` 与 OS `fd 1` 防止子进程输出污染 JSON-RPC 帧：

- **状态、源池与配置**：`coop_status_snapshot`（池门禁与可选文档审计快照）、`coop_pool_gate`（评估或覆写源池启停策略）、`coop_config_get` / `coop_config_preview` / `coop_config_apply`（三层配置读取、补丁预览与 CAS 写回）；
- **项目接入与自举编排**：`coop_onboard_project`（外部仓库检查或默认 `observe` 只读挂载并默认启用两轮方案双审）、`coop_docs_audit`（运行受治仓库架构/文档审计）、`coop_self_host_status`（实时查询并可选同步源池就绪度、欠费与方案双审策略）、`coop_review_plan`（自动跑满 R1 独立盲审 + R2 交叉互评两轮异族方案双审并强制核验五大外部最新技术先验）、`coop_review_working_tree`（针对未提交 `write_set` 运行跨家族法定人数审监，支持传入 `trellis_task` 与 `wp_id` 绑定规范）、`coop_verify_changed`（执行 AST 影响域增量单测与治理门禁）；
- **并行波次派发**：`coop_dispatch_wave`（按 `wave-dispatch-manifest/1` 并行派发隔离工作树 WP 并在所有 WP 的指定验证器均通过后原子合入；MCP 入口强制 `require_approved_verifier=True`，仅允许引用项目受信任 `approved_verifiers` 白名单 `verifier_id`，拒收原始 `verify_cmd`）；
- **会话防腐、Trellis 进度、显式握手与长程回头看**（详参 [desktop-trellis-handshake.md](../collaboration/desktop-trellis-handshake.md)）：`coop_session_register`、`coop_session_rotate`、`coop_session_preflight`、`coop_trellis_status`、`coop_handshake_offer`、`coop_handshake_inbox`、`coop_handshake_transition`、`coop_handshake_wait`、`coop_handoff_pack`、`coop_session_chain_arm`、`coop_session_chain_watch`、`coop_lookback_audit`。
- **宿主同步回执与只读缓存漂移诊断（`desktop-host-sync-receipt/1`）**：`sync_desktop_hosts()` 动态注入实时 `tool_count` 生成三端规则与技能，并在 Antigravity 宿主条目返回只读 `mcp_surface`（`tool_count`、`catalog_sha256`）与 `mcp_cache_drift`（按 `missing` / `unreadable` > `drifted` > `aligned` 优先级校验缓存工具 `inputSchema`/`parameters` 规范摘要；缓存损坏或重解析点错误仅标 `unreadable` 与 `stale=true`，绝不中断宿主同步或写入宿主缓存目录）。
