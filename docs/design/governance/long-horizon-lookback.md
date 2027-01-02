# 长程任务完整度与“回头看”治理体系

- **范围**：定义跨多条已合入切片的业务域级端到端完整度核验与“回头看”治理体系（`builtin.long_horizon_lookback`），涵盖 `completeness-manifest/1`、`principle-quality-audit/1`、五轴核验探针（含 Axis 5 自举实证证明）、里程碑/横切变更触发规则、`lookback-report/1` 结构化回执与机械护栏沉淀飞轮。
- **维护责任 / 权威**：从属 [docs/design.md](../../design.md) §5.3 / §7.6 / §9 与 [AGENTS.md](../../../AGENTS.md)；按薄内核软插件原则实现，不在通用内核硬编码具体业务域或模型品牌。
- **状态**：active / 已落地软插件与确定性 Trace 功能级 Dry-Run 守护（`lookback_contract_policy.py`、`trace_dry_run_fixture_contract.py`、`builtin_trace_fixtures.py`、`trace_functional_dry_run_runner.py`、`trace_fixture_freezer.py`、`lookback_trace_drills.py`、`lookback_plugin.py`、`cli_lookback_commands.py`、`coop_lookback_audit`）。
- **来源**：2026-12-24 跨家族实读审查实证（主线 `main@a6623ab9` 40+ 切片全绿后域级回看暴露 15 项跨切片 P1 漂移）及 2025–2026 社区长程 Agent Harness 工程实践。

---

## 1. 问题定义与结构性根因

单切片治理（冻结计划评审、不相交写集、跨家族增量审监与隔离全量测试）只能保障**增量局部正确性**，无法自动防止长程多切片演进中的四类系统级熵增（Cross-Slice Drift）：

1. **半截链路（Half-Wired Feature）**：新配置或新能力仅接通查询/展示侧，未接通执行写入或额度扣账侧，导致不同入口口径割裂。
2. **跨切片契约漂移（Producer-Consumer Drift）**：前序与后序切片对同一字段的时间语义、枚举值或 DTO 嵌套路径理解不一致，各自局部 diff 与 mock 单测均能通过。
3. **横切不变量在老表面衰减（Global Invariant Decay）**：受单切片写集隔离约束，权限脱敏、多项目隔离等全局不变量只在最新切片生效，老页面或旧模式遗漏清理。
4. **合成测试盲区（Synthetic vs Live Truth）**：理想化单测全绿，但对真实运行态遥测与账本做只读复算时仍暴露大量未覆盖、缺归属或语义标记失真。

## 2. 社区最新实践参考与本地取舍（2025–2026）

| 社区实践来源 | 核心工程机制 | 本仓吸收与边界取舍 |
|---|---|---|
| Anthropic *Effective harnesses for long-running agents* (2025) & *Harness design* (2026) | 独立鲜活上下文的怀疑派评估者（Skeptical Evaluator）、外部冻结功能清单、真实环境端到端验收 | 复用跨家族只读审监对抗单模型自评乐观偏差；以受治清单取代口头完成声明；保留人工/门禁终裁 |
| OpenAI *Harness engineering* (2026) | `Agent = Model + Harness`、机械化架构不变量（Architectural Invariants）、持续后台扫熵（Continuous GC） | 每次“回头看”抓出的高频漂移沉淀为永久机械门禁；后台巡检仅只读出提案，严禁静默改主线 |
| Multi-Agent Contract Testing & Decision Lineage | 跨边界版本化契约矩阵、绑定精确 revision 的实证回执与需求-测试全链追溯 | 回执强制绑定 `code_anchor_commit`；变更后自动失效旧证；与现有 Trace 和治理门禁统一台账 |

## 3. 与现有治理能力的分工（SSOT）

本能力不复制已有调度器、测试或文档工具，仅补齐跨切片域级核验层：

| 现有能力 | 作用粒度 | 负责问题 | 与 `Look-Back Engine` 的关系 |
|---|---|---|---|
| `semantic_checkpoint_policy` / 会话轮换 | 单长程任务内 | 防上下文切换失忆与崩溃续作 | 管过程连续性；本能力管多切片结果完整度 |
| `verify` / `verify --changed` | 单次提交 / 影响域 | 确定性单测、E2E 与静态门禁 | 本能力发现的高频漂移最终沉淀进 `verify` |
| `audit-wave`（WP / `__integration__`） | 单切片增量 diff | 本次增量代码与集成是否合格 | 本能力复用其跨家族只读底座，改按业务域触发 |
| `docs audit` | 受治文档与模块映射 | 链接、模块归属与代码绑定真值 | 本能力扩展至运行时契约、前后端 DTO 与实盘对账 |

## 4. 核心能力定义（五大组件）

### 4.1 声明式能力完整度与不变量清单（`completeness-manifest/1`）

由具体项目按业务域声明（不写入通用内核）：

- **端到端链路清单**：声明 `producers → store → consumers → ui_surfaces` 全节点，防止半截接入。
- **横切不变量声明**：声明必须覆盖全部新老入口的全局契约（如全出口脱敏矩阵、多项目隔离、时间语义、枚举 SSOT）。
- **实证状态投影**：禁止手写“已完成”；状态仅由绑定 `code_anchor_commit` 的探针或审计回执自动投影（`verified` / `drifted` / `stale` / `unverified`）。

关联工作树优先读取本地声明，缺省时读取同一 Git 仓库主工作树的声明。第五轴按能力划分文件，每个文件只归属一个证明范围，合计必须覆盖全部声明文件。已有任务以 `task_id` 绑定原回执，未记录任务元数据的旧回执只能用原 `wp_id` 和回执摘要定位。验票复用原始席位、审核写集与任务证据，不按切片名或文件名寻找其他任务的票。

每项证明的文件摘要从原回执按该能力范围计算。证明提交须为审核基线或其直接子提交，合入后必须能沿一条内容未变的父提交链追溯，且当前文件仍与审核快照相同。其他任务合入不影响该证明。范围内文件变化时，只更新对应任务的证据引用，未被新证据覆盖的变更继续报告漂移。显式 `--audit-receipt` 仍使用独立的严格提交核验路径。

### 4.2 四轴“回头看”核验探针

| 核验轴 | 性质 | 核验内容 |
|---|---|---|
| Axis 1 机械跨面契约门禁 | 确定性、快速 | 跨出口脱敏矩阵、生产者↔消费者枚举与字段契约、前后端 DTO 消费一致性检查 |
| Axis 2 实盘/样例数据对账 | 只读复算 | 量化 `unknown`/损坏行/缺归属原因，对比同窗口下 CLI / API / Snapshot / Trace 指标差异 |
| Axis 3 域级自动分片审计 | 跨家族 `tier_s1` 只读 | 按业务域而非 diff 启动 `audit-wave`，按文件/墙钟预算自动分片防超时，要求 `path:Lxxx` 与反例 |
| Axis 4 活体黑盒演练（可选） | 隔离环境状态流 | 真实用户跨状态回归（如权限热降级、切项目并发操作、长任务切换失败恢复） |

### 4.3 触发时机与止损纪律

严格遵守 [AGENTS.md](../../../AGENTS.md) 止损硬停线，不阻塞日常小切片：

1. **里程碑触发**：同域累计合入可配置数量（如 3–5 条）切片后建议或触发域级回看。
2. **横切变更触发**：修改脱敏、定价、遥测 Schema、多项目隔离等横切模块时，自动标红关联老入口为 `lookback_recommended`。
3. **显式按需触发**：提供统一入口（如 `synodx lookback --domain ... --mode fast|full`）按需执行 Axis 1–2 快检或全四轴审计。
4. **后台低频扫熵**：按预算只读巡检，仅产出结构化整改提案，严禁静默写仓或自动合入。
5. **L3 最终快照**：对最终快照做一次 Lookback，加一轮异族 S1 双审。未达标就停止，并提交一次裁决。回头看单独从当前启用的全量池选席。原模型可以说明决策，不能独立批准自己负责的成果。交付要分别举证已验证、已接收、已提交、已合入和已发布。自动双轮接入仍按批次验收，现有 `lookback` 入口不等于该门禁已经全自动。

### 4.4 结构化回执与护栏沉淀飞轮

- **统一回执（`lookback-report/1`）**：绑定 `code_anchor_commit`、`manifest_digest`、覆盖/未覆盖边界、分域完整度与去重后的稳定 `finding_id`。
- **一键派生整改**：支持将选定 `P0/P1` 发现分组为不相交写集草案，走标准 `plan-review → dispatch → audit-wave → verify` 闭环。
- **护栏沉淀飞轮**：关闭任一跨切片 `P0/P1` 发现时，同步沉淀一条低成本永久机械契约测试（Axis 1/2），避免同类漂移复发。

## 5. 五轴核验与已落地入口

- **Axis 1**：机械跨面契约与三原则（`thin_hard_kernel` / `pluggable_soft_plugins` / `intra_task_freedom`）快检，已接入 `docs audit` 与 `verify`。
- **Axis 2**：只读复算 `.git/synodx/` 运行态账本损坏与漂移。
- **Axis 3**（`full`）：结合 `domain_roles.pack` 可插拔角色包输出领域审查对齐状态。
- **Axis 4**（`full`）：只读/隔离环境黑盒演练与**确定性 Trace 功能级状态机 Dry-Run 守护**：
  - 双模式零模型回放（`RecordedTraceReplayAdapter` + `run_single_trace_fixture_dry_run`）：默认 `no_subprocess_isolated_fs` 拦截 `subprocess.run/Popen` 强制 `0` 子进程派生（含磁盘 `EpochAuthority` 崩溃冷加载与迟到代次拒收围栏）；可选 `hermetic_local_git`（`HermeticLocalGitRunner`）屏蔽宿主 `gitconfig`/Hooks/凭证助手/网络协议并校验沙箱文件边界；
  - 双轨代码评分器（`Trajectory + Outcome`）与 5 条零依赖内置回归基线（`builtin_trace_fixtures.py`：能力池静态稳定与最低成本选路、级联升级、异族审监返修自纠、写集越界与崩溃代次围栏、人工后修与 `plan_coordination_lifecycle_exit` 终态退出编排），串联 L5 `build_trace_timeline` 校验 `operator`/`viewer` 零泄漏；
  - 故障转回归基线提取与软插件门控：`synodx lookback --mode full [--trace-fixtures-dir <dir>]` 加载外部基线（缺失/空目录/损坏返退出码 `3`）；`--freeze-trace-fixture --task-id <id> --fixture-out <path>` 只读提取 `.git/synodx/` 任务轨迹（禁写 `.git/`、三重剥离宿主路径/凭据/`<think>` 块、按提交与写集交集标注 `human_post_fix_candidate` / `human_post_fix_confirmed`）；插件处于 `disabled` 或 `draining` 时保持零读取、零执行。
- **Axis 5**：`dogfood_proof` 三方 `scoped_tree_sha256` 与 `code_anchor_commit` 一致性核验，首次引导支持非循环 `bootstrap_first_run`；缺实证报 `unverified_no_dogfood_proof`（退出码 `2`）。
- **CLI / MCP / Dashboard**：`synodx lookback --project <root> --mode fast|full`、`coop_lookback_audit` 及 Dashboard 快照 `lookback_summary`（`viewer` 严格脱敏）。
- **真入口回放与 22 项架构不变量演进合同**：真实生产入口 L1 Seam 回放、12 条 Golden 矩阵与三层同步门禁见 [trace-replay-and-invariants.md](trace-replay-and-invariants.md)。
