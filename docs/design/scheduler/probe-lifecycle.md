# 能力探测证据、TTL 与冷却生命周期合同

- **范围**：定义跨用户分层能力证据账本、7 天默认证据 TTL、24h 分片目录缓存、配置指纹失效、作用域冷却与指数退避/隔离区（quarantine）、单飞半开恢复探测、无效后台探针消除及持久化角色域欠额。
- **维护责任 / 权威**：从属 [docs/design.md](../../design.md#7-调度与恢复合同) 与 [AGENTS.md](../../../AGENTS.md)，由探测与证据层维护者更新。
- **状态**：有效（分层证据、作用域冷却退避与隔离区、单飞半开恢复、统一硬故障前置门禁与跨进程单飞软 `stale` 半开恢复、分片目录缓存、审监入口默认禁同步后台探针与欠额持久化均已实现）。
- **来源**：`synodx/runtime/evidence/capability_evidence_{ledger,policy,catalog_cache,fingerprint}.py`、`synodx/policy/quorum/readonly_drift_attribution_policy.py`、`synodx/storage/ledgers/store_project_capability_matrix.py`、`synodx/orchestration/dispatch/{dispatch_probe,dispatch_seats,seat_coverage_probes,seat_probe_cooldown}.py`、`synodx/interfaces/cli/cli_self_host_status_render.py`。

## 1. 分层能力证据与现行周期（`implemented`）

| 证据层 / 机制 | 现行实现与基线依据 | 语义不变量 |
|---|---|---|
| 分层证据 | `declared` → `observed_catalog` → `verified_readonly_invocation` → `verified_isolated_write` | 只读成功不可替代隔离写入；拦截 `rc==0` 且 `is_error: true`（`semantic_probe_error`） |
| 24h 目录缓存 | 默认 `DEFAULT_CATALOG_TTL_SEC = 86400`，由 `catalog-probe-cache/2` 按单池分片保存 | 静态目录仅证明可见，不证明已登录或可用 |
| 7 天证据 TTL | `DEFAULT_DISPATCH_EVIDENCE_TTL_SECONDS = 604800`；派发、审监单席自动选路与 `audit-wave` 统一经 `with_dispatch_evidence_defaults()` 填充默认 TTL | 禁止写入 `expires_at=None`；过期即失效重探；停用池在门禁开启时前置跳过探针 |
| 实调即续期 | 经语义校验的真实成功调用自动续期 | 瞬态容量/限流/超时免作废；`observed_model_id` 失配或执行器指纹变更（`config_changed`）按档 fail-closed 失效 |
| 局部失败冷却 | 作用域冷却键 `(pool, model, evidence_tier, fingerprint)` + 指数退避与隔离区 | 冷却期内跳过故障候选并在诊断中显式可见；证据读写互不污染 |

- **统一硬故障分类、欠费矩阵熔断与显式内容拒答豁免**：
  - `capability_evidence_ledger.py` 将认证/欠费配额/缺失模型/启动失败/权限违规等全局硬故障统一收口至单一分类器 `is_hard_global_fault_reason()`（兼容剥离 `failure:` / `probe_violation:` 前缀，识别 HTTP `401`/`402`/`403` 及余额不足、信用耗尽、账单硬上限等欠费信号），并提供 `is_quota_or_billing_fault_reason()` 与 `detect_quota_or_billing_fault()` 区分可外部充值恢复的欠费/配额耗尽故障与永久认证/结构性硬故障（瞬态可重试 HTTP `429` `capacity_exhausted` 豁免硬欠费判定）；
  - `invalidate_from_outcome()` 在作废豁免判定**之前**优先识别硬故障并触发全层 `stale`（`target_tier=None`，同时作废读写双档证据）；`mobile_task_executor.py` 在命中欠费/配额耗尽时同步在项目能力矩阵标记 `quota_exhausted=True`（`source="runtime_failure"`），使 CLI 派发、审监波次故障转移、移动端/多项目枢纽与控制台即时熔断该池模型，无可用替代时干净进入 `HOLD` / `awaiting_owner` 而绝不静默降级；
  - `_sanitize_stderr_for_matching()` 在匹配前剥离心跳行、带行号源码转储行与纯引号字面量行（原始 `stderr` / `stderr_excerpt` 保持原样），由 `_find_hard_stderr_match()` 与 `_matches_failure()` 双路径共同消费，消除源码文本回显误触发全局硬失效；
  - `runtime/evidence/provider_errors.py` 从终态错误提取 `upstream_error`，保留来源、上游状态、业务码、重试属性、脱敏消息和摘要。原始错误和调度分类分别记录。传输层只给出 `refusal` 或 HTTP 429 时，不足以认定耗尽。明确的欠费、余额不足、额度用尽等证据才触发隔离，可重试限流仍按容量故障处理。
  - 原生适配器可在协议丢失错误时补取同一次请求的终态。CodeBuddy 只读取准确会话号对应的本机记录，核对项目、请求时间、输入全文及终态角色。缺失、跨项目或内容不符时保留未知。原始会话留在原处，回执不复制提示词、购买链接和账户信息。
  - `quota_isolation` 报告写入结果。默认隔离命中的源池和模型。上游明确标注账户或池级共享额度时，同一池的其他已知模型也在矩阵锁内标为耗尽。每个候选分别按更新的成功证明恢复。用户停用、拒绝名单和角色限制继续生效，冷却到期只允许重探。
  - 非硬故障的显式内容拒答 `error_code == 'stop_refusal'` 免于单次作废写/读能力证据（独立于 ACP `retryable=False`）；`empty_reply` 与 `observed_model_mismatch` 保持既有行为。

- **入口行为诚实声明**：审监单席自动选路（`_select_audit_seat_auto`）与 `audit-wave` 均默认 `eager_background_probe=False`，执行入口默认 `probe_budget_per_dispatch=4`（非 0），常规路径不触发同步后台覆盖探针；仅当显式 `--probe-all-pools`、`--refresh-stale` 或显式正 `--probe-budget` 时才进入 eager 后台覆盖探针，并按活跃角色、档位、`tool_access` 与 `pool_model_controls` 严格过滤。半开恢复路径仍可在预算内执行每次派发至多 1 次单飞探测，因此不宣称所有显式请求恒为 0 探测。


- **低层探针 TTL**：`probe_one` / `probe_items` 默认保持低层 fail-closed `ttl_for_tier` 语义（`use_dispatch_default_ttl=False`，未配置维持 `expires_at=None` / `evidence_ttl_unknown`）；显式传入 `use_dispatch_default_ttl=True` 时经 `resolve_effective_dispatch_ttl` 回落 `604800s`。
- **`-m synodx` 探针环境隔离**：对经严格解释器选项解析确认的 `-m synodx` 探针，`_run()` 在副本上弹出已解析 `mode_overrides`，在 `validate_executor_env` / `validate_blocked_env_keys` 严格校验通过后前置包根 `PYTHONPATH` 与默认 `PYTHONDONTWRITEBYTECODE=1`（显式 `env=None`、非法值及重复折叠键原样退回 fail-closed，指纹保持不变）。
- **探针辅助子包分工**：`synodx/orchestration/dispatch/dispatch_probe.py` 将 pythonpath、只读仓与回环写入探针辅助函数委托给 `synodx/orchestration/dispatch/probe_{pythonpath,readonly_repo,write_loopback}.py`。

## 2. 探测治理、作用域退避隔离与分片目录缓存（`implemented`）

- **消除无效同步后台探针（`W-1`、`W-2`）**：审监自动选席与波次入口统一采用默认 `eager_background_probe=False` 姿态：
  - `dispatch_command._select_audit_seat_auto()` 与 `dispatch_audit_wave.py` 统一经 `_should_eager_background_probe(args, effective)` 透传 `eager_background_probe`，仅显式 `--probe-all-pools`、`--refresh-stale` 或显式正 `--probe-budget` 时为 `True`，默认 `False`；
  - `_probe_targets()` 按当前活跃 `exec_roles`/`audit_roles`、执行档位下限、`tool_access` 与 `pool_model_controls` 裁剪 P2/P3 探针，被拒绝模型或关闭 `default_auto_call` 且无池绑定身份的模型在候选层即被排除（0 探针），杜绝无关写入与低档探针；
  - 执行入口默认 `probe_budget_per_dispatch=4`，`_resolve_probe_budget()` 对 `--probe-budget` 与 `--probe-all-pools` 互斥 fail-closed，避免历史 0 预算造成的幸存者锁定。
- **作用域冷却与指数退避隔离（`W-3`、`R1-05`）**：
  - 冷却键细化为 `(pool, model, evidence_tier, fingerprint)`（持久化编码 `pool:model|tier|fp`），查询层向下兼容旧 `(pool, model)` 键，读/写证据按档隔离互不交叉污染；
  - `probe_failed` 支持指数退避 `300 → 900 → 3600 → 21600 → 86400s`；权限违规（`readonly_probe_workspace_mutated`）与硬认证/不支持错误（`exit_3`、`auth_failed`、`model_unsupported`）进入 `quarantined` 隔离区，隔离期 `cooldown_until=None` 且半开探测为 0，仅当 `executor_fingerprint` / 凭证指纹变更或显式 `--refresh-stale` 时清零解除；
  - 执行路径对退避到期且非隔离的合格执行池提供单飞半开恢复探测：以规范化项目根、池、模型、证据档与指纹为内存互斥键，每次派发至多 1 次，并在 `finally` 释放认领。
- **全路径统一硬故障/隔离前置门禁（按来源独立判定，区分永久硬故障与欠费冷却解锁）**：
  - `_plan_coverage_probes()` 在进入 P1 必需探测、后台半开与 eager P2/P3 分流之前统一执行 `_filter_hard_fault_and_quarantined_eligible()` 准入过滤：显式 `--refresh-stale` 最高优先级放行；其余场景（含 `--probe-budget` 与 `--probe-all-pools`）均不绕过，任一阻断即全路径 0 探测；
  - 门禁按来源独立判定：`cooldown_blocked` 当当前期望指纹命中 `quarantined` 隔离区；对认证/模型缺失等非欠费硬故障，当 `executor_fingerprint` 非空时仅在 `evidence_fingerprint_changed` 变更后才允许解锁；对云端充值或账期重置即可恢复的欠费/配额故障（`is_quota_or_billing_fault_reason`），无需本地 `executor_fingerprint` 变更，在度过 `quota_half_open_cooldown_sec`（默认 `3600s`）且无活跃 `probe_failed` 退避后自动放行重探。
- **软 `stale` 与欠费冷却单飞半开恢复、跨进程 `claim_id` 租约及矩阵配额原子解锁**：
  - `capability_evidence_policy.py` 支持可选正整数配置 `stale_half_open_cooldown_sec`（默认 `300s`）与 `quota_half_open_cooldown_sec`（默认 `3600s`，非法值均 fail-closed）；
  - 当常规替代池已满足拓扑且处于默认懒探测姿态（`eager_background_probe=False`）时，允许对冷却到期的软 `stale`（`>= 300s`）或欠费 `stale`（`>= 3600s`）执行候选在普通执行与 `package_mode`（`purpose='work'`）下执行单飞半开恢复（派发级上限 `half_open_used <= 1`，`purpose='plan'` 与纯审监禁止触发，按真实成本与 `free_first_weighted` 优先零成本候选）；
  - 当单飞半开探针、`--refresh-stale`、`--sync-matrix`、真实调用或控制台主动重扫（`POST /api/v1/discover/scan`，`probed_at > quota_updated_at`）验证通过时，按单调水位原子清除项目能力矩阵 `quota_exhausted=False` 并恢复可派发态；
  - `store_project_capability_matrix.py` 在 `project-capability-matrix/1` 中持久化受文件锁保护且按 `claim_id` 校验所有权的跨进程 `half_open_leases`（在 `_validate` 中显式保留，并于其他矩阵变更时原样保留）；并发冲突时 `try_claim_stale_half_open()` 直接返回 `None` 防止次级探针风暴，保留期内过期租约可被重新认领，`release_stale_half_open()` 仅在 `claim_id` 匹配时释放，调用方在 `finally` 中无常释放内存互斥键与跨进程租约。
- **按池分片目录缓存与单席 TTL 贯通（`W-4`、`R1-06`）**：
  - 目录缓存升级为 `catalog-probe-cache/2`，结构为 `pools: {<pool>: {spec_sha256, cached_at_epoch, result}}` 并保留顶层汇总 `cached_at_epoch` 供矩阵读者消费；每池按自身规格摘要校验，单池规格变更或跳过仅使该池缓存失效，其余健康池继续命中且命中不刷新 `cached_at_epoch`；保留跨仓全局缓存 `~/.synodx/model-probes-cache.json` 复用，旧整包 v1 缓存可读并在下次保存时自动迁移；
  - `_select_audit_seat_auto()` 经 `with_dispatch_evidence_defaults()` 填充 7 天默认 TTL，禁止写入 `expires_at=None`；过期证据由 `read_valid_evidence()` / `plan_retests()` 按 TTL 拒绝并触发重探，不静默续期。
- **持久化角色域欠额与账本**：`project-capability-matrix/1` 新增 `pool_deficits.exec` 与 `pool_deficits.audit`（每池 `{deficit, updated_at}`）、有界 `applied_attempt_ids` 幂等集与独立 `audit_reservations` 计数，冷却记录持久化于 `model_cooldowns`，目录缓存顶层 `cached_at_epoch` 纳入矩阵摘要稳定性；欠额衰减与逐席写账规则见 [selection-and-cost.md](selection-and-cost.md)。
- **项目本地只读中介证明归属与全局单调探针水位（`capability_evidence_policy.py` / `evidence_ledger_core.py` / `evidence_renewal.py`）**：
  - 6 项 `READONLY_MEDIATION_META_KEYS` 严格仅归属项目本地账本（不写入也不信任宿主共享全局账本）；被动续期（`real_invocation`）保持原始 `(verified_readonly_fs_mediation_recorded_at, verified_readonly_fs_mediation_expires_at)` 不展期并继承全局单调 `last_probe_recorded_at`。
  - 延迟 `mark_stale` 与探针写盘单调推进 `last_probe_recorded_at`，共享模式下全局不可读或水位高于本地证明时间戳时 fail-closed 剥离 6 项中介键同时保留常规存活态。
- **v2 执行器指纹抗运维噪声、受控 v1 兼容续期与单调修订 CAS**：
  - `FINGERPRINT_VERSION = 2`（`executor_profile_resolution.py` / `capability_evidence_fingerprint.py`）按精确参数元数剥离 `-m synodx acp-exec` 运维调优开关（`--idle-timeout`、`--wall-timeout`、`--capacity-retries`、`--capacity-backoff-sec`、`--heartbeat-stderr`）及 `capability_boundary` 展示建议键（`recommended_roles`、`excluded_roles`、`role_positioning`），完整保留权限/隔离/传输安全边界并对未知边界键 fail-closed 纳入哈希；
  - 对 `declared_tool_access`、`declared_sensitive_isolation` 等安全边界未变且未过期的历史 `v1` 证据允许受控兼容命中并在真实成功调用后续期至 `v2`；文件锁内维护单调 `record_revision` CAS（`guarded_by_revision_or_config_change`），阻断同秒陈旧或跨配置降级回写。
- **纯审监探针裁剪、最低成本优先探测与三态工作区漂移归因**：
  - 纯审监选席（`not exec_roles`）在 `_probe_targets()` 过滤写通道与低于 `min_audit_floor` 的低档模型，P1 缺口按零倍率（`0.0`）与升序 `credit_multiplier` 优先探测；`project-status` 分层展示热缓存就绪（`Ready readonly audit pools`）、待按需首探（`Probe-ready readonly audit pools`）与重探原因汇总（`Readonly retest reasons`）；
  - 只读审监结束后的工作树对账由 `readonly_drift_attribution_policy.py` 闭合分类为 `clean`、`proven_external_drift`、`unattributable_drift` 与 `proven_readonly_violation`：仅确证审监席越权修改时永久作废证据并置 `quarantined`；共享脏工作树上无法归因的漂移仍 fail-closed 拒收当次审监票，但仅记录有界 `probe_failed` 作用域冷却，杜绝无故清空静态能力池。

## 额度耗尽时换池

Scheduler 可以在原审核席位和预算内重选，排除已失败的池。保留逻辑席位、波次、失败尝试及上游错误，替代席仍须满足权限、等级、成本与异族约束。用户指定的池或模型不得自动解锁。存在有效票、越权、取消或进程停止未证实时，不允许重放。没有合规替代时保留失败结果。只读 PLAN 草稿同样受换池预算限制，不能产生审批票。可能有部分写入的工作仍需按隔离与回收合同处理。
