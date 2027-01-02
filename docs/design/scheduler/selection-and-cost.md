# 候选选路、成本优先与按池权重均衡合同

- **范围**：定义跨用户客观能力驱动的零品牌硬编码选路、公开先验冷启动、`cost_balance_mode`、完整拓扑有效成本、三模成本容忍带、按角色域时间衰减欠额均衡、分账幂等口径、项目能力权重矩阵 SSOT、Phase 1 离线只读观测（Pareto/HarnessTax/影子回放）与 Phase 2 在线闭环校准、全量候选快照重放、配置中心前置影响分析及本地 `pricing-catalog/1` 启用。
- **维护责任 / 权威**：从属 [docs/design.md](../../design.md#7-调度与恢复合同) 与 [AGENTS.md](../../../AGENTS.md)，由调度策略层维护者更新。
- **状态**：有效（零品牌动态选路、完整拓扑最小成本、三模容忍带、付费顾问上限、逐席欠额、分账统一、离线观测与在线校准均已实现）。
- **来源**：`synodx/policy/allocator/capability_discovery_allocator.py`、`synodx/policy/routing/cost_quota_policy.py`、`synodx/policy/routing/user_selection_policy.py`、`synodx/storage/ledgers/store_project_capability_matrix.py`、`synodx/policy/routing/pareto_harness_tax.py`、`synodx/policy/routing/online_calibration_policy.py`、`synodx/policy/routing/full_candidate_replay.py`、`synodx/policy/config/config_impact_analysis.py`。

## 1. 动态选路、能力矩阵与四态成本基线（`implemented`）

- **零品牌硬编码动态选路**：执行席（`EXEC-E1/E2/E3`）、内容评审席（`REVIEW-*`）、独立监督席（`SUP-*`）与 0 票权顾问席（`ADVISORY-*`）均基于客观能力证据快照、用户策略（`pool_gates`、`pool_allowed_roles`、`audit_role_min_tiers`、`pool_usage_weights`、`pool_model_controls`）、`origin_family` 两两互不相交与按池配额动态分配。
- **对称 3+3 能力等级与一代无损迁移（`tier_taxonomy_version: 2`）**：Layer 1 `capability_evidence_tiers.py` 统一定义对称全序 `tier_s1 > tier_s2 > tier_s3`（对齐 `tier_e1 > tier_e2 > tier_e3`）；未声明版本的历史缓存、发现目录、公开先验与外部补丁均在首次解包处保守按 v1 一次性无损迁移（`tier_s -> tier_s2`、`tier_s2 -> tier_s3`，零隐式提权）并打标 `2`，下游不再二次降档。
- **任务复杂度与免费优先**：基于纯 `task_prompt` 分类复杂度并结合 `cascade_routing_policy`（见 [cascade-free-first-routing.md](cascade-free-first-routing.md)）在适格场景保留免费 `EXEC-E3` 起跑；单候选角色交集不满足时在 `selection_diagnostics` 如实透出 `tier_mismatch`。
- **按池频度权重与能力矩阵**：`project-capability-matrix/1`（`.git/synodx/project-capability-matrix.json`）持久化项目能力、权重、首选模型、`exec`/`audit`/`turn`/`total` 分角色累计计数、`audit_reservations` 预分配计数、有界 `applied_attempt_ids` 幂等集、按角色域欠额 `pool_deficits.exec` 与 `pool_deficits.audit`（每池 `{deficit, updated_at}`）及作用域冷却记录；
  - `audit_reservations` 逐池占位由 `audit_reservation_entries` 显式条目维护（默认 TTL `900s`，见 `_AUDIT_RESERVATION_TTL_SEC`；支持显式 `ttl_sec`，如 `1800s`）：读路径无锁按 TTL 过期过滤且不回写文件字节/mtime，legacy 整数条目按 `updated_at + ttl` 保守迁移，损坏条目 fail-closed 保留可见，不引入阻塞锁；
  - 无持久化欠额时兼容旧归一化压力 `(prior_p + c_p) / w_p`，并与公开先验（`public_prior_path`）及 `cost_balance_mode`（`cost_first` / `free_first_weighted` / `weighted_then_cost`）协同排序。
- **偏好解析与分池定价**：工作包、阶段、任务、项目按自具体到一般解析自动、偏好或严格指定，且不突破硬约束。完整按层工作台仍分批落地（目标态）；现行显式绑定与池门禁不得被更一般层放宽。目录按 `池:模型` 优先于裸模型名，不同池同名模型分别定价。同家族不同池不算异族。倍率 `0.0` 的口径见本节工程防线。
- **四态成本（`pricing-catalog/1`）**：`cost_quota_policy.py` 输出 `pricing_table`/`public_prior_pricing`、`free_tier_policy`、`total_tokens_unsplit`、`unknown`。未知费用保持 `unknown`。只允许免费时，`unknown` 不合格。`cost_balance_mode` 优先于旧 `ranking_preference`。本地目录由 `pricing_catalog_path` 指向，摘要见 `pricing_catalog_digest`。
- **L2 兼容门面**：成本、选路与分配器仍由既有门面保持符号身份。`cost_quota_policy.py` 动态绑定五个 `cost_*.py` 子模块；`user_selection_policy.py` 拆为五个 `selection_*.py` 子模块。`audit_capability_policy` 细则见 [audit-capability-routing.md](audit-capability-routing.md)。`capability_discovery_allocator.py` 将选席子步骤委托到 `allocator_*.py`。
- **Layer 2 纯计算 Pareto、HarnessTax 与影子回放（`implemented`）**：`synodx/policy/routing/pareto_harness_tax.py` 零 I/O、零 `time.time()`、零品牌字面量；输入/输出比按缓存读取 `0.10×` 折算有效输入 Token 后以 `mean_in_out_ratio / 10` 钳制 `[0.5, 5.0]`（仅对 `unit_estimate` 施加防双重计税），并按 `arXiv:2612.05657` 对同 `(role_kind, task_trait, model)` 且通过率差 `<= 0.10` 的跨源池组输出真实配对 `paired_harness_tax_ratio >= 1.0` 与 `cross_harness_comparisons`；
  多目标三维 Pareto 前沿为 `(expected_total_cost_j ↓, p90_latency_sec ↓, effective_pass_rate ↑)`，延迟权衡 `λ_T = 0.0005` USD/s 且在 `timeout_rate > 0.30` 时升至 `0.005` USD/s，并实现 walk-forward 反事实影子回放 `evaluate_shadow_replay()`。
- **只读 Lean-WP 清晰度诊断（`wp-clarity-diagnostics/1`，`implemented`）**：`dispatch_prompt.py` 的 `evaluate_wp_clarity_score` 纯只读评估 write set / `verify_cmd` / prompt 清晰度，并由 `dispatch_command.py` 写入回执 `wp_clarity_diagnostics`；异常经 `safe_wp_clarity_diagnostics` fail-open 为 `state="unavailable"`，不改变退出码或路由。

## 2. 正确性与分账统一（`implemented`）

- **家族标记规范化**：`normalize_family_tokens()` 按逗号拆分并 trim、去重与排序，拒绝空段、纯分隔符、非法字符与 `unknown`（严格模式报 `invalid_family_token`）；CLI `--author-family` 与分配器 `prior_tainted_families` / `formal_audit_families` 共用同一规范化入口，防止同源家族经拼接文本混入正式审监席。
- **普通与工作包入口统一**：`allocate_diverse_topology()` 与 `allocate_package_topology()` 共用 `_classify` / `_classify_package` 资格过滤、目标函数、容忍带与欠额/家族参数，同输入（含显式非默认参数）产出同结果与一致诊断；`selection_diagnostics.filtered_out` 统一暴露过滤原因。
- **预留与实启分账**：`audit_reservations`（由 `audit_reservation_entries` 按 TTL 过期无锁投影、写路径裁剪并有界每池 `<=500` 条）仅记录预分配占位，不计入 `audit_usage` / `historical_dispatches.audit`；`audit_usage` 仅在审监席实际启动时按 `attempt_id` + 实际 `executed_seat['pool']` 幂等落盘。同一 `attempt_id` 重放不重复计数，取消席不计数，改派席记实际执行池，彻底消除预分配与实启双计入。
- **顾问席口径统一**：同源 0 票权顾问选路读取 `prior_audit_usage` 与 `prior_audit_deficits`（不再混用 `prior_pool_usage`）；顾问席成本纳入完整拓扑总成本评分，不再游离于选择目标函数之外。

## 3. 完整拓扑最小成本、三模容忍带与时间衰减欠额（`implemented`）

选择按固定顺序执行：硬治理与资格过滤（源池门禁、ACL、`pool_model_controls`、有效证据与指纹、能力下限、家族互斥、法定人数与并发上限）→ 完整拓扑有效成本与付费顾问上限过滤 → 免费试跑硬优先桶位 → 三模容忍带与角色域竞争集排序 → 逐席实际启动写账。

- **完整拓扑有效成本**：对可行拓扑 $x$ 计算执行与正式审监成本、顾问成本及归一化有效总成本：
  - $C_{\text{formal}}(x) = (c_e + \sum_{r \in R \cup S} c_r) / \max(p_{\text{exec}}, 0.05)$；
  - $C_{\text{adv}}(x) = \sum_{a \in A} q_a c_a / \max(p_{\text{exec}}, 0.05)$（选中顾问 $q_a = 1$）；
  - $C_{\text{total}}(x) = C_{\text{exec/audit}}(x) + C_{\text{advisory}}(x) = C_{\text{formal}}(x) + C_{\text{adv}}(x)$；
  - $p_{\text{exec}}$ 由 `task_trait` 历史样本与公开先验经 `_candidate_trait_stats()` 估计（缺省先验 `0.5`，分母下限 `0.05`）。
- **付费 0 票权顾问硬上限**：付费顾问成本必须满足 $\sum_{a} q_a c_a \le \text{advisory\_paid\_cost\_cap\_ratio} \times (c_e + \sum_r c_r)$，默认 `0.20`，恰达上限允许；免费顾问（$c_a = 0$）恒合规。`advisory_paid_cost_cap_ratio=0.0` 时禁止付费顾问，只留免费顾问。超限先淘汰；必需顾问均超限且无免费替代时显式 `advisory_paid_cost_cap_exceeded`（`HOLD`）且不更新欠额。
- **严格最低成本推荐组合（显式，非缺省）**：`s1_review_mode="dual_s1_or_mixed"`，`cost_balance_mode="free_first_weighted"`，`cost_tolerance_ratio=0.0`，`cost_tolerance_abs=0.0`，`advisory_paid_cost_cap_ratio=0.0`。项目把目标池 `credit_multiplier` 显式写成 `0.0`。
- **同组合的审监与监督键**：`routine_package_review_policy` 用 L1/L2 单席 S2，且 `prevent_routine_s1_spillover=true`。`dispatch_supervision` 取 `rules_only` 与 `allow_paid=false`。零容忍使 `_p1_band` 截到 `c_min`。L1/L2 与 S3/S2 监督走 `cost_first`。缺省仍是 `0.05` / `0.0` 与顾问上限 `0.20`。键表见 [configuration.md](../configuration.md)。
- **未达最低成本时的工程防线**：波次派发默认记录用量并写入 `task_id`。`dispatch_wave_manifest.py` 缺省 `no_record_usage=False`，禁止硬编码为 `True`。`allow_paid=false` 只拒绝倍率不是有限 `0.0` 的监督席，免费只读席仍可入选。免费池须保持有效只读或写入探针。因 `probe_budget_deferred`、`unprobed_or_expired` 或 `quota_evidence_missing` 跳过免费候选，不得当成已解释。`credit_multiplier=0.0` 不代表供应商零收费，也不得伪造 `$0.0` 或 0 Token。未知费用保持 `unknown`；只允许免费时 `unknown` 不合格。
- **免费试跑硬优先**：`free_first_weighted` 下若存在合格未熔断的零成本执行拓扑（$c_e(x) = 0$），当前候选集先收缩为免费执行桶 $F_t = \{x : c_e(x) = 0\}$；付费拓扑即使欠额更高也不得抢占免费桶。若无合格免费执行拓扑，则 $F_t$ 为全部付费合规可行拓扑。
- **三模容忍带（`cost_balance_mode` 显式主导并压过旧 `ranking_preference`）**：设 $C_{\min} = \min_{x \in F_t} C_{\text{total}}(x)$：
  - `cost_first`：$\varepsilon = 0, \varepsilon_{\text{abs}} = 0$，$B_t = \{x \in F_t : C_{\text{total}}(x) = C_{\min}\}$，严格最小完整成本优先；
  - `free_first_weighted`（免费桶与付费桶对称适用）：$B_t = \{x \in F_t : C_{\text{total}}(x) \le (1 + \varepsilon) C_{\min} + \varepsilon_{\text{abs}}\}$，默认相对容忍带 `cost_tolerance_ratio = 0.05` 与 `cost_tolerance_abs = 0.0`；带内最大化衰减欠额均衡覆盖，消除两个 $c_e = 0$ 拓扑审监成本不同时的桶内歧义；
  - `weighted_then_cost`：不做成本前置截断，$B_t = F_t$；先最大化衰减欠额覆盖，再最小化完整拓扑成本 $C_{\text{total}}$ 与确定性平局键。
- **机会归一化时间衰减欠额**：持久化按角色域欠额 $D_p(t)$ 按指数半衰期衰减：$D_p(t) = D_{\text{prev}} \times 0.5^{\Delta t / \text{half\_life}}$（其中 $\Delta t = t - t_{\text{prev}}$，故经一个半衰期后历史欠额精确减半为 $0.5 \cdot D_{\text{prev}}$），`deficit_decay_half_life_sec` 默认 `86400s`。
  - 角色域竞争集：在带 $B_t$ 上分别计算 $E_{t,\text{exec}} = \text{exec\_pools}(B_t)$ 与 $E_{t,\text{audit}} = \text{audit\_pools}(B_t)$，并分别在各自域内归一化排序份额 $q_{p,d} = w_p / \sum_{j \in E_{t,d}} w_j$（绝不将执行池与审监池混入同一分母）。
  - 排序目标：最大化 $\sum_{p \in \text{exec\_pools}(x)} (D_{\text{prev,exec}}(p) + q_{p,\text{exec}}) + \sum_{p \in \text{audit\_pools}(x)} (D_{\text{prev,audit}}(p) + q_{p,\text{audit}})$，次级取选中席欠额最小值、较低完整成本与稳定确定性键。
  - 诊断透出：`selection_diagnostics` 同步输出 `cost_tolerance_band`、`eligible_competing_exec_pools`、`eligible_competing_audit_pools`、`eligible_competing_pools_by_seat`、`decayed_exec_deficits`、`decayed_audit_deficits` 与 `topology_cost`。
- **逐席写账与裁剪边界**：`HOLD` 或干跑零更新；每次实际启动单个席位 $k$（执行席或审监席）均以实际 `attempt_id` 幂等写账，并严格按实际启动席位的竞争集独立归一化：
  - 竞争集来源：取**实际启动该 `attempt_id` 的选席结果**中的 `eligible_competing_pools_by_seat[role]` 作为该席实际竞争集 $E_{t,k}$；改派或波次溢出重选采用实际胜出的那次选席结果，绝不沿用改派前旧集合或审监域并集。
  - 衰减、零和增量与裁剪：先对历史值执行时间衰减，再应用裁剪前零和增量 $\Delta_{p,k} = q_{p,k} - x_{p,k}$（$q_{p,k} = w_p / \sum_{j \in E_{t,k}} w_j$；仅实启池 $x_{p,k} = 1$，其余 $p \in E_{t,k}$ 取 $0$，满足 $\sum_{p \in E_{t,k}} \Delta_{p,k} = 0$），最后逐池截断 $D_p(t) = \operatorname{clip}(D_{\text{prev}} \times 0.5^{\Delta t / \text{half\_life}} + \Delta_{p,k}, -D_{\max}, +D_{\max})$，`deficit_clamp_max` 默认 `2.0`。
  - 边界语义与持久化：非饱和区间相对衰减后值零和守恒；处于 $\pm D_{\max}$ 饱和边界的池按 `clip` 封顶，写回值之和允许非零；持久化于 `project-capability-matrix/1` 的 `pool_deficits.exec` / `pool_deficits.audit`，并记录有界 `applied_attempt_ids` 防重放。
- **全入口 `task_trait` 透传与验收口径分离**：执行、工作包、波次、选席、分配、遥测与熔断入口统一透传 `task_trait`（显式 CLI 优先，其次回执与 Trellis 推断）；`_candidate_trait_stats()` 将调用成功 `ok` 与确定性验收 `verification_ok` 分开统计，`verification_ok=None` 时不冒充确定性验收通过。

## 4. 离线回放校准、在线闭环校准与前置影响分析（`implemented`）

- **Phase 1 离线观测（`pareto-calibration/1` / `shadow-replay/1`）**：CLI `analytics --pareto` 与 `--shadow-replay` 按同域 `(role_kind, task_trait)` 输出只读三维 Pareto 前沿、HarnessTax 与严格 `ts < ts_d` 前缀反事实模拟，自动结合本地 `pricing-catalog/1` 补全未知成本并透出 `corrupt_record_count` / `pricing_catalog_status`。
- **Phase 2 在线闭环校准（`online-calibration/1`）**：`synodx/policy/routing/online_calibration_policy.py` 实现分层时间衰减 Beta 后验（`role -> arm-role -> arm-trait`）、确定性平滑正值 UCB 探索折算（计入期望升级与延迟开销以消除零成本自由臂 `0.0` 坍缩）及执行/正式审监双通道超时率退避惩罚；通过分层配置 `online_calibration_policy.enabled` 按需接入 `allocate_diverse_topology()` 并在 `selection_diagnostics.online_calibration` 透出逐席诊断（默认 `false` 保持零回归）。
- **全量候选快照重放与容忍带校准（`full-candidate-replay/1` / `tolerance-band-calibration/1`）**：`synodx/policy/routing/full_candidate_replay.py` 支持对完整候选快照（`scheduling_decision.candidate_snapshot` 或 `--candidates`）执行 `ts < ts_d` 前向重放并扫描 `cost_tolerance_ratio` 网格输出 Pareto 建议（CLI `analytics --full-replay` / `--calibrate`）。
- **配置中心前置影响分析与本地 `pricing-catalog/1` 启用（`config-impact-analysis/1`）**：分层配置支持受限路径 `pricing_catalog_path`（另附示例 `examples/pricing-catalog.example.json`）；`POST /api/v1/config/preview` 与 `synodx config preview --impact` 自动输出 `impact_analysis`（源池门禁差异、席位分配迁移、全量重放成本/通过率增量与 `blocking/high/medium/low` 风险分级）。
