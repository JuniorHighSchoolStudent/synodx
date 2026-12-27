# 实施路线

这是产品切片路线，不是已批准的逐步实施计划。完整产品合同与子域细则见 [产品设计总纲](design.md)。

## 当前交付

- **当前主线基线（`v0.1.0` 公开发布基线）**：代码树涵盖六层 **707** 个 `synodx/*.py` 模块（含子包共 **520** 个受管模块，`38/87/61/145/61/128`）与 **31** 个统一 CLI 子命令。完整公开变更由 [CHANGELOG.md](../CHANGELOG.md) 维护，派生实时状态由 `python -m synodx docs hook run / sync-status` 投影至 `.git/synodx/derived-status/`。
- **近期主线交付**：
  - **Remote Control Protocol v1 最小增量与提交 CI 回归体系**：补齐 `GET /api/v1/mobile/feed`（`synodx-mobile-feed/1`）、`EventCursorBuffer` 四类关键事件白名单脱敏 `notify_summary`、`public_tunnel_manager` 私有 Tailnet HTTPS 通道 `tailscale_serve`，并升级六层子包递归增量测试与 `.github/workflows/ci.yml` 分层提交回归。
  - **调度探测生命周期加固与 HarnessTax / Pareto Phase 1**：统一硬故障与每源隔离前置门禁、`stop_refusal` 免标 `stale`、跨进程单飞半开恢复、Layer 2 Pareto/HarnessTax/影子回放与 `analytics` CLI、默认关闭常规 `ADVISORY-1` 扇出及只读清晰度诊断。
- **后续排期主线**：① 调度器 v2 Phase 2（在线闭环校准、全量候选快照重放、配置中心前置影响分析与本地 `pricing-catalog/1` 启用）；② Stage 2 长程自动检查点、主动会话轮换与前端续传闭环；③ 与独立远程仓 [synodx-remote](https://github.com/JuniorHighSchoolStudent/synodx-remote) 的多宿主机与双向审批演进。
- 前 36 条历史切片 DAG 见 [历史切片归档](roadmap-archive.md)。

## 当前开发团队与多源动态协作约束

以下为持久守护 Scheduler 完整投产前的项目级开发协作策略；产品内核仅提供默认等权与完全可配置的三层策略，本仓开发配置不固化为内置设定或品牌路由，产品化后由 [design §5.1](design.md#51-项目内的协作文件) 的 `team.yaml` 承接。

| 职责槽位 | 声明式源池与模型选择机制 | 职责、能力下限与独立性约束 |
|---|---|---|
| 协调 / 拆包 / 受审集成 | 使用 `BusinessDagOrchestrator`、`DisjointWriteSetClaimManager`、`pool-gate` 与 `docs` 门禁 | 负责拆包、不相交写集认领、无头看门狗派发、门禁验证与受审集成；不参与评审或监督投票 |
| 波次并行实现 / 返修 | 由 `discover` 客观分层证据结合 `pool_gates`、`allowed_model_sources` 与 `pool_usage_weights` 动态选路 | 按不相交写集并行实现、测试与返修；作者 `origin_family` 进入污染集，不得参与本候选任何评审或监督席位 |
| 旗舰跨家族内容评审 | 按项目冻结配置动态分配与全部作者家族两两互不相交的已启用池旗舰 `tier_s1` 会话 | 审计架构/SOLID/SSOT、契约符合性与测试边界；强制 `tier_s1` 能力下限，禁止弱模型担任评审席 |
| 旗舰跨家族独立监督 | 按项目冻结配置分配与作者及评审家族均互不相交的已启用池旗舰 `tier_s1` 会话 | 核对唯一写入、锁边界、漏验、提前宣称合入或发布及缺失原件；强制 `tier_s1` 能力下限，禁止弱模型担任监督席 |

- **源池门禁与权重分离**：`pool_gates`、`enforce_pool_gates`、`default_pool_enabled`、`pool_usage_weights`、`allowed_model_sources` 与 `audit_role_min_tiers` 统一置于用户可配策略层，贯穿探测、分配、并发追踪、执行与仲裁收票。
- **按池自适应并发**：各已启用 `backend_pool_id` 独立维护 AIMD 配额；停用池在全链路拦截，切换 `enabled: true` 即可零代码改动恢复。

## 当前产品切片：隔离纵向样例与核心治理组件

当前活跃焦点为 `AC-PROD-ROADMAP-CHANGELOG-GOVERNANCE`：维护路线图活跃/归档双表联合 DAG、Keep a Changelog 变更日志与文档防膨胀机械门禁。已完成的 36 条历史切片见 [历史切片归档](roadmap-archive.md)，按日期变更摘要见 [CHANGELOG.md](../CHANGELOG.md)。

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
| P4 插件与通用流程设计 | 多角色推荐与多方评审、完整通用适配器插件、离线评测与[长程“回头看”完整度治理](design/governance/long-horizon-lookback.md)（未实现草案） | 待后续切片 | 两类不同项目使用同一通用模板；评审、域级回看与发布版本可追溯 |
| P5 可选受控优化 | 有预算的试用、效果对照、激活与撤回 | 待后续切片 | 无实证改善不晋级；不扩大权限 |
