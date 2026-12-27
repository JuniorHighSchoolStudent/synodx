# Changelog

> 本文件遵循 Keep a Changelog 1.1.0，记录 SynodX 公开发行后的能力与影响变更摘要。

## [Unreleased]

### Changed

- **六层物理分包重构与全仓 `> 400` 行源码文件清零**：消除 `synodx/*.py` 平铺布局（顶层仅保留 `__init__.py`、`__main__.py` 与 `dashboard_static/`），将全部源码按六层单向架构物理归位至 `synodx/runtime/`、`synodx/policy/`、`synodx/storage/`、`synodx/orchestration/`、`synodx/telemetry/`、`synodx/interfaces/` 及 35 个领域子包；引入 `synodx/runtime/facade_bridge.py` 透明门面桥接，分批拆解全部 80 个历史超限文件（9 个 `> 800` 行上帝文件与 71 个 `401–775` 行历史文件）为严格无环且 `<= 400` 行的子模块，彻底清零 `LEGACY_LINE_CAPS` 白名单（全仓 707 个 Python 模块无一超过 400 行、无函数超过 100 行），并升级 `arch_layer_catalog.py` / `legacy_upward_edges.py` / `code_size_and_bloat_gate.py` 门禁。

### Removed

- 下线 19 个旧版 Python 内联 HTML/CSS/JS UI 模块（`dashboard_*_ui.py`、`dashboard_shell_styles.py` 等约 1.87 万行）及 `/legacy` 路由，统一由预构建至 `synodx/dashboard_static/` 的 React 19 + Vite 6 SPA 承载控制台与扫码自动配对。

### Added

- 建立本地增量测试与分层提交 CI 回归体系：升级 `synodx/verification.py` 与新增 `synodx/interfaces/verify_change_routing.py` 实现递归六层子包 AST 影响域与变更域快车道（`docs_only` / `frontend_incremental` / `changed` / `full_fallback`），沉淀受治规范合同 `docs/design/governance/testing-and-ci.md`，新增可启用 `.githooks/pre-commit` 与 `.githooks/pre-push`，并以 `.github/workflows/ci.yml`（Actions v7）落地 PR/分支增量验证、前端构建同步、wheel/sdist 洁净度审计、`playwright-e2e` 与 `main` 全量跨平台回归。
- 补齐面向 `synodx-remote` 的 Remote Control Protocol v1 三项最小增量：`GET /api/v1/mobile/feed`（`synodx-mobile-feed/1`，复用 `authorize_read`、`allowed_project_ids` 与 `viewer` 白名单脱敏）、`EventCursorBuffer` 四类关键事件白名单脱敏 `notify_summary`，以及 `public_tunnel_manager` 私有 Tailnet HTTPS 通道 `tailscale_serve`。

## [0.1.0] - 2026-12-27

### Added

- **SynodX 首个公开发布基线**（零第三方 Python 运行依赖 `dependencies = []`，采用 `MITNC-1.1` `LicenseRef-MITNC-1.1` 许可证）：
  - **六层单向依赖内核**：覆盖 `RuntimeAdapter` 客观能力发现与 ACP v1 stdio 桥接、`Scheduler` 多源异族仲裁/按池门禁/级联免费优先与 Pareto/HarnessTax 分析、跨进程 `epoch` 租约与 Win32 NTFS WAL 崩溃恢复、波次并行 DAG 与单实例多项目枢纽、无头防挂起看门狗与进程树停止证明，以及受治文档生命周期自举审计。
  - **31 个统一 CLI 子命令**：涵盖 `discover`、`allocate`、`pool-gate`、`dispatch`、`audit-wave`、`plan-review`、`acp-exec`、`patch-apply-exec`、`analytics`、`docs`、`project-status`、`watched-exec`、`gc`、`verify`、`config`、`onboard`、`import-sources`、`session`、`inbox`、`dashboard`、`mcp`、`pair`、`voice`、`relay` 与隔离协作样例命令族。
  - **离线零 CDN 实时控制台与移动端协议**：随包分发预构建 React 19 + Vite 6 + Tailwind v4 SPA（`GET /` 与 `/legacy` 双轨）、5 面板 Control Center、Chrome Tracing 多轨任务级时间线、扫码配对 RBAC（`viewer`/`operator`/`owner`）、三层本地优先语音口述、可选零知识盲中继与标准 `stdio` MCP 服务。
  - **仓内声明式文档治理配置**：通过 `.synodx/doc-governance-policy.json` 与 `.synodx/doc-code-bindings.json` 提供可选软插件 `builtin.doc_governance` 的链接锚点、六层架构、代码绑定与防膨胀审计。
