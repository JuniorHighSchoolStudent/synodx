# 实施路线

这是产品切片路线，不是已批准的逐步实施计划。完整产品合同与子域细则见 [产品设计总纲](design.md)。

## 当前交付

- **当前主线基线（`v0.1.0` 公开发布基线）**：代码树涵盖六层 **854** 个 `synodx/*.py` 模块与 **32** 个统一 CLI 子命令。完整公开变更由 [CHANGELOG.md](../CHANGELOG.md) 维护，派生实时状态由 `python -m synodx docs hook run / sync-status` 投影至 `.git/synodx/derived-status/`。
- **近期主线交付摘要**（详细条目以 [CHANGELOG.md](../CHANGELOG.md) 为唯一权威）：
  - **能力池静态稳定、最低成本探测选路与确定性 Trace 功能级 Dry-Run 守护**：落地 `v2` 执行器指纹抗运维噪声与受控 `v1` 兼容续期、单调 `record_revision` CAS、纯审监探针裁剪与最低成本优先探测、只读审监后三态工作区漂移归因与双层诚实 `project-status`；新增双模式零模型状态机回放（`no_subprocess_isolated_fs` 零子进程 + `hermetic_local_git` 密封本地 Git）、5 条零依赖内置回归基线与只读脱敏故障固化器（`lookback --freeze-trace-fixture`）。
  - **大任务 `task_id` 逐次成本账本与 L1/L2 `free_s1_first` 最低成本策略**：单一 `task_id` 跨 `plan-review`（含 `supersedes`/`resume`）、滚动 `--plan-draft`、波次派发、工作区审核、过程监督与移动端回合自动继承；`analytics --report [--task-id]` 输出去重逐次调用与消耗明细，分列项目倍率 `0.0` 与美元四态成本；L1/L2 新增 `l1/l2_tier_policy`（`free_s1_first | s2_only | free_s1_only | legacy`）与 `l1/l2_allow_paid`，支持 `dual_s1_or_mixed` + `strict_hold` 单席零倍率异族 S1 优先选路。
  - **父方案模块授权、滚动拆包与波次隔离集成**：父方案固定目标与模块边界，Scheduler 按验收缺口与 `package-checkpoint/1` 滚动拆包，经 `wave_worktree_integrator.py`、`dispatch --wave-manifest` 与第 24 个 MCP 工具 `coop_dispatch_wave`（强制 `approved_verifiers` 白名单）原子合入。
  - **默认异族方案双审、显式握手与零侵入生命周期**：`onboard` 默认开启两轮方案双审与五大外部先验核验；落地 `.git/synodx/handshakes/` 显式握手与零 Token 事件等待流、桌面四维防冲突预检、欠费熔断与 `3600s` 免指纹单飞重探、单任务资源表工作树回收（`store_task_resources.py` / `worktree_reclaim.py`）及 `mcp --release` 在线发布回滚。
  - **调度器 v2 校准、远程增量订阅与分层 CI 回归**：落地 HRRN 老化、HEFT 关键路径波次排序、Gradient2 延迟梯度退避、Pareto/HarnessTax 与在线 UCB 校准、本地 `pricing-catalog/1`、Remote Control Protocol v1 `mobile/feed` 与 `verify --changed` 递归六层子包 AST 增量门禁。
- **后续排期主线**：
  1. **长程会话与延迟梯度联调**：Stage 2 长程自动检查点、主动会话轮换前端续传闭环，以及跨进程持久化延迟梯度并发账本默认联调与离线容忍带回写工作流；
  2. **声明式团队编排与第三方适配器 SDK（P4 规划）**：在现有分层 JSON 配置与 `.git/synodx/handshakes/ledger.json` MCP 握手底座上，演进声明式 `team.yaml` 角色拓扑、常驻定时触发守护器与标准第三方 `RuntimeAdapter / ProjectAdapter / GateAdapter` 插件 SDK；
  3. **经验与知识积累受控改进闭环（P5 规划）**：在现有遥测统计与离线 Pareto/影子回放基础上，落地项目内 `knowledge/` 经验条目（Observation → Lesson → Improvement）检索复用、冻结评测集对照验证与有界试用激活/回滚闭环；
  4. **远程多宿主机协同**：与独立远程仓 [synodx-remote](https://github.com/JuniorHighSchoolStudent/synodx-remote) 的多宿主机与双向审批演进。
  5. **统一任务工作台分批**：见下文。四区、S3/S2 全自动分级、预授权自动推进与跨端租约换代保持 `planned`。纯评审席试点已经跑过。
- 前 36 条历史切片 DAG 见 [历史切片归档](roadmap-archive.md)。

## 工作台分批（产品目标，不是平台 P0–P5）

自有工作台、受托 Desktop、CLI 与 API 经统一任务控制接口进入唯一 Scheduler。任务号独立于 Turn 与原生会话。未启用的项目不改策略，快捷回合继续兼容。下面的批次是依赖关系，不是上文的平台宏观阶段。

| 批次 | 范围 | 退出条件 |
|---|---|---|
| P0 存量清理 | 核对模型目录、S1 资格、分层费用、已有票据与冷却。型号歧义留在选择配置。本批不激活新评审策略 | 恢复文件预算与增量回归。短缺规则留给后续包 |
| P1 最小主链 | 任务受理合同与阶段审批策略先并行，再接入持久事件和调度 | 一次确认、一个小包、首次验收。重复确认与崩溃恢复不二次执行 |
| P2 并发与资源 | 按任务拆包、验证依赖图、逐包释放、联合选席和身份回读 | 锁定不可用、同名异价、额度耗尽、写集冲突和部分完成可分开验证 |
| P3 审监与入口 | 调度监督、分级成果审查、工作台和 Desktop 委托串到同一阶段状态 | 无 Desktop、两种 Desktop 与混合接力留下分阶段回执 |
| P4 自举与发布 | 用真实需求验证并行与提前释放，并注入漏派、失联、错型号、迟到回执和停滞修订 | 重复写回、越权审批、收费越界或丢票即停止推广。未授权不推送 |

十八个工作包按就绪滚动派发，横向分组之间没有全局屏障。共享文件必须等前一次写入完成再重新授权。涉及前端的包还要把静态产物纳入受控写集。

- **清理与策略**：P01、P02 无前置，可并行。P03 依赖二者，负责绑定生成与整批验收。P04 依赖 P02 与 P03，只实现短缺判定，禁止激活。P05 依赖 P03 与 P04，旧策略批准后才接入选席、冻结和验真。
- **资源与任务**：P06 依赖 P03，收口同名异价和免费额度。P07 依赖 P03 与 P05，核对 R1/R2 保票。P08 依赖 P05、P06、P07，建立任务聚合、幂等回执和事件缺口补快照。P09 与 P10 都依赖 P08，分别做授权移交和阶段预算。
- **执行与审监**：P11 依赖 P09 与 P10。P12 依赖 P06 与 P11，按审查对象排除作者。P13 依赖 P09 与 P12。P14 依赖 P08 与 P11。P15 依赖 P10、P12 与 P14。P16 依赖 P08 与 P13–P15，目标是四区共用一个事件游标，页面本身仍是 `planned`。
- **通路与发布**：P17 依赖 P11 与 P13–P16。P18 依赖 P17，做回头看、故障矩阵和发布前检查。后续发单按当前基线去重，禁止把已跑过的试点写集照单重跑。

**已运行的 `dual_s1_or_mixed` 试点**：三名异族 `REVIEW` 完成方案两轮，六票均为 PASS，没有使用监督票。两个独立测试包经隔离工作树写回，执行者是 E3，项目倍率 `0.0`。证据覆盖正式评审到两包运行和验证。它不能代表每个阶段都已自动化，也不能在没有合格监督模型时显示检查通过。S1 正式评审和执行监督不共用投票名额。

## 当前开发团队与多源动态协作约束

以下为持久守护 Scheduler 完整投产前的项目级开发协作策略；产品内核仅提供默认等权与完全可配置的三层策略，本仓开发配置不固化为内置设定或品牌路由，产品化后由 [design §5.1](design.md#51-项目内的协作文件) 的 `team.yaml` 承接。

| 职责槽位 | 声明式源池与模型选择机制 | 职责、能力下限与独立性约束 |
|---|---|---|
| 协调 / 拆包 / 受审集成 | 使用 `BusinessDagOrchestrator`、`DisjointWriteSetClaimManager`、`pool-gate` 与 `docs` 门禁 | 负责拆包、不相交写集认领、无头看门狗派发、门禁验证与受审集成；不参与评审或监督投票 |
| 波次并行实现 / 返修 | 由 `discover` 客观分层证据结合 `pool_gates`、`allowed_model_sources` 与 `pool_usage_weights` 动态选路 | 按不相交写集并行实现、测试与返修；作者 `origin_family` 进入污染集，不得参与本候选任何评审或监督席位 |
| 内容评审·重大方案 | 异族双轮；新项目默认 `dual_s1_or_mixed` | 纯 `REVIEW` 席：优先 2×S1；仅一席合格 S1 时为 1×S1+2×S2 |
| 内容评审·L1/L2 | L1/L2 单席异族正式 `REVIEW`（支持 `free_s1_first` / `s2_only` / `free_s1_only`） | 优先零倍率异族 S1、其次 S2，禁付费 S1 溢出；禁付费时未知费用不合格 |
| 内容评审·L3 | 最终快照 Lookback 加异族 S1 双轮 | 未达标即停并提交一次裁决；历史签收不代替本审 |
| 执行过程调度监督 | 确定性规则（`rules_only` 零模型，已落地）→ S3 轻量 → S2 深度 | 不占内容评审票；S3/S2 自动分级按批次验收（`planned`），缺席不得报已监督 |

- **源池门禁与权重分离**：`pool_gates`、`enforce_pool_gates`、`default_pool_enabled`、`pool_usage_weights`、`allowed_model_sources` 与 `audit_role_min_tiers` 统一置于用户可配策略层，贯穿探测、分配、并发追踪、执行与仲裁收票。
- **按池自适应并发**：各已启用 `backend_pool_id` 独立维护 AIMD 配额；停用池在全链路拦截，切换 `enabled: true` 即可零代码改动恢复。

## 当前产品切片：隔离纵向样例与核心治理组件

当前交付聚焦已批准目标的滚动执行。已接通项目验收观察、按缺口拆包、模块授权、按包复用检查点、隔离写回和有界修订。后续重点是跨宿主中断、再连接和真实交付证据的持续回归。进度以当前目标的验收证据为准，发布仍由项目决定。参见[调度合同](design/scheduler/wave-dag-and-trellis.md)与[变更摘要](../CHANGELOG.md)。

受管表中 `AC-PROD-ROADMAP-CHANGELOG-GOVERNANCE` 维护路线图和变更日志的联合治理，已完成的 36 条历史切片见[历史切片归档](roadmap-archive.md)。

### 受管产品切片矩阵

下表为人类审阅与 `python -m synodx docs audit / sync-status` 共同消费的切片定义，活跃表与 [历史切片归档](roadmap-archive.md) 联合构成完整 DAG：

| `roadmap_item_id` | `work_ref` | `coverage` | `depends_on` | `requirement` |
|---|---|---|---|---|
| `AC-PROD-TRACE-EXTERNAL-LABELS-AND-LAYOUT` | `slice-ac-prod-trace-external-labels-and-layout` | `full_item` | `AC-PROD-TRACE-SEMANTIC-READABILITY` | Trace 外部标签、源池标识与紧凑流体布局闭环，统一审监角色边界、语义去重与跨断点无溢出重绘 |
| `AC-PROD-TRACE-SESSION-STATUS-TRUTH` | `slice-ac-prod-trace-session-status-truth` | `full_item` | `AC-PROD-TRACE-SEMANTIC-READABILITY` | Trace 会话状态真值端到端闭环，统一非终态 paused 与闭集状态映射并保留顶层真实状态与前端状态徽章 |
| `AC-PROD-ROADMAP-CHANGELOG-GOVERNANCE` | `slice-ac-prod-roadmap-changelog-governance` | `full_item` | `AC-PROD-DOC-LIFECYCLE`, `AC-PROD-TRACE-EXTERNAL-LABELS-AND-LAYOUT`, `AC-PROD-TRACE-SESSION-STATUS-TRUTH` | 路线图活跃/归档双表联合 DAG、Keep a Changelog 变更日志与文档防膨胀机械门禁 |
| `AC-PROD-TRACE-FUNCTIONAL-DRY-RUN-GUARD` | `mission-parent-lineage-clarified-0101` | `full_item` | `AC-PROD-ROADMAP-CHANGELOG-GOVERNANCE` | 能力池静态稳定、最低成本优先探测选路与双模式确定性 Trace 功能级状态机 Dry-Run 回归守护及只读脱敏故障固化器 |
| `AC-PROD-TRACE-REPLAY-ARCH-GUARD` | `slice-ac-prod-trace-replay-arch-guard` | `full_item` | `AC-PROD-TRACE-FUNCTIONAL-DRY-RUN-GUARD` | 真入口 L1 Replay Seam、22 项架构不变量、两阶段 Diff、缓存友好上下文编译器与 12 Golden 三层同步门禁（见 [trace-replay-and-invariants.md](design/governance/trace-replay-and-invariants.md)） |

## 历史交付入口

- [CHANGELOG.md](../CHANGELOG.md)：按版本倒序的公开交付摘要与未发布变更（历史交付唯一入口）。
- [历史切片归档](roadmap-archive.md)：前 36 条已完成历史切片 DAG 归档表。

## 按依赖推进（平台宏观阶段 P0–P5）

| 阶段 | 范围 | 关联受管切片 | 退出证据 |
|---|---|---|---|
| P0 复用裁定 | 核对候选底座、既有提取边界、运行时扩展面、配置目录发现与收票基线 | `AC-P0-REUSE`、`AC-P0-REVIEW-INTAKE`、`AC-PROD-CONFORMANCE` | 固定底座与边界；严格收票与治理前置生效 |
| P1 只读纵向贯通 | 项目快照、跨用户环境发现、锁安全状态投影、关键文档自举真值审计与轻量只读 Web | `AC-ONB-INSPECT`、`AC-PROD-RECORD`、`AC-PROD-DOC-LIFECYCLE` | 同 revision 状态投影、代码与文档/图集双向对账及证据导航 |
| P2 有界执行 | 源池启停门禁与开启、模型选择与频度权重、审监能力下限与异族分配、看门狗与异族审监 | `AC-PROD-MONITOR`、`AC-PROD-PIPELINE` | 隔离工作树交付、停用池零误调、进程树回收与缺证据阻断 |
| P3 持久协作 | 跨协调者 epoch 围栏、Win32 NTFS WAL 恢复、冷恢复单次校验复用与多池并行 DAG | `AC-PROD-RESUME`、`AC-PROD-MULTIPOOL-DAG` | 崩溃不重复派发；不相交写集并行零越界；断续开发可恢复 |
| P4 插件与通用协同协议 | 声明式 `team.yaml`、常驻定时触发守护器、完整第三方适配器插件 SDK、离线评测与[长程“回头看”完整度治理](design/governance/long-horizon-lookback.md)（未实现草案） | 待后续切片（`planned`） | 两类不同项目使用同一通用模板；握手、评审、域级回看与发布版本可追溯 |
| P5 经验知识闭环与受控优化 | 项目内 `knowledge/` 经验沉淀与检索注入、冻结评测集对照、有预算试用、激活与撤回 | 待后续切片（`planned`） | 无实证改善不晋级；不扩大权限 |
