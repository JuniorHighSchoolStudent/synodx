# 实施路线

这是产品切片路线，不是已批准的逐步实施计划。完整产品合同与子域细则见 [产品设计总纲](design.md)。

## 当前交付

- **当前主线基线（`v0.1.0` 公开发布基线）**：代码树涵盖六层 **805** 个 `synodx/*.py` 模块与 **32** 个统一 CLI 子命令。完整公开变更由 [CHANGELOG.md](../CHANGELOG.md) 维护，派生实时状态由 `python -m synodx docs hook run / sync-status` 投影至 `.git/synodx/derived-status/`。
- **近期主线交付**：
  - **父方案与工作包分层**。父方案固定目标与模块权限。每轮由 Scheduler 校验精确写集和授权版本，越界只请求相应范围的授权。已接通任务面板、受管波次派发前的冷却复核、提交后回执验证。宿主接力按协议回执和实际桌面交互分别验收。
  - **四级风险分级审监、零付费小包加速与多 WP 并行波次工作树集成（Track A + Track B + FAST-1/2）**：
    - 落地 `routine` / `milestone` / `major` + 终态 `lookback` 四级分级审监与 `stall_evaluation` 停滞熔断、`.githooks/pre-commit` 精确暂存快照增量验证（`verify --changed --staged`）、可选 0 付费额度常规小包快车道（`routine_plan_review_mode` / `routine_code_review_mode: "advisory_only"`）及 `prevent_routine_s1_spillover` 防静默溢出烧 S1 额度；
    - 落地 Layer 4 `wave_worktree_integrator.py` 原子多 WP 并行工作树集成、CLI `dispatch --wave-manifest`、项目级受信任 `approved_verifiers` / `verifier_id` 白名单与第 24 个 `stdio` MCP 工具 `coop_dispatch_wave`（强制拒收原始 `verify_cmd` 并严格映射 MCP `isError`）。
  - **已导入项目默认两轮异族方案双审、五大外部先验对标与多 Desktop 前端 Plan 钩子闭环**：`onboard` 默认启用 `require_plan_review: true` 与 `plan_cross_review_mode: "always"`，新增两轮自动双审引擎（`coop_review_plan`、`plan-review run`、控制台 `POST /api/v1/plan-reviews/run`），强制核验社区 + OpenAI/Google/Anthropic/DeepSeek 先验对标、跑满 R1 盲审 + R2 交叉互评并打通 `wp_delegation` 回执门禁与三端 Desktop 前端 Plan 钩子（`desktop-hook` / `host-sync`）。
  - **零侵入运行态生命周期、会话防冲突预检与显式握手收口**：打通四维活动会话与写锁预检（`desktop-session-preflight/1`、`coop_session_preflight`、`synodx session desktop-* / handshake-*`，强制 `archived=False` + `RUN_STATE_IDLE` 与活跃 `native_session_id` 唯一绑定）、`.git/synodx/` 零侵入扫描与账本/锁 inode 保护、OS 租约与基线核验的孤儿 `synodx-ephemeral-wt-*` 回收、带永久墓碑索引的传递闭包双账本归档（`gc compact-ledgers`）及收件箱/Dashboard `multi_agent_collaboration` 实时投影。
  - **多 Agent Desktop × Trellis × MCP 显式握手、桌面接力与文档防漂移门禁**：落地 `.git/synodx/handshakes/` 握手账本与零 Token 事件等待流（`role-handshake/1`、`handshake-event/1`）、桌面会话熔断与两阶段续接包（`desktop-session-relay-packet/1`）、只读 Trellis 进度投影、`stdio` MCP 18 工具协同面（`coop_session_{register,rotate,preflight}`、`coop_trellis_status`、`coop_handshake_{offer,inbox,transition,wait}`）与 `arch_doc_sync_auditor.py` 防漂移门禁。
  - **欠费熔断退出、充值免指纹重发现与自举开发闭环**：补齐 HTTP `402` 及余额/信用耗尽分类、运行时写回 `quota_exhausted=True`、`quota_half_open_cooldown_sec`（默认 `3600s`）免指纹单飞半开重探与多入口单调水位解锁；并落地 `project-status [--sync]`、`dispatch --working-tree-audit`、`dispatch --ephemeral-worktree` 与 MCP 编排工具。
  - **调度器 v2 Phase 3 与 HarnessTax（`arXiv:2612.05657`）实证先验优化**：HRRN 连续单调老化与 Hub 跨项目公平欠额补偿、业务 DAG 的 HEFT 关键路径优先波次调度、源池 Gradient2 延迟梯度拥塞退避与跨进程快照、在线校准平滑正值 UCB 与审监超时退避联动、缓存 `0.10×` 折算与同模型跨源池 `paired_harness_tax_ratio`，以及 24 MiB 请求字节逃生阀/锯齿压缩预警、验证交接头尾截断与只读审监 `stop_refusal` 故障转移。
  - **调度器 v2 Phase 2 与产品内建切片收口自动化**：补齐 Layer 2 分层贝叶斯时间衰减/确定性 UCB 在线闭环校准（`online-calibration/1`）及可选分配器接线、全量候选快照重放与容忍带校准（`full-candidate-replay/1`、`tolerance-band-calibration/1`）、配置中心前置影响分析（`config-impact-analysis/1`）、本地 `pricing-catalog/1` 配置透传与成本补全，以及 `docs hook install --post-commit/--all` 和原子化 `docs refresh-bindings` / `docs closeout`。
  - **Remote Control Protocol v1 最小增量与提交 CI 回归体系**：补齐 `GET /api/v1/mobile/feed`（`synodx-mobile-feed/1`）、`EventCursorBuffer` 四类关键事件白名单脱敏 `notify_summary`、`public_tunnel_manager` 私有 Tailnet HTTPS 通道 `tailscale_serve`，并升级六层子包递归增量测试与 `.github/workflows/ci.yml` 分层提交回归。
  - **`task_id` 粒度全调用成本与严格最低成本**：`dispatch --task-id/--stage-id` 与 `--wave-manifest`（顶层/WP 级透传，默认记录每个工作包用量）及 MCP `coop_dispatch_wave`/`coop_review_working_tree`、`plan-review` 统一归并到 `task_id`；`analytics --report --task-id` 汇总，倍率 `0.0` 非供应商零收费、未知保持 `unknown`；严格最低成本配 `cost_tolerance_ratio=0.0`、`advisory_paid_cost_cap_ratio=0.0` 与显式零倍率池。
  - **调度探测生命周期加固与 HarnessTax / Pareto Phase 1**：统一硬故障与每源隔离前置门禁、`stop_refusal` 免标 `stale`、跨进程单飞半开恢复、Layer 2 Pareto/HarnessTax/影子回放与 `analytics` CLI、默认关闭常规 `ADVISORY-1` 扇出及只读清晰度诊断。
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
| 内容评审·L1/L2 | L1 一名异族 S2 轻审；L2 一名异族 S2 深审 | 可配仅 S2 或零倍率；只允许免费时未知费用不合格 |
| 内容评审·L3 | 最终快照 Lookback 加异族 S1 双轮 | 未达标即停并提交一次裁决；历史签收不代替本审 |
| 执行过程调度监督 | 确定性规则（零模型）→ S3 轻量 → S2 深度 | 不占内容评审票；S3/S2 自动分级按批次验收（`planned`），缺席不得报已监督 |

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
