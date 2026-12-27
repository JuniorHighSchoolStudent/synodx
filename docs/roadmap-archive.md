# 实施路线历史切片归档

- **范围**：承接 [实施路线](roadmap.md) 前 36 条已完成历史切片（`AC-P0-REUSE` 至 `AC-PROD-TRACE-SEMANTIC-READABILITY`）。
- **维护责任/权威**：`roadmap_slice_owner`；四项身份字段与顺序保持与 `e450ccdb` 基线一致。
- **状态**：有效。
- **来源**：自 `docs/roadmap.md` 迁出，由双表路线图装载器与 `docs audit` 联合消费。

## 历史切片归档

| `roadmap_item_id` | `work_ref` | `coverage` | `depends_on` | `requirement` |
|---|---|---|---|---|
| `AC-P0-REUSE` | `slice-ac-p0-reuse` | `full_item` | `—` | 固定上游复用裁定、许可证核对、Windows 与调用语义，以及 Store/runner/monitor/adapter 的 owner 边界 |
| `AC-PROD-CONFORMANCE` | `slice-ac-prod-conformance` | `full_item` | `AC-P0-REUSE` | 通用项目设定承接、源池启停门禁、用户模型选择、频度权重、审监能力下限与异族角色分配前置 |
| `AC-P0-REVIEW-INTAKE` | `slice-ac-p0-review-intake` | `full_item` | `AC-P0-REUSE` | 严格收票规则与无效票回归基线 |
| `AC-ONB-INSPECT` | `slice-ac-onb-inspect` | `full_item` | `AC-P0-REUSE` | 跨用户客观环境发现、停用源池前置跳过、结构化语义错误探针拦截、隔离 PATH/shim 解析与项目快照诊断 |
| `AC-PROD-RECORD` | `slice-ac-prod-record` | `full_item` | `AC-P0-REUSE` | Roadmap 绑定、文档锁保护、暂存后继提案及多 Agent/Design/Arch/Roadmap 单源派生投影 |
| `AC-PROD-DOC-LIFECYCLE` | `slice-ac-prod-doc-lifecycle` | `full_item` | `AC-PROD-RECORD` | 六层架构依赖倒置门禁、文档真值/实时指标审计与锁安全三审双监 WAL 受治文档修订生命周期 |
| `AC-PROD-RESUME` | `slice-ac-prod-resume` | `full_item` | `AC-PROD-RECORD` | 跨协调者 epoch/scope 隔离、NTFS WAL 崩溃事务围栏、断点续航对账与冷恢复单次校验复用 |
| `AC-PROD-MONITOR` | `slice-ac-prod-monitor` | `full_item` | `AC-PROD-RECORD` | 派发前源池门禁硬拦截、stdin EOF 与环境隔离、双计时器活跃检测与进程树清理防挂起看门狗 |
| `AC-PROD-PIPELINE` | `slice-ac-prod-pipeline` | `full_item` | `AC-P0-REVIEW-INTAKE, AC-PROD-RESUME, AC-PROD-MONITOR` | 不相交写集并发认领、按后端资源池管理性启停与 AIMD 并发控制及波次并行 DAG 编排 |
| `AC-PROD-MULTIPOOL-DAG` | `slice-ac-prod-multipool-dag` | `full_item` | `AC-ONB-INSPECT, AC-PROD-MONITOR, AC-PROD-PIPELINE, AC-PROD-DOC-LIFECYCLE` | 多源池启停门禁、AIMD 并发与频度权重均衡、异族三审双监仲裁、受治文档闭环与波次并行 DAG 验收 |
| `AC-PROD-DASHBOARD-ONBOARD-MCP` | `slice-ac-prod-dashboard-onboard-mcp` | `full_item` | `AC-PROD-CONFORMANCE, AC-PROD-DOC-LIFECYCLE` | 标准 pyproject 分发、三层配置中心、外部仓库零侵入挂载、HTTP+SSE 实时控制台与 stdio MCP 服务 |
| `AC-PROD-MOBILE-SYNC-RELAY` | `slice-ac-prod-mobile-sync-relay` | `full_item` | `AC-PROD-DASHBOARD-ONBOARD-MCP` | 扫码设备配对与吊销、增量同屏、待办求助与 draft Lesson、脱敏通知及自托管零知识 E2EE 盲中继 |
| `AC-PROD-MOBILE-QUICK-CONNECT-VOICE` | `slice-ac-prod-mobile-quick-connect-voice` | `full_item` | `AC-PROD-MOBILE-SYNC-RELAY` | Android 一扫即控、30 天持久化 Cookie 长期互联与主动退出吊销，以及三层本地优先语音输入 |
| `AC-PROD-UNIFIED-CONTROL-MODEL-POLICY` | `slice-ac-prod-unified-control-model-policy` | `full_item` | `AC-PROD-MOBILE-QUICK-CONNECT-VOICE` | 多合一统一控制中心与按源池/按角色全量模型选控及三层配置、控制台全量模型过滤 |
| `AC-PROD-PUBLIC-TUNNEL-GATEWAY` | `slice-ac-prod-public-tunnel-gateway` | `full_item` | `AC-PROD-UNIFIED-CONTROL-MODEL-POLICY` | 四模公网 HTTPS 隧道管理、Docker Nginx 子路径反代模板、前端子路径前缀兼容与看板一键外网出码 |
| `AC-PROD-RUNTIME-GC-RESUME` | `slice-ac-prod-runtime-gc-resume` | `full_item` | `AC-PROD-RESUME, AC-PROD-DASHBOARD-ONBOARD-MCP` | 历史状态分层清理与断点续开发同源扫描、密封计划、受控回收、终态自动回收钩子与 Dashboard 快照接入 |
| `AC-PROD-IMPORT-SOURCE-ADAPTER` | `slice-ac-prod-import-source-adapter` | `full_item` | `AC-PROD-DASHBOARD-ONBOARD-MCP` | 只读导入源适配器注册点、零复制会话指针索引、敏感路径排除回执、resume 干跑计划与 import-sources 子命令 |
| `AC-PROD-COORDINATOR-INBOX-FANOUT` | `slice-ac-prod-coordinator-inbox-fanout` | `full_item` | `AC-PROD-IMPORT-SOURCE-ADAPTER` | 跨项目总控扇出提案与幂等受控入队、单一排序收件箱、Turn Island 批准防跨会话转发与 inbox 子命令 |
| `AC-PROD-SESSION-THREAD-MESSAGING` | `slice-ac-prod-session-thread-messaging` | `full_item` | `AC-PROD-COORDINATOR-INBOX-FANOUT` | 锁安全会话线程与消息账本、同会话原生续接与跨执行器溯源、受限跨会话消息总线与 session 子命令 |
| `AC-PROD-SIMPLE-MODE` | `slice-ac-prod-simple-mode` | `full_item` | `AC-PROD-SESSION-THREAD-MESSAGING` | 三层配置 ui_mode、简单模式只读投影与前端外壳，隐藏治理面板但必显安全真值警示且持久化失败回滚 |
| `AC-PROD-MOBILE-SCHEDULER-ROUTING` | `slice-ac-prod-mobile-scheduler-routing` | `full_item` | `AC-PROD-SIMPLE-MODE` | 单 Dashboard 多项目统一调度路由、三层配置、执行器只读体检、手机端选项目与审批前零执行隔离 |
| `AC-PROD-DISTRIBUTED-FANOUT-INTENTS` | `slice-ac-prod-distributed-fanout-intents` | `full_item` | `AC-PROD-MOBILE-SCHEDULER-ROUTING` | 跨进程实例租约与停止证明、会话有界授权、多项目扇出确认、意图消费桥接、能力权重矩阵与派发治理门禁 |
| `AC-PROD-PLAN-CROSS-REVIEW` | `slice-ac-prod-plan-cross-review` | `full_item` | `AC-PROD-DISTRIBUTED-FANOUT-INTENTS` | 方案交叉评审引擎与编码前置门禁：锚点冻结、Blind R1 盲审、R2 质询收敛、不可变批准回执与 plan-review CLI |
| `AC-PROD-FRONTEND-MANAGEMENT` | `slice-ac-prod-frontend-management` | `full_item` | `AC-PROD-PLAN-CROSS-REVIEW` | 前端统一管理、插件式 Chrome Tracing 时间轴、Trellis 规范只读插件、会话生命周期投影、统一调度 UI 与极简布局 |
| `AC-PROD-SEMANTIC-CHECKPOINT-SCHEDULING-CORE` | `slice-ac-prod-semantic-checkpoint-scheduling-core` | `full_item` | `AC-PROD-FRONTEND-MANAGEMENT` | 语义检查点与崩溃安全会话轮换、软优先级队列、复杂度路由、Allocator 漂移归因、Token 成本账本与 Viewer 脱敏 |
| `AC-PROD-SEMANTIC-CHECKPOINT-DASHBOARD-UI` | `slice-ac-prod-semantic-checkpoint-dashboard-ui` | `full_item` | `AC-PROD-SEMANTIC-CHECKPOINT-SCHEDULING-CORE` | Dashboard 插件、会话与 Trace 槽位对接真实成本、配额、检查点、轮换血缘与 Token 归因并保持只读脱敏 |
| `AC-PROD-WP-GATE-AND-POOL-WEIGHTED-DISPATCH` | `slice-ac-prod-wp-gate-and-pool-weighted-dispatch` | `full_item` | `AC-PROD-SEMANTIC-CHECKPOINT-DASHBOARD-UI` | 分层治理策略摘要、探针冷却退避、两阶段首选派发、只读审监受派执行与工作包粒度异族审监门禁 |
| `AC-PROD-COST-PRIOR-CONFIG-UNIFY-REPORT` | `slice-ac-prod-cost-prior-config-unification-report` | `full_item` | `AC-PROD-WP-GATE-AND-POOL-WEIGHTED-DISPATCH` | 公开先验只读冷启动、免费优先与按池权重调度、按池角色允许清单、真实 Token 采集与分层执行成本报告 |
| `AC-PROD-TRELLIS-BOOTSTRAP-EVAL-LOOP` | `slice-ac-prod-trellis-bootstrap-eval-loop` | `full_item` | `AC-PROD-COST-PRIOR-CONFIG-UNIFY-REPORT` | Trellis 非侵入自举规范与派发上下文投影、双轨 L0–L3 自举评估与受控优化闭环及 Dashboard 统一脱敏接入 |
| `AC-PROD-ARCHIVE-COMPRESSION-AND-POST-MERGE-PROJECTION` | `slice-ac-prod-archive-compression-and-post-merge-projection` | `full_item` | `AC-PROD-TRELLIS-BOOTSTRAP-EVAL-LOOP` | 历史请求目录无损确定性归档压缩、worktree 分区实时 SSOT 派生投影与托管 Git post-merge 钩子 |
| `AC-PROD-PASSIVE-LIVENESS-RENEWAL-AND-SMART-REPROBE` | `slice-ac-prod-passive-liveness-renewal-and-smart-reprobe` | `full_item` | `AC-PROD-ARCHIVE-COMPRESSION-AND-POST-MERGE-PROJECTION` | 实调即续期与长默认 TTL、失败/变更驱动智能重探及执行器指纹变更失效机制 |
| `AC-PROD-FRONTEND-CORE-P0-P1-FIXES` | `slice-ac-prod-frontend-core-p0-p1-fixes` | `full_item` | `AC-PROD-ARCHIVE-COMPRESSION-AND-POST-MERGE-PROJECTION` | 共享客户端核心、Dashboard 写操作鉴权与 DTO 修复、CSS 暗色对齐、五项后端 Stage-2 收口及 Playwright E2E |
| `AC-PROD-FRONTEND-IA-SIMPLIFICATION` | `slice-ac-prod-frontend-ia-simplification` | `full_item` | `AC-PROD-FRONTEND-CORE-P0-P1-FIXES` | Dashboard 信息架构极简：单行顶栏、KPI 下沉、四主视图收敛、Archify 外链化、设置去重与全矩阵 E2E |
| `AC-PROD-DASHBOARD-ANALYTICS-CLOSURE` | `slice-ac-prod-dashboard-analytics-closure` | `full_item` | `AC-PROD-FRONTEND-CORE-P0-P1-FIXES` | Dashboard 多维统计与成本报告、公开先验、GC 健康、移动 Turn 遥测、计划评审硬门禁及前端 E2E 闭环 |
| `AC-PROD-TRACE-ANALYTICS-E2E-CLOSURE` | `slice-ac-prod-trace-analytics-e2e-closure` | `full_item` | `AC-PROD-DASHBOARD-ANALYTICS-CLOSURE, AC-PROD-FRONTEND-IA-SIMPLIFICATION` | 任务完成即时统计、Chrome Tracing 多轨瀑布、计划评审前端闭环、Viewer 脱敏与实时 SSE 推送及 Playwright E2E |
| `AC-PROD-TRACE-SEMANTIC-READABILITY` | `slice-ac-prod-trace-semantic-readability` | `full_item` | `AC-PROD-TRACE-ANALYTICS-E2E-CLOSURE` | Trace 时间轴与任务包语义可读性：凭据脱敏、确定性标题提取、后端语义回填、外置标签与双向联动清单 |
