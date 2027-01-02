---
status: active
owner: synodx-maintainers
---

# SynodX 产品与协作设计

> **范围**：产品与协作合同 L0 全局总纲（核心对象、六层架构边界、全局红线与子合同路由）；各领域详细契约、Schema 与细则以 `docs/design/` 子合同为唯一正文权威。
> **状态**：设计文档持续有效；隔离样例、核心组件验收、本地主线合入与发布边界以 [实施路线](roadmap.md) 与 [CHANGELOG.md](../CHANGELOG.md) 为准。

## 1. 决策摘要

SynodX 是面向实际项目的轻量多 Agent 协作工具：以**薄确定性内核（Scheduler + Monitor + Store）+ 可插拔运行与治理边界**承接多源异族协作、受治文档生命周期及后续插件化与经验闭环演进（P4/P5 规划）。当前代码树涵盖六层 **854** 个 `synodx/*.py` 模块与 **32** 个统一 CLI 子命令。

- **统一任务工作台与唯一派发权威**：自有工作台、受托 Desktop、CLI 与 API 经统一任务控制接口接入唯一派发权威 Scheduler（见 [图 1 · 系统边界](diagrams/01-architecture-overview.svg) 上半部双向控制流）。整套四区工作台仍分批实施；纯 `REVIEW` 席（`dual_s1_or_mixed`）、L1/L2 `free_s1_first` 最低成本选路与 `task_id` 逐次账本已落地。
- **审监彻底分轨**：内容评审全用 `REVIEW-*` 纯 `REVIEW` 席（见 [图 2 · 三权与双轨](diagrams/02-design-principles.svg) 中层左轨）：重大方案走 `dual_s1_or_mixed`（优先 `2×异族 S1`，短缺时 `1×S1 + 2×异族 S2`，跑满 R1+R2）；L1 小包与 L2 合包支持 `free_s1_first | s2_only | free_s1_only | legacy` 及独立 `allow_paid` 门控；L3 最终快照执行一次 Lookback + S1 双轮。执行过程监督走「确定性规则（0 模型调用，已落地）→ S3 轻量 → S2 深度」只读右轨，不占内容票（S3/S2 自动升级标 `planned`）。
- **大任务 `task_id` 持久聚合**：`task_id` 独立于单次 Turn 与原生会话。同一需求建立单一任务聚合，从 `plan-review`（含 `supersedes` 与 `resume`）、滚动 `plan-draft`、波次拆包、工作区审核到过程监督自动继承同一 `task_id`，在 `analytics --report` 中输出去重后的逐次调用与四态费用明细（绝不用裸 `plan_id` 伪造 `task_id`）。聊天出现“方案”二字不触发双审，仅明确实施确认绑定方案版本移交后台。
- **按阶段重选与按对象独立**：各阶段从当前启用全量池重新选席，按当前审查对象的责任主体排除作者家族（方案作者仅提供只读输入时不自动算下游代码包作者；合包取责任并集，含原方案时再次排除方案作者）。
- **审批、预授权与红线**：评审通过与用户授权均满足才移交实施；预授权须事先绑定范围、期限、次数、费用上限与动作，扩权或增费只作用于未开始的尝试；对外发布与不可逆操作须另行明确授权。全局坚守单一写入者、零品牌硬编码、四态诚实成本（项目倍率 `0.0` ≠ 供应商零收费，未知标 `unknown`，禁付费时未知费用不合格）、进程退出与业务完成分离及未闭合阻断永不自动消失。
- **子合同全量路由（23 份受管子合同，唯一正文权威）**：
  - **配置、统计与扩展**：[分层配置与源池策略](design/configuration.md) · [派发统计、四态成本与 Tracing](design/analytics-and-trace.md) · [插件边界与知识闭环](design/plugins-and-knowledge.md)
  - **调度与恢复核心**：[调度器总纲与资源预算](design/scheduler/index.md) · [租约围栏与恢复](design/scheduler/lease-and-recovery.md) · [波次 DAG 与写集](design/scheduler/wave-dag-and-trellis.md) · [多项目调度枢纽](design/scheduler/multi-project-hub.md)
  - **调度选路、探测与审监**：[选路与成本均衡](design/scheduler/selection-and-cost.md) · [探测生命周期](design/scheduler/probe-lifecycle.md) · [级联免费优先](design/scheduler/cascade-free-first-routing.md) · [审监能力路由与波次](design/scheduler/audit-capability-routing.md)
  - **协作与评审域**：[角色分离与法定人数](design/collaboration/index.md) · [工作流与方案交叉评审](design/collaboration/workflow-and-plan-review.md) · [握手、会话续接与轮换](design/collaboration/sessions-and-handoff.md) · [多端 Desktop、Trellis 与 MCP 显式握手](design/collaboration/desktop-trellis-handshake.md)
  - **治理与状态退出域**：[受治文档与演进治理](design/governance/index.md) · [增量测试与提交 CI 回归](design/governance/testing-and-ci.md) · [交流归档与四层自动退出](design/governance/evidence-and-archive.md) · [长程“回头看”完整度治理](design/governance/long-horizon-lookback.md) · [Trace 回放与不变量守护](design/governance/trace-replay-and-invariants.md)
  - **控制台与互联域**：[控制台入口与前后端一致](design/console/index.md) · [状态监控、简单模式与脱敏](design/console/state-and-safety.md) · [扫码配对、语音与盲中继](design/console/remote-access.md)

## 4. 用户操作与核心模型

系统围绕 7 个核心对象协同：`Role`（职责与独立性）、`RuntimeProfile`（宿主/模型/预算/权限绑定）、`WorkRef`（指向原项目任务，不复制领域权威）、`Attempt`（固定输入执行身份）、`Claim`（有期占用与 fencing epoch）、`Handshake`（跨角色具名请求/响应）与 `Receipt`（不可伪造的原件摘要引用）。协议能力由探针核验，任务质量由实测证据建立；角色定义与运行实例分离，同源池多模型共享配额与频度权重。

### 4.1 角色完全可配置

角色 ID 由用户自由配置（非内核枚举），通过职责槽位与 `RuntimeProfile` 动态解耦绑定；作者不自审、同家族不进正式审监席，配置变更仅作用于新 attempt。完整角色配置、可选阶段模板与法定人数契约见 [角色分离与法定人数](design/collaboration/index.md)、[分层配置合同](design/configuration.md) 与 [运行时接入约定](runtime-adapters.md)。

## 5. 架构与唯一写入者

Web 控制台、CLI、MCP 与宿主薄插件统一经 intent API 访问本机 `coordinator`（Scheduler / Monitor / Store）；SQLite 仅存调度事务与发布 outbox，领域完成状态仍归原项目权威。外部仓库默认以只读 `observe` 接入，仅经 `owner` 授权后方可执行隔离工作树写入。架构图示见 [图 0 · 全景](diagrams/00-readme-hero.svg)、[图 1 · 总体架构](diagrams/01-architecture-overview.svg) 与 [图 2 · 设计思想](diagrams/02-design-principles.svg)，完整索引见 [图集](diagrams/index.html)。

### 5.1 项目内的协作文件

- **现行已落地双层零侵入状态目录（`implemented`）**：全局共享配置置于 `~/.synodx/`（`user-config.json`、`model-probes.json`、`turn-executors.json`、`onboarded-projects.json`）；默认 `observe` 只读接入时项目运行态置于 `<repo>/.git/synodx/`（`project-config.json`、`project-capability-matrix.json`、`capability-evidence.json`、`handshakes/ledger.json`、`self-host-audits/`、`dispatch-telemetry.jsonl` 与 `derived-status/`）。
- **激活写任务后的配置落点**：经 `config set` 将 `mode` 升为 `active` 或显式传 `--state-dir <repo>/.git/synodx` 时，项目状态继续保留于 `.git/synodx/`；若直接运行无 `--state-dir` 的 `onboard --mode active`，则写入 `<repo>/coordination/project-config.json`。
- **可选仓内策略与远期规划边界**：仓内 `.synodx/doc-*.json`、`.trellis/`（只读规范与工作包清单）与 `coordination/requests/<id>/` 仅在项目主动启用时按需使用。声明式 `team.yaml` 团队拓扑、常驻定时守护触发器与 `knowledge/` 经验库自动检索晋级闭环属 `planned` 规划（见 [roadmap.md](roadmap.md) P4/P5）。

### 5.2 交流与归档合同

关键交流留存、`finding_id` 闭环、四类证据分层、保留与 `hold` 策略、归档读回验证与删除分离，以及**状态管理四层自动退出与分层清理体系**（严格区分 `implemented` 底座与 `planned` 自动化强化，未闭合阻断与 `hold` 永不消失）统一归属 [交流归档与四层自动退出合同](design/governance/evidence-and-archive.md)。

### 5.3 内核架构六层模块边界

所有 `synodx/*.py` 模块由 `arch_layer_catalog.py` 唯一映射至六个单向职责层，经 `docs audit` 与 `verify` 执行 AST 静态对账（100% 归属零孤儿，第 1–5 层及内部治理模块禁止反向导入外层入口）：

| 层级 | 物理子包拓扑与核心职责 | 禁止依赖 | 权威子合同 |
|---|---|---|---|
| 1 | `synodx/runtime/{acp,adapters,discovery,evidence,execution,launch}`：客观探测、执行档案、ACP 桥接与用量提取 | 禁依赖 L2–L6 | [runtime-adapters.md](runtime-adapters.md) · [probe-lifecycle.md](design/scheduler/probe-lifecycle.md) |
| 2 | `synodx/policy/{allocator,config,context,lifecycle,plan_review,quorum,routing,trace}`：分层配置、池门禁、选路与成本纯策略 | 禁依赖 L3–L6 | [configuration.md](design/configuration.md) · [selection-and-cost.md](design/scheduler/selection-and-cost.md) |
| 3 | `synodx/storage/{analytics,fencing,ledgers,store}`：SQLite/WAL 事务、跨进程租约、代次围栏、账本与统计 | 禁依赖 L4–L6 | [lease-and-recovery.md](design/scheduler/lease-and-recovery.md) · [analytics-and-trace.md](design/analytics-and-trace.md) |
| 4 | `synodx/orchestration/{dispatch,mobile,pipeline,plan_review,projects,scheduler,sessions}`：波次 DAG、枢纽、工作树与会话交接 | 禁依赖 L5–L6 | [wave-dag-and-trellis.md](design/scheduler/wave-dag-and-trellis.md) · [multi-project-hub.md](design/scheduler/multi-project-hub.md) |
| 5 | `synodx/telemetry/{bootstrap,gc,resources,trace,watchdog}`：无头看门狗、停止证明、Trace 归集、压缩与运行态 GC | 禁依赖 L6 | [evidence-and-archive.md](design/governance/evidence-and-archive.md) · [analytics-and-trace.md](design/analytics-and-trace.md) |
| 6 | `synodx/interfaces/{api,cli,dashboard,governance,remote,views}`：文档/架构体检、`verify` 及 CLI/Dashboard/MCP/移动入口 | 外部仓不默认强启软插件 | [governance/index.md](design/governance/index.md) · [console/index.md](design/console/index.md) |

## 7. 调度与恢复合同

### 7.1 一个项目一个触发权威

持久 Scheduler 为唯一派发权威，接收六类触发并按语义去重键、老化防饥饿与具名未派发原因确定性调度；详参 [调度器总纲](design/scheduler/index.md)。

父方案保存目标和架构，项目所有者对模块边界与操作权限单独授权。只读规划席根据实际成果提出本轮候选，Scheduler 将候选落实为精确写集，派发与写回均核验同一授权版本。范围内沿用父批准，只有扩展边界或权限才需要新的范围授权。模块规则、跨提交继承和单次整合的判据见[授权模块与操作](design/scheduler/wave-dag-and-trellis.md#授权模块与操作)。

### 7.2 进程、会话和证据分开

attempt 状态、进程退出与领域交付严格分离，经两阶段启动对账、递增 `epoch` 租约、独立工作树、WAL 原子发布与无头看门狗 `qualified_stop_proven` 消除双 writer；详参 [租约围栏与恢复](design/scheduler/lease-and-recovery.md)（图示 [图 4](diagrams/04-execution-and-handshake.svg) · [图 6](diagrams/06-multi-agent-dag-and-watchdog.svg)）。

### 7.3 资源与预算

按源池、工作树、集成锁与设备四维声明容量（按 `backend_pool_id` 独立 AIMD 并发），共享源池多模型共用配额与权重；硬执行显式预算且不可计量标 `unknown`。同一就绪集合联合比较可行组合，避免低档任务占住唯一高档席；全生命周期调用与消耗按 `task_id` 聚合并输出去重逐次明细（项目倍率 `0.0` ≠ 供应商零收费，禁付费时 `unknown` 判不合格）。
配额、写锁或等待用户决定属合法等待，不计为漏派。详参 [调度器总纲](design/scheduler/index.md)、[选路与成本](design/scheduler/selection-and-cost.md)、[级联免费优先](design/scheduler/cascade-free-first-routing.md) 与 [审监能力路由](design/scheduler/audit-capability-routing.md)。

### 7.4 评审和接收

交付绑定准确基线与验证证据。内容评审（`REVIEW-*`）与被审对象作者 `origin_family` 互不相交，并按不可变提交增量对账；输入或 HEAD 漂移使旧票失效（并发放行时序见 [图 3 · 并发流水与门禁](diagrams/03-request-to-dispatch.svg) 泳道 A/C/B）：

- **L0–L3 分级漏斗**：L0 为确定性程序验证（0 模型席）；L1 常规小包与 L2 阶段合包支持单席异族审核（`l1_tier_policy` / `l2_tier_policy` 可配 `free_s1_first` 优先零倍率异族 S1 再选 S2、`s2_only`、`free_s1_only` 或 `legacy`，L1 通过即释放依赖它的后继包）；L3 对最终快照执行一次 Lookback 加异族 S1 双轮；重大方案走 `dual_s1_or_mixed` 纯 `REVIEW` 席（优先 `2×S1`，仅一席合格 S1 时为 `1×S1 + 2×S2`）。
- **票池与收敛边界**：内容评审票均为正式 `REVIEW` 票，零票顾问不能充当正式单审；必需票齐全、全票通过且零未决阻断才批准，历史签收不替代本轮评审。详参 [角色分离与法定人数](design/collaboration/index.md)。

### 7.5 独立监督者

执行过程监督与内容评审分轨运行（见 [图 4 · 过程监督与握手](diagrams/04-execution-and-handshake.svg) 上半部阶梯），不占 `REVIEW` 票，实现者或集成者不得代签关闭 `blocking`：

- **只读监督阶梯**：每次派发与执行回执先跑确定性规则检查（`rules_only`，0 模型调用）；发现疑点升 S3 轻量监督；复杂冲突再升 S2 深度监督。S3 不投正式内容票，S2 监督 Scheduler 时不投方案票，监督事件禁止递归触发监督。
- **落地与纠正边界**：确定性规则检查已落地；S3/S2 自动分级按批次接入验收（`planned`），缺合格监督模型须显式报未覆盖。监督模型只提交证据与有界提案，由 Scheduler 在原授权内最多自动纠正 1 次。详参 [角色分离与法定人数](design/collaboration/index.md)。

### 7.6 状态监控

Monitor 提供主机/进程、会话、进展、证据当前性、依赖阻断与资源预算六维确定性观测，仅产事件不改调度态；完整观测、简单模式与跨面 `viewer` 脱敏见 [状态监控、简单模式与脱敏合同](design/console/state-and-safety.md)。

#### 7.6.1 关键受治文档全生命周期管理合同

关键文档由内核 `doc_truth_auditor` 与可选软插件 `builtin.doc_governance` 保护，覆盖链接/锚点、六层架构、CLI 覆盖、代码绑定、实时指标、防膨胀、BFS 反孤儿、锁安全受审修订及 Feature/架构演进治理协同规则；详参 [受治文档与演进治理合同](design/governance/index.md)。

### 7.7 角色握手与交接

现行主线通过多端 MCP 显式握手账本（`role-handshake/1`，`offered → acknowledged ↔ input_required → delivered → accepted | changes_requested | rejected` 及 `cancelled | expired`，绑定已注册会话身份、双向写集互斥、Trellis 图纸哈希与三方快照回执核验）、编码前方案盲审（`plan-review`）、写回合审批与会话轮换续接（`session`）完成跨角色交接；详参 [多端 Desktop、Trellis 与 MCP 显式握手](design/collaboration/desktop-trellis-handshake.md) 与 [握手、会话续接与轮换合同](design/collaboration/sessions-and-handoff.md)。

### 7.8 暂停、继续与断续开发

暂停仅禁新派发而让在途交付至安全点，断续开发基于既有运行库与证据投影，支持长程轮换交接（`<= 4096B` 信封）与诚实原生恢复核验；详参 [握手、会话续接与轮换合同](design/collaboration/sessions-and-handoff.md)。

## 8. 配置与命令草案

所有配置、需求提交、只读探索与控制台交互统一经后端 typed intent 与 CAS 持久化，实际可用统一 CLI 以 [README.md](../README.md#统一-cli-命令速览) 与 `docs audit` 实测为准（流程见 [图 3](diagrams/03-request-to-dispatch.svg) · [图 5](diagrams/05-knowledge-loop.svg)），详参 [控制台入口合同](design/console/index.md) 与 [扫码配对、语音与盲中继合同](design/console/remote-access.md)。

### 8.2 插入节点与在途工作流

在途工作流节点插入经 `prepare → validate → activate` 与 `expected_revision` CAS 生成后继版本或 `RunAmendment`，不追认已运行节点满足新增前置；详参 [控制台入口合同](design/console/index.md)。

### 8.5 工作流推荐、协同设计与多方评审

工作流定义与多文件/架构改造须经 `plan-review` 编码前置跨家族评审（`freeze → Blind R1 → seal-r1 → Cross-Review R2 → plan-approval-receipt/1`）及覆盖矩阵核验，严禁多数票覆盖未闭合 Blocker；详参 [工作流与方案交叉评审合同](design/collaboration/workflow-and-plan-review.md)。

## 11. 必须可否决的验收

原 §11 全部 **62 条**可否决验收判据已按职责域 100% 无损迁入唯一所属子合同（零遗漏、零双份正文）：

| 所属子合同 | 承接的原 §11 判据编号 |
|---|---|
| [scheduler/index.md](design/scheduler/index.md) | #1、#6、#9、#10、#16、#49 |
| [scheduler/lease-and-recovery.md](design/scheduler/lease-and-recovery.md) | #2、#3、#4、#7、#12、#19、#45、#50 |
| [scheduler/wave-dag-and-trellis.md](design/scheduler/wave-dag-and-trellis.md) | #8、#11、#47、#48 |
| [collaboration/index.md](design/collaboration/index.md) | #5、#13、#14、#17、#51 |
| [collaboration/workflow-and-plan-review.md](design/collaboration/workflow-and-plan-review.md) | #31、#32、#33、#34 |
| [collaboration/sessions-and-handoff.md](design/collaboration/sessions-and-handoff.md) | #18、#37、#38、#39、#40、#46 |
| [governance/index.md](design/governance/index.md) | #20、#43、#44 |
| [governance/evidence-and-archive.md](design/governance/evidence-and-archive.md) | #55、#56、#57、#58、#59、#60、#61、#62 |
| [console/index.md](design/console/index.md) | #21、#22、#23、#24、#25、#26、#41、#42 |
| [console/state-and-safety.md](design/console/state-and-safety.md) | #15 |
| [plugins-and-knowledge.md](design/plugins-and-knowledge.md) | #27、#28、#29、#30、#35、#36、#52、#53、#54 |

### 11.1 会话线程续接与跨会话消息合同（`AC-PROD-SESSION-THREAD-MESSAGING`）

锁安全会话账本、`PERMISSION_RANK` 禁提权、原生续接证据、`<= 4096B` 摘要与受限 `start-intent` 详见 [握手、会话续接与轮换合同](design/collaboration/sessions-and-handoff.md)。

### 11.3 单实例多项目调度路由、可视化配置与审批闭环合同（`AC-PROD-MOBILE-SCHEDULER-ROUTING`）

`UnifiedSchedulerHub`、`scheduler_routing`、`observe` 只读门禁、审批前零执行与跨项目隔离恢复详见 [多项目调度枢纽合同](design/scheduler/multi-project-hub.md) 与 [分层配置合同](design/configuration.md)。

### 11.4 跨进程租约围栏、后代进程树停止证明、多项目异构 HEAD 扇出确认、会话级有界授权、启动意图消费与项目能力权重矩阵合同（`AC-PROD-DISTRIBUTED-FANOUT-INTENTS`）

`epoch` 租约与停止证明见 [租约围栏与恢复](design/scheduler/lease-and-recovery.md)；`allow_session` 与扇出确认见 [多项目调度枢纽](design/scheduler/multi-project-hub.md)；`start-intent` 消费见 [会话续接与轮换](design/collaboration/sessions-and-handoff.md)；派发治理门禁见 [受治文档与演进治理](design/governance/index.md)。

## 13. 研究来源与当前交付边界

调研导入来源见 [docs/research/design-import.json](research/design-import.json)；配置示例草案见 [examples/executor-profile.proposed.yaml](../examples/executor-profile.proposed.yaml)。本文件及 `docs/design/` 子合同只定义产品与协作契约，不在设计正文堆砌历史合入流水——各切片验收、本地主线合入与发布状态统一以 [实施路线](roadmap.md) 及 [CHANGELOG.md](../CHANGELOG.md) 为准。
