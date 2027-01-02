# Changelog

> 本文件遵循 Keep a Changelog 1.1.0，记录 SynodX 公开发行后的能力与影响变更摘要。

## [Unreleased]

- Lookback 第五轴按任务复验既有审核回执，支持关联工作树与不改变审核内容的合入，保留对范围内变化和证据缺失的阻断。

### Added

- 确定性架构守护、真实入口 L1 Replay Seam、Trace 回放分析与缓存友好上下文编译（`AC-PROD-TRACE-REPLAY-ARCH-GUARD`）：新增 L1 统一回放边界（`replay_seam.py`、`replay_seam_handles.py`、`context_propagation.py` 迁移全仓 11 处回放可达线程池、`external_io_registry.py` 登记全仓外部 I/O 出口）、L3 按 `run_id` 只追加主存储（`store_trace_events.py`）与三态取证封存（`store_replay_bundles.py`）、L2 `trace-event/1` 22 字段信封与四段缓存友好上下文编译器（`context_compiler.py`、`compiled-context/1`）、22 项四态架构不变量（`INV-01..22`）、免疫随机 UUID 漂移与并行乱序的两阶段 Diff 引擎（`trace_diff_engine.py`）、三套分母 Fleet 归因（`trace_fleet_analyzer.py`）、L4 真入口 12 条 Golden 矩阵（`G-01..12`，打包内置至 Wheel）及 `G-08-OS`/`G-09-OS` 独立 OS 集成测试、`analytics --trace-audit/--trace-diff/--trace-fleet` CLI 子模式，以及纳入 `docs audit`/`verify`/CI 的三层架构更新强同步门禁（`trace_guard_coverage_gate.py`）。
- 能力池静态稳定、成本最小调度与确定性 Trace 功能级 Dry-Run 守护（`AC-PROD-TRACE-FUNCTIONAL-DRY-RUN-GUARD`）：升级 `FINGERPRINT_VERSION=2` 剥离 `acp-exec` 运维调优参数与展示建议键并支持安全边界未变的 `v1` 证据兼容续期及单调 `record_revision` CAS；纯审监探测排除写通道与低档模型并按零倍率（`0.0`）与最低 `credit_multiplier` 优先探测，贯通 `plan-review` 与 `--working-tree-audit` 的欠额/容忍带及 `audit_verdict`/`cost_balance_mode` 遥测，新增三态只读工作区漂移归因（对 `unattributable_drift` 改记有界 `probe_failed` 冷却）与双层 `project-status`；落地双模式零模型状态机回放（`no_subprocess_isolated_fs` 零子进程含崩溃代次冷加载围栏与 `hermetic_local_git` 密封本地 Git）、双轨评分器、5 条内置回归基线与只读脱敏固化器（`lookback --trace-fixtures-dir` / `--freeze-trace-fixture`）。
- 历史会话只读反事实 Dry-Run、阶段预算运行时钩子与方案账本紧凑归档：新增 `analytics --session-dry-run`（`historical-session-dry-run/1`）零模型调用量化 Desktop Hook 误触发降幅、连审会话、`supersedes` 深度与源池就绪度；新增 `stage_budget_runtime_hook.py` 与 `rolling_feature_storage.py` 打通 `task_id` 寻址文件锁进度存储、方案双审与波次执行阶段预算原子预留/结算、`PersistentEventCursorStream` 锁失败 fail-closed 跨源事件汇聚，以及 `plan_ledger_compactor.py` 超龄 `superseded` 方案紧凑归档（`compacted-plan-reviews-archive.json`）。
- 状态管理架构对齐闭环：扩充 `feature-lifecycle/1` 支持多版本方案演进绑定（`plan_history`）、跨端 `delegate/revoke` 单调 `lease_epoch` 换代、`complete_acceptance/fail/cancel` 终态及 `COMMAND_RETENTION=256` 有界幂等保留，并通过 `plan_owner_task_id` 解耦稳定 `task_id` 与演进 `plan_id`、打通项目级与单任务级统一暂停门禁；新增跨进程持久事件游标流 `PersistentEventCursorStream`（`<runtime_dir>/event-stream/`）与持久阶段预算预留/结算台账 `store_stage_budget_ledger.py`（`stage-budget-ledger/1`，区分 `not_started` 技术重试与内容修订额度）；补齐 `Turn` 重启三态对账（`requeued_not_started / backfilled_applied / isolated_unknown_inflight` + 分支排队自动暂停）、同 `task_id` 跨 `plan_id` 停滞轮次连续累计与绑定 SHA/定量额度的 `owner_stall_resumes`（`added_rounds` / `added_cost_usd`），以及 `.git/synodx/mobile_sync` GC 细粒度对象围栏、`PROCESSED_INTENTS_CAP=256` 与协作账本超龄 `intents/messages` 及孤儿工作树派生投影紧凑清理。
- L1/L2 分级审核策略扩展：`routine_package_review_policy` 新增 `l1_tier_policy` / `l2_tier_policy`（`free_s1_first | s2_only | free_s1_only | legacy`）与 `l1_allow_paid` / `l2_allow_paid`，在 `dual_s1_or_mixed`（含 `strict_hold`）下支持单席优先调度零倍率异族 S1、其次 S2 并阻断付费 S1 溢出，仅允许免费时将未知费用判为不合格。
- 大任务 `task_id` 全生命周期继承与逐次调用消耗报表：`plan-review`（`--task-id` / `coop_review_plan`）将显式 `task_id` 持久化至冻结方案与 `plan-approval-receipt/1`，跨 `supersedes`、`resume`、滚动 `--plan-draft`、`FeatureWaveBarrier`、波次派发、工作区审核、过程监督与移动端回合自动继承（冲突报 `plan_task_id_mismatch`）；`analytics --report` 新增按 `task_id` 分组的「逐次调用与消耗明细」表并分列项目计量倍率与四态美元成本，`analytics` 文本摘要新增 `By Task (task_id)`。
- 统计合同补充 `task_id` 粒度：`dispatch-telemetry-record/1` 可选 `task_id`、`stage_id`、`tier`；`by_task` 按 `explicit` 与 `unattributed` 聚合，去重后报告覆盖率和定价目录摘要。
- MCP 常驻接入支持跨会话发布和回滚。新请求使用已激活的代码，旧请求保留原快照。工作进程退出后，客户端可核对账本再决定如何恢复。

### Changed

- 全面重绘 7 张系统架构图（`docs/diagrams/00..06.svg`）与 `docs/diagrams/index.html` 图集（补齐 `<title>`/`role="img"`/图例、消除悬空断线与泳道时序矛盾、将八条不变量与五阶自举重构为真实连接拓扑），并精简对齐 `README.md`、`docs/design.md`、`docs/roadmap.md` 及全部审监/选路/配置/统计子合同。
- 路线图写入工作台 P0–P4 与 18 个工作包依赖，并标明已运行的 `dual_s1_or_mixed` 试点只覆盖正式评审到两包验证。README 示例改为该模式加严格最低成本预览/写入，以及 `analytics --report --task-id`。

### Fixed

- 根治底层调度忽略用户配置的多项根因：修复持久化能力矩阵旧 `credit_multiplier` 覆盖实时 `model_credit_multipliers` 配置及调用方漏传 `include_credit_metadata`/`include_quota_origin` 的缺陷；修复 `dispatch_cmd_attempt_finish.py` 以 base 指纹覆盖 `work` 模式能力证据；移除 `dispatch_wave_supervision.py` 非法选择策略键并补齐 `online_calibration_policy`、`prior_exec/audit_deficits`、`advisory_seats_enabled=false` 与 `max_credit_multiplier` 全链路透传；在 P1 分配器中对称落地纯审监 `free_first_weighted` 免费桶优先与 `ranking_preference` 排序，并在 `mobile_executor_selection.py` 强制执行 `model_cooldowns`、`audit_role_min_tiers` 与 `cost_first` 排序。
- 修复单测临时目录 `discovered-models.json` 触发全局共享能力矩阵写入导致 `p-*`/`pool-0..2` 测试源池污染 `~/.synodx/capability-evidence.json` 的隔离缺陷；修复 `summarize_dispatch_analytics` 在构建 `by_task` 前未先执行本地 `pricing-catalog/1` 定价富化及 Markdown 报告汇总表重复输出「成本未知调用」行的问题。

- 根治无休止审核循环与任务后 worktree/运行态滞留：收敛 Desktop Hook 停审与执行路由、保留项目显式 on_disagreement、补齐 plan_review_stall 连续未收敛熔断、修复未指定 --review-scope 缺省 major 短路；新增 L3 单任务资源状态表（store_task_resources.py）与 L5 状态表驱动回收（worktree_reclaim.py、gc register-worktree/reclaim-task/prune-worktrees）、统一临时/波次沙箱前缀与 Windows 重试删除、接入 docs closeout 非致命收尾钩子并过滤过期 session-chains 告警。
- 修复波次派发（`dispatch_wave_manifest.py`）硬编码 `no_record_usage=True` 静默丢弃工作包执行遥测与配额记录的缺陷，补齐 `dispatch --task-id/--stage-id`、`--wave-manifest`、`coop_dispatch_wave`、`coop_review_working_tree` 与 `plan-review` R1/R2 的 `task_id` 全链路透传；同步修复 `dispatch_wave_supervision.py` 在 `allow_paid=False` 时误拦截 `0.0` 免费只读监督席的问题。
- 同步全量受管设计文档、路线图与 README 对齐统一任务工作台与分阶段调度架构：明确 L0–L3 分级审核预设、纯评审席 dual_s1_or_mixed、执行过程监督（零模型规则→S3→S2）与零容忍最低成本配置组合边界。
- 普通包先本地检查，阶段审核支持完整差异与摘要清单。核心退回按变化文件复核并保留原席位要求。

- 受控项目按阶段合并已验证的小包，工作树候选复用可核验的审核结果。普通 S2 审核排除免费 S1，符合条件的文档改动在本地验证。

- 统一识别各源池的额度耗尽证据，回执保留上游错误码和脱敏摘要。自动分配的只读席位可在确认停止后换池，原席位与失败记录可追溯，恢复需要更新的成功证据。
- 功能测试改用选席结果、并发屏障和进程停止证明。运行超时支持按操作配置，性能预算通过 `python -m tests.performance` 单独验证。
- 父方案支持按模块授权。Scheduler 每轮按验收缺口确定精确写集，模块内新文件可自动继承，删除权限、跨提交范围和整合次数独立校验。旧文件清单保持原有语义。
- 模块模式按工作包保存检查点。Scheduler 依据包的读写集、上游依赖和验收证据决定复用范围，同模块的无关提交不会触发重新派发。

- **已导入项目默认两轮异族方案双审、五大外部先验对标与多 Desktop 前端 Plan 钩子闭环**：`onboard` 默认开启 `require_plan_review: true` 与 `plan_cross_review_mode: "always"`；新增自动两轮异族方案双审编排器（`automated_plan_review_runner.py`、`coop_review_plan` 第 19 个 MCP 工具、`synodx plan-review run` CLI 及控制台 `POST /api/v1/plan-reviews/run` + `PlanReviewLaunchCard` 前端发起面板），默认强制对标社区最新实践与 OpenAI / Google / Anthropic / DeepSeek 最新官方技术文档并跑满 R1 独立盲审 + R2 交叉互评签发 `plan-approval-receipt/1`；在 `coop_handshake_offer(kind="wp_delegation")` 接入方案批准回执 fail-closed 门禁，并提供 `synodx session desktop-hook` / `host-sync` 跨 Antigravity、Codex `@Plan` 与 Claude Code `Plan Mode`（含 `ExitPlanMode` 未双审阻断）统一触发方案双审。
- 新增事件驱动零 LLM Token 握手通知确认流（`handshake-event/1`、`coop_handshake_wait` 第 18 个 MCP 工具与 `synodx session handshake-wait` CLI，支持截止时间受限加锁、2000 条原子截断与 `cursor_gap` 权威账本对账）替代跨会话定时器轮询；并收口 `viewer` 严格白名单脱敏、协作账本损坏 `collab_ledger_alert`/`degraded` 显式告警、GC 归档尝试级 `.tmp.tar` 全生命周期回收与 `ephemeral-worktree` 双 `.lock` 后缀修复。
- **六层物理分包重构与全仓 `> 400` 行源码文件清零**：消除 `synodx/*.py` 平铺布局（顶层仅保留 `__init__.py`、`__main__.py` 与 `dashboard_static/`），将全部源码按六层单向架构物理归位至 `synodx/runtime/`、`synodx/policy/`、`synodx/storage/`、`synodx/orchestration/`、`synodx/telemetry/`、`synodx/interfaces/` 及 35 个领域子包；引入 `synodx/runtime/facade_bridge.py` 透明门面桥接，分批拆解全部 80 个历史超限文件（9 个 `> 800` 行上帝文件与 71 个 `401–775` 行历史文件）为严格无环且 `<= 400` 行的子模块，彻底清零 `LEGACY_LINE_CAPS` 白名单（全仓 707 个 Python 模块无一超过 400 行、无函数超过 100 行），并升级 `arch_layer_catalog.py` / `legacy_upward_edges.py` / `code_size_and_bloat_gate.py` 门禁。

### Removed

- 下线 19 个旧版 Python 内联 HTML/CSS/JS UI 模块（`dashboard_*_ui.py`、`dashboard_shell_styles.py` 等约 1.87 万行）及 `/legacy` 路由，统一由预构建至 `synodx/dashboard_static/` 的 React 19 + Vite 6 SPA 承载控制台与扫码自动配对。

### Added

- 受管波次可在启动前复核冷却并进行一次受限重选。回头看新增 `--audit-receipt`，可从正式审核回执核对首次集成提交与当前文件。

- 工作台支持创建阶段任务、绑定父方案、读取增量事件、暂停、恢复及申请验收。重连时可通过任务标识重新读取进度。

- 支持已批准目标的滚动规划。Scheduler 按项目验收结果拆分当前批次，记录每轮实际成果，复用隔离执行、独立审核和有界修复。

- **四级风险分级审监与零付费小包加速闭环（Track A + FAST-1 / FAST-2）**：
  - 落地 4 级风险分级策略（`routine` / `milestone` / `major` + 终态 `lookback`），支持常规小包 `1R` 单审（`min_formal_seats=1`）、`on_disagreement` 跳过冗余 R2、`allow_working_tree_metric_sync_exemption` 纯指标同步豁免及 `stall_evaluation` 停滞熔断；
  - 落地 `verify --changed --staged` 精确暂存索引快照验证、常规小包 `cost_first` 优先选路、可选 0 付费额度方案与代码快车道（`routine_plan_review_mode: "advisory_only"`、`routine_code_review_mode: "advisory_only"`）及 `prevent_routine_s1_spillover` 防 `tier_s2` 静默溢出消耗 `tier_s1` 付费额度（受保护路径与核心门禁保持 fail-closed 强制正式审监）。
- **多 WP 隔离工作树并行波次派发与受信任验证器闭环（Track B）**：
  - 新增 Layer 4 `wave_worktree_integrator.py` 原子多 WP 并行集成器（两阶段验证全部通过后按冻结基线与 CAS 一次性合入，任一 WP 失败或冲突全波次零写入回滚）；
  - 新增 CLI `synodx dispatch --wave-manifest`（`wave-dispatch-manifest/1`、`--wave-dry-run`、持久租约隔离与 `head_commit` 锚定）、项目级受信任验证器白名单 `approved_verifiers` / `verifier_id` 与第 24 个 `stdio` MCP 工具 `coop_dispatch_wave`（强制 `require_approved_verifier=True` 拒收原始 `verify_cmd` 并将失败回执映射为 MCP `isError=true`）。
- **桌面会话四维防冲突续接与 `.git/synodx` 零侵入状态生命周期统一收口**：新增 `desktop_session_preflight.py` / `coop_session_preflight`（第 17 个 MCP 工具）与 `synodx session desktop-{preflight,register,rotate}`、`handshake-{offer,inbox,transition}` CLI 对等入口，在拉起未归档新对话前按单向锁序核验活动会话、握手占锁、存活 `(owner_pid, create_time_ns)` 进程与宿主并发运行态，内嵌 `launch_contract` 强制共享工作树以空闲态安全续接并阻断活跃 `native_session_id` 重复抢绑；
  同步新增 `runtime_root_layout.py` 双布局 GC 扫描/执行（兼容 `coordination/.runtime` 并保护 `.git/synodx` 全部账本与 `*.lock` inode）、`ephemeral_worktree_lease.py` 沙箱 OS 租约与基线清单（`gc prune-ephemeral` 防误删未回写改动）、`ledger_retention_compactor.py` 双账本不动点紧凑归档（`gc compact-ledgers` 保留永久墓碑与幂等重放），并将桌面会话与握手单零副作用接入 `session_lifecycle_projector`、`inbox show`、`/api/v1/inbox` 与控制台 `multi_agent_collaboration` 实时投影。
- **产品自举开发（Dogfooding）能力闭环**：为 `project-status` 新增零参数实时自举就绪度与源池/配额/冷却自检模式（支持 `--sync` 自动初始化能力矩阵）；为 `dispatch` 新增 `--working-tree` / `--working-tree-audit`（按 `HEAD + write_set` 内容摘要生成确定性快照锚点，支持在未提交工作区上一键调度多席异族源池审监并校验零漂移）与 `--ephemeral-worktree`（在脏工作区上自动构建隔离 Git Worktree 覆盖沙箱并在验证通过后按 `write_set` + CAS 原子回流补丁）；在 `mcp_stdio_server.py` 扩展 `coop_self_host_status`、`coop_review_working_tree` 与 `coop_verify_changed` 三个编排工具，并沉淀仓内自举技能 `.agents/skills/synodx-dogfood/SKILL.md` 与 `AGENTS.md` 自举优先规范。
- **欠费熔断退出与充值后免指纹变更重新发现闭环**：在 `evidence_invalidation.py` 与 `capability_evidence_policy.py` 扩展标准欠费/配额信号（HTTP `402`、信用/余额不足、账单硬上限等）与 `is_quota_or_billing_fault_reason` / `detect_quota_or_billing_fault` 单一分类器（瞬态 `429` 容量退避豁免硬欠费判定）；在 `mobile_task_executor.py` 打通运行时欠费自动写入项目能力矩阵 `quota_exhausted=True` 并支持审监波次确认停止后跨池切换；新增 `quota_half_open_cooldown_sec`（默认 `3600s`）支持云端充值或账期重置后无需本地 `executor_fingerprint` 变更的跨进程单飞半开重探，并在探针、`--refresh-stale`、`--sync-matrix` 与控制台 `POST /api/v1/discover/scan` 成功后按单调水位原子解锁 `quota_exhausted=False`。
- **调度器 v2 Phase 3 算法升级与 HarnessTax（`arXiv:2612.05657`）先验优化**：升级 `scheduler_priority_queue.py` 与 `UnifiedSchedulerHub` 为 HRRN 优先级加权连续单调老化（`max_aging_boost=2`）与跨项目公平欠额补偿；升级 `BusinessDagOrchestrator` 为 HEFT 向上秩关键路径优先波次调度；为 `AdaptivePoolConcurrencyTracker` 引入 Gradient2 非对称 EWMA 延迟梯度主动降载、`record_timeout` 与跨进程状态快照；修复 `_apply_online_calibration` 零成本自由臂评分/UCB 坍缩并纳入正式审监席超时退避；在 `pareto_harness_tax.py` 补齐缓存读取 `0.10×` 有效输入折算与同模型跨池配对 `paired_harness_tax_ratio`；并在 `session_rotation_policy.py`、`escalation_handoff.py` 与只读审监故障转移中落地 24 MiB 请求字节逃生阀、过早压缩锯齿预警、验证输出 `25%/75%` 头尾截断及 `stop_refusal` 瞬态重选。
- **调度器 v2 Phase 2 与切片收口自动化**：落地 Layer 2 分层贝叶斯/UCB 在线闭环校准（`online_calibration_policy.py`）及可选分配器接入、全量候选快照重放与容忍带校准（`full_candidate_replay.py`，CLI `analytics --full-replay/--calibrate`）、配置中心前置影响分析（`config_impact_analysis.py`，`/api/v1/config/preview` 与 `config preview --impact`）、分层配置 `pricing_catalog_path` 与本地 `pricing-catalog/1` 成本补全（含示例 `examples/pricing-catalog.example.json`），以及 `post-commit` 投影钩子（`docs hook install --post-commit/--all`）与原子化 `docs refresh-bindings` / `docs closeout` 命令。
- 建立本地增量测试与分层提交 CI 回归体系：升级 `synodx/verification.py` 与新增 `synodx/interfaces/verify_change_routing.py` 实现递归六层子包 AST 影响域与变更域快车道（`docs_only` / `frontend_incremental` / `changed` / `full_fallback`），沉淀受治规范合同 `docs/design/governance/testing-and-ci.md`，新增可启用 `.githooks/pre-commit` 与 `.githooks/pre-push`，并以 `.github/workflows/ci.yml`（Actions v7）落地 PR/分支增量验证、前端构建同步、wheel/sdist 洁净度审计、`playwright-e2e` 与 `main` 全量跨平台回归。
- 补齐面向 `synodx-remote` 的 Remote Control Protocol v1 三项最小增量：`GET /api/v1/mobile/feed`（`synodx-mobile-feed/1`，复用 `authorize_read`、`allowed_project_ids` 与 `viewer` 白名单脱敏）、`EventCursorBuffer` 四类关键事件白名单脱敏 `notify_summary`，以及 `public_tunnel_manager` 私有 Tailnet HTTPS 通道 `tailscale_serve`。

### Fixed

- 对齐 L1/L2 审监最低成本选路与过程监督费用检测：阶段合包 (milestone) 与 S3/S2 监督选席统一启用 cost_first，修复审监真实档位计费硬编码 tier_s1，补齐遥测 cost_balance_mode 落盘与确定性 free_skipped_unexplained 费用疑点判定。

## [0.1.0] - 2026-12-27

### Added

- **SynodX 首个公开发布基线**（零第三方 Python 运行依赖 `dependencies = []`，采用 `MITNC-1.1` `LicenseRef-MITNC-1.1` 许可证）：
  - **六层单向依赖内核**：覆盖 `RuntimeAdapter` 客观能力发现与 ACP v1 stdio 桥接、`Scheduler` 多源异族仲裁/按池门禁/级联免费优先与 Pareto/HarnessTax 分析、跨进程 `epoch` 租约与 Win32 NTFS WAL 崩溃恢复、波次并行 DAG 与单实例多项目枢纽、无头防挂起看门狗与进程树停止证明，以及受治文档生命周期自举审计。
  - **31 个统一 CLI 子命令**：涵盖 `discover`、`allocate`、`pool-gate`、`dispatch`、`audit-wave`、`plan-review`、`acp-exec`、`patch-apply-exec`、`analytics`、`docs`、`project-status`、`watched-exec`、`gc`、`verify`、`config`、`onboard`、`import-sources`、`session`、`inbox`、`dashboard`、`mcp`、`pair`、`voice`、`relay` 与隔离协作样例命令族。
  - **离线零 CDN 实时控制台与移动端协议**：随包分发预构建 React 19 + Vite 6 + Tailwind v4 SPA（`GET /` 与 `/legacy` 双轨）、5 面板 Control Center、Chrome Tracing 多轨任务级时间线、扫码配对 RBAC（`viewer`/`operator`/`owner`）、三层本地优先语音口述、可选零知识盲中继与标准 `stdio` MCP 服务。
  - **仓内声明式文档治理配置**：通过 `.synodx/doc-governance-policy.json` 与 `.synodx/doc-code-bindings.json` 提供可选软插件 `builtin.doc_governance` 的链接锚点、六层架构、代码绑定与防膨胀审计。
