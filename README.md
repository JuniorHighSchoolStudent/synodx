# SynodX

面向实际项目的轻量多 Agent 协作内核与控制台，通过可配置角色、跨家族异族审监、防挂起看门狗与受治文档生命周期，统一多源调度、监控、交接与经验积累。

> 本文提供快速上手、核心能力概览与按任务导航；当前主线涵盖六层 **363** 个 `synodx/*.py` 模块与 **31** 个统一 CLI 子命令，各切片精确状态以 [实施路线](docs/roadmap.md) 及 [CHANGELOG.md](CHANGELOG.md) 为准。

## 快速开始

- **零运行依赖**：Python `>= 3.11`，标准库零第三方运行依赖（`dependencies = []`）；可选 `[mobile-crypto]` 用于自托管端到端加密中继。
- **安装与启动**：
  ```bash
  pipx install synodx        # 或 uvx synodx --help
  synodx discover            # 客观探测本机可用 CLI / 模型源池
  synodx dashboard           # 启动 127.0.0.1 离线零 CDN 控制台
  ```
- **本地增量提交门禁与 CI**：启用仓内预置钩子 `git config core.hooksPath .githooks` 后，提交前自动运行 `python -m synodx verify --changed`（仅执行受影响单测与架构/文档门禁）；完整回归执行 `python -m synodx verify --full`。
- **远程移动接入**：配套独立远程套件见 [synodx-remote](https://github.com/JuniorHighSchoolStudent/synodx-remote)（E2EE WSS 盲中继 + PC 出站 Bridge + Mobile-First PWA + 飞书/企业微信脱敏推送），通过 `Remote Control Protocol v1` 与本机 `127.0.0.1` 的 `synodx` 控制面解耦协作。

## 产品组成

- **客观能力发现与分层策略选路**：探测层（`discover`）采集分层环境证据与结构化 `is_error` 状态；策略层（`config`、`pool-gate`、`allocate`）解耦源池启停门禁、频度权重、角色白名单与对称 3+3 审监能力下限（`tier_s1 > tier_s2 > tier_s3` 对齐 `tier_e1 > tier_e2 > tier_e3`，`tier_taxonomy_version: 2`），详参 [配置合同](docs/design/configuration.md) 与 [选路合同](docs/design/scheduler/selection-and-cost.md)。
- **工作流、波次并行 DAG 与方案门禁**：版本化工作流与跨家族 `plan-review` 编码前置门禁，配合不相交写集波次并行、跨进程 `epoch` 租约与 Win32 NTFS WAL 崩溃恢复，详参 [波次 DAG](docs/design/scheduler/wave-dag-and-trellis.md) 与 [租约恢复](docs/design/scheduler/lease-and-recovery.md)。
- **项目适配与无头防挂起看门狗**：零侵入外部项目挂载（`onboard`）保持原项目权威；`watched-exec` 提供环境裁剪、源池门禁硬拦截、双计时器防挂起与后代进程树停止证明。
- **关键受治文档自举与状态投影**：`docs` 自动发现仓内 `.synodx/doc-governance-policy.json` 治理策略，校验六层依赖倒置、链接锚点、CLI 覆盖、代码绑定、文档防膨胀与实时指标，配合锁安全受审修订与双表路线图投影（`project-status`）。
- **多项目控制台、移动端与 MCP**：`dashboard`（Control Center 按功能 SSOT 组织为 5 面板：`调度与审监策略` / `模型源池与能力` / `插件与业务规范` / `项目接入与互联` / `运行监控与诊断`）、`pair`/`voice`/`relay`、移动聚合视图 `GET /api/v1/mobile/feed`、`tailscale_serve` 私有 Tailnet 通道与标准 `stdio` `mcp` 共享同一状态权威，详参 [控制台](docs/design/console/index.md)、[状态与安全](docs/design/console/state-and-safety.md) 与 [远程互联](docs/design/console/remote-access.md)。
  `dashboard` 随包分发离线零 CDN 预构建 React SPA（`GET /`，Vite 6 + React 19 + TypeScript + Tailwind v4 + Radix UI），与 `/legacy` 双轨并存；前端重建执行 `cd frontend && npm ci && npm run build`。
- **知识积累、状态自动退出与受控改进**：沉淀可复核经验并按四层状态退出合同治理生命周期，详参 [插件与知识](docs/design/plugins-and-knowledge.md) 与 [归档与状态退出](docs/design/governance/evidence-and-archive.md)。

## 跨用户能力发现与多源异族协作配置

产品采用零品牌硬编码的客观能力探测与多源异族动态选路：

- **分层证据与续期**：区分 `declared`、`observed_catalog`（24h 缓存）、`verified_readonly_invocation` 与 `verified_isolated_write`，支持默认 7 天证据 TTL、实调续期、指纹变更失效与源池停用前置跳过（详见 [探测生命周期](docs/design/scheduler/probe-lifecycle.md)）。
- **成本优先与异族约束**：支持 `free_first_weighted` 级联免费 `EXEC-E3` 试跑、审监能力路由（离线打包 `packaged_repo` / `readonly_repo`）、按池 AIMD 自适应并发与作者/评审/监督 `origin_family` 两两互不相交（详见 [级联免费优先](docs/design/scheduler/cascade-free-first-routing.md) 与 [审监能力路由](docs/design/scheduler/audit-capability-routing.md)）。

| 接入目标 | 当前证据与边界 | 实现入口 |
|---|---|---|
| 本地 CLI / 聚合池（ACP / 结构化 CLI） | 分层目录与语义探针、按池门禁/权重/AIMD、看门狗、三层配置、跨项目挂载与多家族审监 | 已纳入 `v0.1.0` 主线（精确交付见 [CHANGELOG.md](CHANGELOG.md) 与 [实施路线](docs/roadmap.md)）；通用 `RuntimeAdapter` 插件持续演进 |
| 自定义扩展运行时 | 扩展接口合同与配置模板，接入前需本机探针验证 | 接入约定见 [运行时接入约定](docs/runtime-adapters.md) 与 [配置草案](examples/executor-profile.proposed.yaml) |

## 统一 CLI 命令速览

通过 `synodx <subcommand>` 或 `python -m synodx <subcommand>` 调用全部 **31** 个统一子命令（由 `docs audit` 与 `verify` 自动对账覆盖率）：

| 命令域 | 子命令 | 核心职责 |
|---|---|---|
| 探测与选路 | `discover` · `allocate` · `pool-gate` | 客观环境分层探测、按池门禁/权重/异族动态分配席位、源池启停策略查询与持久化 |
| 任务与审监派发 | `dispatch` · `audit-wave` · `plan-review` | 单席/工作包派发与能力路由、多席并发审监波次与故障转移、跨家族方案冻结与 R1/R2 批准门禁 |
| 桥接与统计 | `acp-exec` · `patch-apply-exec` · `analytics` | 品牌中立 ACP v1 stdio 探测执行桥接、只读模型结构化补丁受控落地、派发统计与四态执行成本报告 |
| 文档治理与投影 | `docs` · `project-status` | 受治文档真值/洁净度/防膨胀审计、锁安全受审修订、双表状态同步与托管 `post-merge` 钩子 |
| 执行、回收与验证 | `watched-exec` · `gc` · `verify` | 无头防挂起看门狗执行、终态 `.runtime` 回收与历史请求无损压缩、全量与 `--changed` 影响域门禁验证 |
| 配置与接入 | `config` · `onboard` · `import-sources` | 三层配置溯源/预览/CAS 写回、外部 Git 仓库零侵入挂载、只读导入源扫描与零复制指针索引 |
| 会话、收件箱与控制台 | `session` · `inbox` · `dashboard` · `mcp` | 不可变会话线程与受限跨会话消息/意图消费、跨项目收件箱与异构 HEAD 扇出确认、实时控制台与 `stdio` MCP |
| 移动端与中继 | `pair` · `voice` · `relay` | 扫码配对与 30 天持久化会话、本地优先语音口述与离线 STT 门禁、可选自托管零知识盲中继 |
| 隔离协作样例 | `init` · `run` · `status` · `pause` · `resume` · `serve` · `resources` | 隔离纵向样例 Store 初始化、有界步进、多视图查询、暂停恢复、只读 Web 预览与资源清点 |

## 工程规范与按任务导航

工程开发规则（SSOT、SOLID、单函数 ≤100 行、质量门禁与文档组织）以 [AGENTS.md](AGENTS.md) 为唯一权威入口，本文件不复制规则。

| 我想…… | 权威入口 |
|---|---|
| 了解产品总纲、六层边界与模块子合同 | [产品设计总纲](docs/design.md)（含 [§5.3 六层模块边界](docs/design.md#53-内核架构六层模块边界) 与 [§7.6.1 关键文档生命周期](docs/design.md#761-关键受治文档全生命周期管理合同)） |
| 查看当前进度、活跃切片矩阵与历史交付 | [实施路线](docs/roadmap.md) · [变更日志](CHANGELOG.md) · [历史切片归档](docs/roadmap-archive.md) |
| 按工程规则参与开发、增量测试与 CI 回归 | [AGENTS.md](AGENTS.md)（[文档组织规范](AGENTS.md#文档组织)） · [增量测试与提交 CI 规范](docs/design/governance/testing-and-ci.md) · [CLAUDE.md](CLAUDE.md) |
| 核对运行时适配器、模型探测与配置草案 | [运行时接入约定](docs/runtime-adapters.md) · [拟议配置草案](examples/executor-profile.proposed.yaml) · [隔离样例操作](docs/isolated-pilot.md) |
| 通过架构图辅助理解核心流程（图 1–6） | [图表索引](docs/diagrams/index.html)（[图 1：总体架构](docs/diagrams/index.html#d1) · [图 6：多源编排与受治文档](docs/diagrams/index.html#d6)） |
| 溯源调研来源 | [调研导入记录](docs/research/design-import.json) |

## 许可证（MITNC-1.1 / Source-Available）

本项目采用 **`MIT + No Capture License (MITNC-1.1)`**（SPDX：`LicenseRef-MITNC-1.1`，Source-Available，非 OSI 开源许可证），完整法律文本见 [LICENSE](LICENSE)。对个人开发者、科研人员、普通企业与正常商用集成，授权权限与标准 MIT 等价；后续如上游 `MITNC` 协议发布修订版，将由维护者在发版检查点显式核对差异并同步更新 `LICENSE` 与 `CHANGELOG.md`。

项目仓库：[JuniorHighSchoolStudent/synodx](https://github.com/JuniorHighSchoolStudent/synodx)

> A lightweight, zero-runtime-dependency multi-agent collaboration kernel with configurable roles, cross-family quorum review, pluggable runtimes, anti-hang watchdog, governed documentation lifecycle, and live dashboard.
