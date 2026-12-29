# SynodX 工程与贡献规范

本文件适用于所有参与本仓的贡献者与 agent。说明、设计和交付记录默认使用中文，代码标识与协议字段保留英文。

## 阅读顺序

1. 当前用户需求或 Issue。
2. 本文件及 [README.md](README.md)。
3. [docs/design.md](docs/design.md) 中相关模块合同。
4. [docs/roadmap.md](docs/roadmap.md) 中当前切片。
5. 运行时相关工作再读 [docs/runtime-adapters.md](docs/runtime-adapters.md)。

## 边界

- 本仓维护通用多 Agent 协作内核与控制台；具体业务项目的领域规则、任务台账与完成判据属于各自项目适配器与原项目权威，不写入通用内核或本仓规范。
- 保持 Python 运行时严格零第三方依赖（`pyproject.toml` 维持 `dependencies = []`），仅允许在可选 extras（如 `[mobile-crypto]`）中声明可选依赖。
- 先检索已有实现、模板和注册点，再新增文件。每项能力保持一个维护入口，不复制相似调度器、台账或协议。
- 角色、runtime、provider/model、后端源池启停门禁（`pool_gates`）、源池使用频度权重（`pool_usage_weights`）、权限与项目工作流分开声明配置；严禁在通用内核或规范中硬编码绑定特定 agent 品牌与角色职责。
- 运行时必须诚实申报实际能力，未知与不支持保持可见；不可通过静默模型回退、放宽权限或伪造成功来兼容。
- Scheduler 是派发权威；模型只提交提案或受派工作。握手、批准和交付必须绑定准确身份及版本。
- 通用运行状态与项目业务完成状态分别举证；进程退出、测试通过、接收、合入和发布不得混同。
- 严禁向公开仓库提交任何个人域名、私服配置、本机绝对路径、账户凭据或运行期日志。

## 单一事实来源（SSOT）

- 每种事实/规则只有一个权威 owner，归属见下方「现有路径分工」；导航、图与示例只引用 owner，不重复维护正文。
- 派生投影（STATUS、状态 JSON、知识索引等）只由生成器产出，不可手改；不创建重复的配置、调度器或测试台账。
- 本文件是工程开发规则的唯一维护入口；规则变更只在此处落地，README、design、roadmap 各自只维护其 owner 范围内的内容。

## 文档组织

本仓文档按读者目的与权威归属区分；拆分由读者任务、维护责任或独立生命周期驱动，不由章节数或行数机械决定。

### 现有路径分工

| 路径 | 性质与权威 |
|---|---|
| `AGENTS.md` | 工程开发与贡献规则唯一 owner |
| `README.md` | 面向外部用户的快速上手与按任务导航，不复制规则 |
| `docs/design.md` | 产品与协作合同全局总纲（核心对象、六层边界、全局红线与模块路由） |
| `docs/design/` | 按职责域与特性拆分的模块设计合同（最多 `docs/design/<domain>/<feature>.md`） |
| `CHANGELOG.md` | Keep a Changelog 1.1.0 公开变更摘要唯一入口 |
| `docs/roadmap.md` | 当前切片与路线图入口 |
| `docs/roadmap-archive.md` | 已完成历史切片 DAG 归档表 |
| `docs/runtime-adapters.md` | 运行时接入合同细化；总体合同以 `docs/design.md` 为准 |
| `docs/research/` | 公共调研与导入来源；不决定本仓规则 |
| `docs/diagrams/` | 图集，阅读辅助非规范正文 |
| `examples/` | 非权威配置示例；是否可运行须明确标注 |
| `.synodx/` | 仓内声明式文档治理策略与代码绑定清单（仅存轻量 JSON，不入运行期日志） |
| `CLAUDE.md` | 指向 `AGENTS.md` 的入口，不另立规则 |

### 命名与最小元信息

- 新主题文件名用英文小写与连字符；保留 README/AGENTS/CLAUDE/LICENSE 等约定入口，不另建 `_v2`/`final-final` 活文档。
- 长期维护或跨目录引用的设计文档至少说明四项元信息：范围、维护责任/权威、状态、来源。
- 设计合同只维护跨模块/对外契约、公开协议 Schema、状态机与安全/并发不变量；重构内部实现未改对外契约时免改设计文档。
- 链接与锚点使用仓内相对链接；变更标题、移动或删除文件时先更新所有引用者。`docs/diagrams/` 与 `examples/` 从属于文字合同。

## 审查项：SOLID 与高内聚低耦合

- **单一职责**：每个模块只为一个变化原因而变，明确 owner 与消费者，并唯一映射至 `synodx/interfaces/governance/arch_layer_catalog.py` 六层架构之一。
- **开放/封闭**：按真实扩展点声明/注册/适配，不复制已有版本另立入口。
- **里氏替换**：适配器可替换须有合同测试支撑，运行时诚实申报能力。
- **接口隔离**：接口按消费者最小化，不暴露消费者用不到的字段或能力。
- **依赖倒置**：第 1–5 层与内部治理模块严禁反向导入外层接口（CLI/Dashboard/MCP），由 `docs audit` 与 `verify` 执行 AST 静态阻断。
- 强调高内聚、低耦合、显式依赖；禁止“大杂烩” utils/manager 和无需求来源的抽象。

## 代码与函数规模

- 单函数/方法 **≤ 100 物理行**（含空行与注释；多行签名与 docstring 计入，装饰器不计；嵌套函数独立计量并计入外层）。
- 禁止压缩行、删注释、堆砌超长单行或无语义拆分来凑数字；未超 100 行但丧失内聚性同样须重构。
- 新增子包文件 ≤ 400 行，顶层新增文件硬上限 ≤ 800 行，既有历史大文件遵循只减不增棘轮（`synodx/interfaces/governance/code_size_and_bloat_gate.py`）；共享领域词汇、Hex64 原语、顶层类标识、历史向上依赖棘轮与前后端语义契约由 `synodx/interfaces/governance/semantic_ssot_gate.py` 在 `docs audit` 与 `verify` 中执行静态阻断。
- 文档、声明式配置、锁文件与预构建静态产物不计入 Python 源码指标；前端改动须同步执行 `cd frontend && npm ci && npm run build` 保持 `synodx/dashboard_static/` 一致。

## 质量门禁

完整四级验证分层（L0 提交 → L1 PR 增量 → L2 主线全量与 Playwright E2E → L3 发版 E2EE 联调）、变更域路由与分支保护细则以 [增量测试与提交 CI 回归合同](docs/design/governance/testing-and-ci.md) 为唯一权威：

- **增量验证与本地钩子**：日常开发与提交前运行 `python -m synodx verify --changed`（按变更域分流纯文档秒级门禁、前端契约测试或六层子包递归 AST 影响域单测，核心门禁/未知文件变动时 fail-closed 自动回退全量）。可通过 `git config core.hooksPath .githooks` 一键启用预置 `pre-commit` / `pre-push` 钩子。
- **全量验证与 CI 回归**：合入 `main` 与发版前须通过 `python -m synodx verify --full`（本地与 `.github/workflows/ci.yml` 共用单一验证入口），并同步验证前端构建同步、Playwright E2E 与 `python -m build` 打包洁净度。
- **按 Feature 语义收口**：每一切片明确验收边界；仅真实用户/生产路径可触发的功能失效、数据损坏、权限越界或治理门禁违规判为 `Blocker`，超出范围的重构与极端理论反例具名留作后续迭代。
- **验证真实性**：验证命令与 CI 定义不等于运行通过；所有验收结论必须绑定实际执行结果及覆盖范围。

## 交付要求

- 仅实现当前切片所需内容；对外契约或多模块变更须同步设计文档并刷新 `.synodx/doc-code-bindings.json`。
- 跨模块架构改造、核心治理门禁或调度策略变更须优先使用产品自身能力自举开发与验收（先运行 `python -m synodx project-status --sync` 核验源池就绪度；在未提交工作区上通过 `python -m synodx dispatch --working-tree-audit --author-family <family> --write-set ...` 或 `audit-wave` 调起真实外部异族源池执行审监，委派外部写任务时使用 `--ephemeral-worktree` 隔离在途改动；仅当本机无可用外部异族源池时才允许降级为 `host_native_subagent` 0 权重顾问桥接并显式声明，严禁以 0 权重顾问替代正式法定人数）。
- 运行与改动相称的增量或全量验证，如实报告通过项、未验证范围与阻断。
- 保留他人的在途修改，写入前检查 Git 状态；密钥仅使用引用，不提交账户文件、私有会话、运行日志或本机路径。
- RuntimeAdapter/ProjectAdapter/GateAdapter 插件及配置均需版本绑定；运行中 attempt 不读取可变的 latest。
