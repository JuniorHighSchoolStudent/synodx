# 分层配置与源池模型策略合同

- **范围**：定义 `default → global → project` 三层配置合并、字段级溯源（`provenance`）、`PROJECT_ONLY` 双向隔离字段、CAS/WAL 原子落盘、`effective_policy_digest` 计算、统一按池模型禁调/白名单契约与调度成本均衡调优键校验。
- **维护责任 / 权威**：从属 [docs/design.md](../design.md) 与 [AGENTS.md](../../AGENTS.md)，由配置与策略层维护者更新。
- **状态**：有效（核心三层配置、统一按池模型显式禁调与白名单契约、成本均衡调优键校验均已实现）。
- **来源**：`synodx/runtime/evidence/capability_evidence_tiers.py`、`synodx/policy/config/layered_config_manager.py`、`synodx/policy/config/model_selection_config_helper.py`、`synodx/policy/routing/pool_gate_policy.py`、`synodx/policy/routing/user_selection_policy.py`。

## 1. 三层分层与合并优先级（`implemented`）

配置按 `default → global (~/.synodx/user-config.json) → project (<repo>/.git/synodx/project-config.json)` 合并：

| 作用域 | 路径与职责 | 合并与写回规则 |
|---|---|---|
| `default` | 代码内置默认基线（`layered_config_manager.py`） | 通用、零品牌硬编码；省略与显式传入默认值产出一致摘要 |
| `global` | `~/.synodx/user-config.json` | 用户跨项目偏好（源池权重、排除模型、按池模型控制、默认门禁等） |
| `project` | `<repo>/.git/synodx/project-config.json` | 项目级治理策略、法定人数、路由、按池模型控制覆写与 `PROJECT_ONLY` 专属字段 |

- **严格 `PROJECT_ONLY` 字段**：`cascade_routing_policy`、`audit_capability_policy`、`routine_package_review_policy`、`pool_include_models`、`pool_preferred_models` 等声明于 `PROJECT_ONLY_CONFIG_FIELDS` 的字段仅在项目配置生效，全局配置不得越权注入。
- **常规与合包审核策略（`routine_package_review_policy`）**：项目级声明式配置，支持 `enabled`、`milestone_enabled`、`min_formal_seats`、`milestone_min_formal_seats`、`prevent_routine_s1_spillover`、`max_write_set_files`、`milestone_max_write_set_files` 与 `allow_working_tree_metric_sync_exemption`；
  - 支持按 L1/L2 独立配置 `l1_tier_policy` / `l2_tier_policy`（`"free_s1_first" | "s2_only" | "free_s1_only" | "legacy"`，默认 `"legacy"`）与 `l1_allow_paid` / `l2_allow_paid`（布尔，默认 `true`）；仅显式偏离默认值的子键写入治理摘要（零默认摘要漂移），细则见 [workflow-and-plan-review.md](collaboration/workflow-and-plan-review.md)。
- **跨层模型控制**：`pool_model_controls` 不列入 `PROJECT_ONLY_CONFIG_FIELDS` / `GLOBAL_ONLY_CONFIG_FIELDS`，允许 `default` 基线、`global` 默认与 `project` 覆写按第 3 节的单调收紧规则合并；P1 成本均衡调优键同样允许三层声明并按第 4 节范围校验。
- **并发安全与防漂移**：`config preview` 干跑输出选路影响；`config set` 与 `/api/v1/config/apply` 强制核验 `expected_sha256`（CAS），经 Win32 NTFS WAL 原子写入，并发冲突拒绝覆盖（对应原验收 #22）。
- **S1 显式准入**：在 v2 `model_tier_overrides` 设置 `"@implicit_s1": "tier_s2"` 或 `"tier_s3"` 后，仅精确 `池名:模型名`（优先）或 `模型名` 覆盖项可授予 S1，探测/先验 S1 按该上限封顶；省略沿用原分级，模型档位不替代只读能力证据。
- **目录与矩阵核对**：`project-status` 的 `model_alignment` 对照生效摘要、池内模型、家族、档位与倍率来源（`missing`、`not_observed`、`changed`、`unresolved`）；成功目录决定当前成员，旧矩阵不一致时重同步，失败则停止选席。
- **版本冻结与子包分工**：配置更新仅作用于新 attempt，不篡改在途绑定（#1、#11、#17）。配置模式/合并、字段原语、校验与治理摘要位于 `synodx/policy/config/config_{schema_and_merge,field_primitives,effective_validator,governance_digest}.py`，`synodx/policy/config/layered_config_manager.py` 负责 I/O 与编排。

## 2. 源池门禁、权重与模型选控基线（`implemented`）

- **源池启停门禁（`pool_gates`）**：`pool_gates.<pool_id>.enabled: true | false`、`default_pool_enabled` 与 `enforce_pool_gates` 统一控制源池准入；停用池在探测、分配、并发、执行与仲裁全链路拦截，同时保留其 `pool_usage_weights` 权重以便重新开启即时恢复。
- **频度权重与角色白名单**：`pool_usage_weights` 声明各源池使用频度权重；`pool_allowed_roles` 限制单池可承担的角色集合（含 `EXEC-*`、`REVIEW-*`、`SUP-*`、`ADVISORY-*`）；`audit_role_min_tiers` 强制审监能力下限（对称 3+3 体系 `tier_s1 > tier_s2 > tier_s3` 对齐 `tier_e1 > tier_e2 > tier_e3`，`REVIEW*`/`SUP*` 配置底线 `rank >= 2`）。
- **能力等级代际迁移（`tier_taxonomy_version: 2`）**：Layer 1 `capability_evidence_tiers.py` 为对称 3+3 等级全序与规范化的唯一零反向依赖真源。向已有 v2 配置写入模型等级 `tier_s2` 或为该档设置倍率时，补丁必须显式声明版本。预览和实际写入遇到歧义时均返回 `tier_taxonomy_version_required`，原文件保持不变。历史文件、缓存和未标版本的旧配置导入仍按 v1 迁移（`tier_s -> tier_s2`、`tier_s2 -> tier_s3`，零隐式提权），落盘与新版客户端补丁显式写出 `"tier_taxonomy_version": 2`。
  - 跨层配置逐层先规范化再合并；`model_credit_multipliers` 支持显式 `null` 按版本删除当前层覆盖（无版本 `tier_s2=null` 删 `tier_s3`、无版本 `tier_s=null` 删 `tier_s2`、v2 `tier_s2=null` 删 `tier_s2`），同层键冲突 fail-closed。
- **新旧模型过滤字段汇合**：历史字段 `exclude_models`、`pool_exclude_models`、`pool_include_models`、`pool_preferred_models` 保持向后兼容，并与第 3 节 `pool_model_controls` 汇合为统一有效控制；拒绝优先于首选，未声明 `pool_model_controls` 的池在 `config preview` 中返回 `control_conflicts` 告警。任何字段非法类型或未知策略键一律 fail-closed 拒绝。
- **策略摘要区分**：治理派发门禁核验 `compute_effective_governance_policy_digest()`（覆盖治理关键键），与通用三层配置全量 `effective_digest` 分别计量；`pool_gates` 继续纳入治理摘要防篡改。`preview_config_patch` 增量返回 `base_governance_policy_digest`、`next_governance_policy_digest`、`governance_policy_digest_changed` 与 `governance_warnings`（仅机器可读只读诊断，不改变摘要输入亦不阻断 apply）。

## 3. 统一按池模型显式禁调与白名单契约（`implemented`）

由 `model_selection_config_helper.py` 的 `normalize_pool_model_controls()`、`binding_explicitly_targets_pool()` 与 `resolve_effective_pool_model_controls()` 作为单一计算入口，`layered_config_manager.py` 负责跨层合并与落盘前冲突校验：

- **声明结构**：`pool_model_controls.<pool_id>` 支持且仅支持 `denied_models`（字符串列表，默认 `[]`）、`allowed_models`（字符串列表，默认 `[]`，空表示不限）、`default_auto_call`（布尔，默认 `true`）三键；未知键、非映射、非布尔、空白或 `unknown` 标识一律 fail-closed 报 `pool_model_controls_invalid`。
- **`default → global → project` 三层合并**：
  - `denied_models` 跨层取并集，项目不可解禁全局已拒绝模型；
  - `allowed_models` 跨层交集收紧：任一层为空表示该层不限，两层均非空时取交集，交集为空 fail-closed 报 `pool_model_controls_conflict`；仅一层非空时取该非空集合；
  - `default_auto_call` 跨层取逻辑与（`AND`），任一层为 `false` 则最终为 `false`，项目不可放宽为 `true`。
- **有效控制真值表**：
  - 有效拒绝集 = `exclude_models` ∪ `pool_exclude_models[p]` ∪ `pool_model_controls[p].denied_models`；
  - 有效白名单 = 非空 `pool_model_controls[p].allowed_models` 与非空历史 `pool_include_models[p]` 的交集；仅一方非空取该集合，均为空则不限；
  - 有效 `default_auto_call` = `pool_model_controls[p].default_auto_call`（未声明默认 `true`）。
- **冲突 fail-closed**：声明了 `pool_model_controls[p]` 时，首选模型落入有效拒绝集或非空白名单之外、拒绝集与白名单相交、或指向该池的 `role_model_bindings` 被拒绝，则加载、`config set` 与 `/api/v1/config/apply` 一律报 `pool_model_controls_conflict`，不得静默改写。白名单与首选同为 `["m"]` 且拒绝集为空时合法，不得误报。
- **`default_auto_call == false` 的显式绑定判定**：仅当 `binding_explicitly_targets_pool()` 确认目标池才放行。字符串须为 `profile:<pool>:<model>`；映射须用非空 `pool` 或 `backend_pool_id`；或 `explicit_pool` 去空白后匹配（如 CLI `--pool`）。裸 `<pool>:<model>`、`model:<model>`、裸模型名、通配符与多池列表不能绕过。绑定不可借给其他角色，仍受拒绝集与非空白名单约束。
- **全链路统一接入**：分层配置与 `provenance`（`config preview`/`config set`/`/api/v1/config/apply`）、探测层（被拒或关自动调用且无绑定为 0 探针）、调度层（0 候选并透出 `excluded_by_pool_model_{denylist,allowlist}` / `excluded_by_pool_default_auto_call_disabled`）、CLI/移动执行器（经 `binding_explicitly_targets_pool` 校验）及 Dashboard Control Center 共用同一计算与冲突诊断。

## 4. 调度成本均衡调优键（`implemented`）

以下 P1 调优键在 `layered_config_manager.py`、`user_selection_policy.py` 与 `capability_discovery_allocator.py` 共用默认基线，只接受非布尔有限数值，非法类型、非有限值或越界一律 fail-closed：

| 配置键 | 默认基线 | 合法范围 | 错误码 |
|---|---|---|---|
| `cost_tolerance_ratio` | `0.05` | `0.0 .. 0.5` | `cost_tolerance_invalid` |
| `cost_tolerance_abs` | `0.0` | `0.0 .. 10.0` | `cost_tolerance_invalid` |
| `advisory_paid_cost_cap_ratio` | `0.20` | `0.0 .. 1.0` | `advisory_paid_cost_cap_invalid` |
| `deficit_decay_half_life_sec` | `86400.0` | `60.0 .. 2592000.0` | `deficit_policy_invalid` |
| `deficit_clamp_max` | `2.0` | `0.1 .. 20.0` | `deficit_policy_invalid` |

- 省略与显式默认值纳入同一策略摘要；非默认值进入 `effective_digest`。五键经 `cli_commands._allocate_options()` 透传，preview/apply 对标量做同一 fail-closed 校验。
- **项目预设与任务/阶段覆盖**：项目配置是现行预设（`implemented`）。任务和阶段覆盖只影响尚未开始的尝试。扩大权限、增加费用或改验收范围必须重新授权。工作台按来源展示该层级仍是 `planned`。`pricing_catalog_path` 指向本地 `pricing-catalog/1`，对外展示 `pricing_catalog_digest`。目录缺失或费用 `unknown` 不按免费计。
- **成本组合**：严格最低成本推荐组合与工程防线见第 5 节。缺省容忍带仍是 `0.05` / `0.0`，顾问付费上限仍是 `0.20`。`HOLD` 时先跳过可选顾问。纯评审席不依赖 `advisory_plus_1r1s`。语义见 [selection-and-cost.md](scheduler/selection-and-cost.md)。

## 5. Control Center 5 面板功能 SSOT 组织（`implemented`）

Dashboard Control Center 按功能唯一职责划分 5 个配置分组，消除跨面板重复写入与状态漂移：

| 面板 | 唯一职责（SSOT Owner） | 核心承载与约束 |
|---|---|---|
| **调度与审监策略**（默认首屏） | 调度枢纽状态、默认偏好源池、全部审监/成本/排序策略与运行参数唯一入口 | 含枢纽状态与租约、默认偏好源池、对称 3+3 按档倍率与审监/成本策略及折叠专家抽屉；`#sched-app-pool-models` 仅作只读投影并提供跳转至源池面板，消除 `pool_preferred_models` 双写竞态 |
| **模型源池与能力** | 源池启停、频度权重、`pool_preferred_models`、池级模型控制与模型档位唯一主编辑入口 | 统一按池展示 `denied_models` / `allowed_models` / `default_auto_call`、角色勾选、中文能力等级覆盖与单模型倍率 |
| **插件与业务规范** | 插件启停与项目业务规范 | 仅承载插件与规范管理，不混放全局策略表单 |
| **项目接入与互联** | 本地挂载、远程 Git 导入与移动端扫码配对 | 提供项目接入与快捷定位入口，不复制策略编辑器 |
| **运行监控与诊断** | 只读运行指标、多维统计与受权限约束的运维动作 | **零策略配置表单**；解除冷却、GC 与自举观测保留 Owner/Viewer 权限边界与本页可见反馈 |

- **严格最低成本推荐组合（显式，非缺省）**：

| 键 | 推荐 | 缺省 |
|---|---|---|
| `s1_review_mode` | `dual_s1_or_mixed` | 缺字段为 `legacy` |
| `advisory_seats_enabled` / `advisory_seat_count` | `false` / `0`（关闭伴随零票顾问） | `true` / `1` |
| `cost_balance_mode` / `ranking_preference` | `free_first_weighted` / `cost_first` | 不强制零容忍 |
| `cost_tolerance_ratio` / `cost_tolerance_abs` | `0.0` / `0.0` | `0.05` / `0.0` |
| `advisory_paid_cost_cap_ratio` | `0.0` | `0.20` |
| `pricing_catalog_path` 与零倍率池 | `".git/synodx/pricing-catalog.json"` + 显式 `0.0` | 未知保持 `unknown` |
| `pool_allowed_roles` | 高成本池限 `["REVIEW"]` | 不限角色 |
| `routine_package_review_policy` | L1/L2 单席 `1` + `free_s1_first` + 防溢出 `true` | 席数 `2`，`legacy` |
| `dispatch_supervision` | `rules_only`，`allow_paid=false`，`max_calls=0` | 缺省不调用模型 |

- **工程防线**：波次派发默认记录用量并携带 `task_id`，禁止把 `no_record_usage` 硬编码为 `True`。`allow_paid=false` 只拒付费监督，不误杀倍率恰好 `0.0` 的免费只读席。免费池须保持有效只读或写入探针，避免冷启动被跳过。`credit_multiplier=0.0` 只是本项目计量，不代表供应商零收费。
- **审监分离**：内容评审看 `s1_review_mode` 的 `REVIEW` 席。过程监督看 `plugin_configs.dispatch_supervision`（`enabled`、`mode`、`max_calls`、`max_credit_multiplier`、`allow_paid`）。两套不共用席位。`rules_only` 只做规则拦截；`s3_then_s2` 为轻量初筛加一次深度升级；`s2` 为深度复核。调用须显式授权、有额度，且为无工具只读席。缺席、价格或身份未核实、额度耗尽时不得报监督通过。详见 [index.md](collaboration/index.md)。
- **内容评审**：`dual_s1` 要两名异族 S1。`dual_s1_or_mixed` 优先同样组合，缺第二名合格 S1 时改为一名 S1 加两名 S2。三席都是内容评审，不能用同源或零票顾问顶替。只允许免费时 `unknown` 不合格。旧审批不能跨策略复用。详见 [workflow-and-plan-review.md](collaboration/workflow-and-plan-review.md)。
- **共享策略保存条（`#cc-policy-toolbar`）**：仅在「调度与审监策略」或「模型源池与能力」激活时可见，两个面板共享同一策略草稿与 CAS 写回；提交含能力等级或按档倍率的配置补丁时显式携带 `"tier_taxonomy_version": 2`。
- **审监溢出升档默认安全边界**：`audit_capability_policy.allow_unmediated_readonly_overflow` 默认 `false`（仅正向 `readonly_fs_exclusive` 证明或显式开启时允许自动溢出升档，详见 [audit-capability-routing.md](scheduler/audit-capability-routing.md)）。

## 6. 滚动验收依据（`implemented`）

项目配置 `acceptance_verifier_id` 只能指向已注册的 `approved_verifiers`。验收器须成功退出并输出 `feature-observation/1` JSON：`schema` 标识、布尔 `satisfied`、非空字符串数组 `facts`、字符串数组 `gaps` 与 `blocked`；`gaps` 与 `blocked` 均空时方为满足。禁止以 PLAN 自报完成替代验收。
