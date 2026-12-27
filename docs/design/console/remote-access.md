# 扫码配对、移动端互联、语音输入与盲中继合同

- **范围**：承接原 `docs/design.md` §8.4 本地监听安全、跨设备扫码配对、30 天持久化会话吊销、3 层本地优先语音输入、公网 HTTPS 隧道与可选零知识 E2EE 盲中继合同。
- **维护责任 / 权威**：从属 [docs/design.md](../../design.md#8-配置与命令草案) 与 [AGENTS.md](../../../AGENTS.md)，由移动端与传输安全维护者更新。
- **状态**：有效（已实现并经跨家族与 E2E 验证）。
- **来源**：`synodx/mobile_quick_connect.py`、`synodx/e2ee_blind_relay.py`、`synodx/public_tunnel_manager.py`。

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
- **移动端聚合读投影与脱敏事件摘要**：面向独立远程套件（如 `synodx-remote`）暴露 `GET /api/v1/mobile/feed?project=<id>`（`schema: "synodx-mobile-feed/1"`，严格复用 `authorize_read`、`allowed_project_ids` 与 `viewer` 白名单脱敏），并在 `EventCursorBuffer` 的 4 类关键事件（`help_request_opened`、`turn_awaiting_approval`、`execution_failed`、`wave_completed`）中附带仅含 7 个白名单字段的脱敏 `notify_summary`（严禁夹带源码、Diff、本机路径或密钥）。
- **可选零知识盲中继（`relay`）**：按需启用可选 `[mobile-crypto]` 自托管端到端加密盲中继，中继节点仅转发密文信封，不持有明文密钥或项目状态权威。
