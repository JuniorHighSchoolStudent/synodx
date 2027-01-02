# 交流留存、证据归档与状态管理四层自动退出合同

- **范围**：承接原 `docs/design.md` §5.2（关键交流、finding 链、证据分层、保留策略、归档与删除分离）、状态管理四层自动退出与分层清理体系，以及 §11 判据 #55–#62。
- **维护责任 / 权威**：从属 [docs/design.md](../../design.md#52-交流与归档合同) 与 [AGENTS.md](../../../AGENTS.md)，由治理与状态生命周期维护者更新。
- **状态**：有效（手工压缩、运行时 GC 底座、合入投影钩子与 `plan_coordination_lifecycle_exit` 五重终态正向证明已实现；自动删除执行仍为 `planned`）。
- **来源**：`request_archive_compressor.py`、`runtime_gc_executor.py`、`runtime_root_layout.py`、`store_task_resources.py`、`worktree_reclaim.py`、`ledger_retention_compactor.py`、`plan_ledger_compactor.py`、`ephemeral_worktree_lease.py`、`runtime_gc_policy.py`、`post_merge_projection_hook.py`、`coordination_exit_orchestrator.py`、`code_size_and_bloat_gate.py`、`verification.py`。

## 1. 关键交流留存与 `finding_id` 闭环（§5.2.1 & §5.2.2）

- **依赖前留存**：范围/权限/判据变更、澄清、异议、失败修复、暂停续作与接收理由须在依赖动作前写回请求记录并生成协议事件；临时流/截图仅作引用。记录发生时间与 `observed_at`（UTC），缺失标 `unknown` 不可拿采集时间充当；摘要不冒充原作者授权，无回复不等于同意，不抓取宿主私有历史。
- **问题链**：请求内唯一稳定 `finding_id` 贯穿「提出 → 回复 → 修复提交 → 验证 → 原审阅者或独立替补复核 → 关闭/撤回/承接」。原审阅者未参与修复时可复核自己提出的问题；修复者/集成者不得代签关闭；承接未确认前旧阻断不退出待办；复核不可跨候选套用。

## 2. 证据分层、保留策略与归档删除分离（§5.2.3–§5.2.6）

- **四类分层**：① 正式原件与里程碑证据（冻结 revision，公开前脱敏，脱敏件须标派生且不冒充完整原文）；② 脱敏诊断日志（`.runtime/logs/`，30 天进入到期评估基线；缺行内终态日期的终态 `result.md` 与 `--allow-unlinked` 场景按受控例外回退 `st_mtime`）；③ 可重建投影/缓存（严禁将 SQLite/outbox/握手原件当缓存）；④ 私有原始流（默认关闭采集，开启须具名 TTL/权限/退出条件）。
- **归档读回验证与备份区分**：归档清单（`archive_id`、SHA-256、policy 摘要、未决承接与备份状态）只绑定冻结工件，须经目标位置读回或隔离恢复核验；本地 Git 提交仅证本地留存（`local_only`），不冒充异机备份。
- **删除前置门禁与敏感纠偏**：删除前先 dry-run 具名清单并持久化清理意图，执行前重查引用、hold、路径归属与防 junction 越界（默认保护 SQLite/outbox/Git 与 `toolchains`/`mobile_sync`/`config_wal`/`gc-*`；仅显式 `--allow-unlinked --allow-legacy-unlinked-stores` 或 `--skip-archive-reason` 可走受控例外）。部分失败不可记全成功，清理回执自身不得被吞掉。误入敏感内容须限制访问、通知 owner、发布脱敏后继件并保留不泄密更正链。

## 3. 状态管理四层自动退出与分层清理体系（显式区分 `implemented` / `planned`）

> **不可回收豁免红线**：所有层级均强制保护**有效未闭合阻断、`hold`/`archive-hold` 项与必需审计留存原件**，永不因超时、归档或页面清理自动消失；未配置保留/归档条件时禁止无依据自动删除。

| 层级 | `implemented`（基线 `main@411bfee7` 已有能力） | 工程规则 / 人工复核 | `planned`（后续独立代码切片） |
|---|---|---|---|
| **L1 活跃视图与活文档** | 精确路径禁词/陈旧短语/必检词、`doc_sha256` 绑定校验与 Markdown 体积/行宽/表宽护栏（不含 `.html`） | 历史流水统一进 `CHANGELOG.md` 与 `result.md`，禁止回灌活文档与图集页脚 | 通用历史流水语义识别与自动迁出、跨视图统一终态自动退出引擎（状态管理强化切片） |
| **L2 历史归档与压缩** | `gc compress-requests`（`request_archive_compressor.py` 手工规划/应用/校验/恢复、`archive-hold` 保护）、双表路线图联合校验 | 切片合入后沉淀至 `CHANGELOG.md` 与 `roadmap-archive.md` | 切片合入终态自动产出 `roadmap → roadmap-archive` 迁出提案；超 `keep_recent` 窗口自动触发请求压缩计划（状态管理强化切片） |
| **L3 运行态与临时存储** | `runtime_gc_policy.py`、`runtime_root_layout.py` 双布局纳管、`ephemeral_worktree_lease.py`（`gc prune-ephemeral`）、`runtime_gc_executor.py`、300s 周期清扫及 `post_merge_projection_hook.py` | 启用自动 GC 前须由项目策略显式配置保留期与保护目录 | 统一合入/终态自动退出编排器与孤儿 `derived-status/worktrees/<key>/` 投影清理 |
| **L4 调度与会话记忆态** | 24h 探测目录缓存 TTL、7 天证据 TTL、失败池作用域冷却（`seat_probe_cooldown.py`）、`ledger_retention_compactor.py`（`gc compact-ledgers` 双账本不动点墓碑紧凑） | 控制台/CLI 可观测并执行受控紧凑或清理续接会话 | 探测统一 TTL 淘汰与 `W-1..W-4` 指数退避/隔离区、池用量欠额时间衰减 `gamma^(dt)` |

- **L3 基线源码调用点实证**：`synodx/policy/lifecycle/runtime_gc_policy.py`（双开关默认 `False`）、`synodx/telemetry/gc/runtime_gc_executor.py`（自动规划/执行/回执）、`synodx/interfaces/cli/dispatch_cmd_entrypoint.py`（成功派发触发 `_maybe_auto_gc()`）、`synodx/interfaces/dashboard/dashboard_service_manager.py`（默认 300s 周期清扫，已由 `tests/test_runtime_gc_auto_loop.py` 覆盖）。
- **零侵入 `.git/synodx` 双布局围栏与有界紧凑**：`runtime_root_layout.py` 兼容 `coordination/.runtime` 并纳管 `<git-common-dir>/synodx`，强制保护持久账本、`task-resources`、`feature-lifecycle`、`event-stream`、`stage-budgets` 与 `*.lock` inode；`owner_intent_gateway.py` 在双布局下通过跨进程 `inbox-state.json.lock` 与运行时 GC 细粒度对象围栏串行化读写，并以 `PROCESSED_INTENTS_CAP=256` 有界保留幂等记录；
  `ledger_retention_compactor.py` 与 `plan_ledger_compactor.py` 将超龄退役会话/握手迁入 `compacted-collaboration-archive.json`、超龄无活跃引用的 `superseded` 方案迁入 `compacted-plan-reviews-archive.json` 并保留永久 `archived_*` 墓碑，同步裁剪超龄终态 `intents`、孤立 `messages`、陈旧原子写孤儿 `*.tmp` 及已消失工作树的 `derived-status/worktrees/<key>/` 投影目录。
- **单任务资源状态表与受控回收**：`store_task_resources.py`（`task-resource-ledger/1`）按 `task_id` 登记任务名下的临时/波次/链式工作树与临时目录（`active → harvested / quarantined → reclaimed`）；`ephemeral_worktree_lease.py` 与 `wave_worktree_integrator.py` 自动迁移状态并带重试权限清理；`worktree_reclaim.py` 以状态表为主路径持锁复核回收（`gc register-worktree` / `reclaim-task` / `prune-worktrees` 与 `docs closeout` 非致命收尾），历史无表孤儿走统一前缀兜底。

## 4. 本域可否决验收判据（原 §11 #55–#62）

- **#55**：关键交流未在依赖动作前留存、必需原件/身份不可核验、采集时间冒充发生时间、摘要冒充授权、无回复视作同意均阻断；不抓完整私有会话。
- **#56**：finding 不能沿 ID 追到修复/验证/同候选独立复核、修复者/集成者代签、原审参与修复仍复核、未确认承接即隐阻断或旧票批新输入均不得关闭。
- **#57**：正式依据只留临时目录、归档缺清单/摘要/身份/policy/读回验证/承接/备份态、脱敏件冒充原文或本地提交冒充异机备份均不满足归档保证。
- **#58**：策略缺起算/期限/限额/权限/备份、未绑 attempt、静默换 `latest`/缩短旧期限、`mtime` 猜非终态、`hold` 到期自解或无 TTL 开 raw 采集均不得执行（受控 `st_mtime` 例外依 §5.2.4）。
- **#59**：活跃引用、未闭合/hold 或缺归档验证/备份/授权却清理、删前未重查、跟随 junction 越界或未经显式例外删 SQLite/outbox/Git 均阻断。
- **#60**：未持久化清理意图、部分失败记全成功、重试误删同路径新对象、无法对账缺失记成功、副本漏管、满额删证据或吞掉清理回执均不通过。
- **#61**：敏感原件未限权/通知/留更正链、缺权外发、临时流冒充长期档案、缺件仍接收或方案批准冒充删除/上传授权均不通过。
- **#62**：目标读回失败、摘要/链不符、恢复不完整、备份未验却删源均须保留来源并暴露失败/`unknown`；恢复归档不重跑模型或建第二权威。

## 5. 终态正向证明与代码规模防膨胀门禁（Stage B 已实现）

- **`plan_coordination_lifecycle_exit` 五重机器可读终态正向证明（fail-closed 保护）**：只读编排，永不自动删除请求目录或 worktree，仅输出 `protected_requests` 与 `eligible_request_ids` / `compression_plan`。
  - ① `result.md` 顶部 YAML `status` 或 `exit_status` 属终态集合，或正文前部含 `terminal_exit: true`，`in_progress` / `draft` / 纯自由 prose 均阻断；
  - ② 适用 `plan-review-ledger.json` 时所有计划处终态（`approved` / `superseded` / `withdrawn` / `rejected`）且无 `open_blocker_ids` 与未闭环正式 verdict；
  - ③ `evidence/*-audit.json` 无 `BLOCK` / `CHANGES_REQUESTED` 未决回执，除非台账显式 `supersedes` 该 `receipt_id`；
  - ④ `archive-hold.json` / `.archive-hold` 与显式 `hold_ids` 一律保护；
  - ⑤ 台账或审计回执损坏/不可解析时标 `unverifiable_blocker_state` 或 `unreadable_audit_receipt` 并 fail-closed 阻断。
- **调度诊断外置**：`offload_scheduling_diagnostics` 仅将 `DIAGNOSTIC_KEYS` 与 `scheduling_decision` 以原子写 + SHA-256 读回落盘 `.runtime/dispatch-dumps/<decision_id>.json`，拒绝路径穿越与 junction 越界，完整候选明细不进 Git；其与 `_emit` 统一通过 `dispatch_prompt.dump_json_bytes` 序列化，确定性处理 `set`/`frozenset`。
- **`code_governance_gate`（`code_size_and_bloat_gate.py` 接入 `run_repository_doc_audit`）**：
  - ① 单函数/方法 `<= 100` 物理行硬线；② 新增文件软目标 `<= 400` 行、硬上限 `<= 800` 行；
  - ③ 基线 `d9216313` 的 41 个 `>800` 行存量上帝文件只减不增精确行上限与函数清单；
  - ④ `size_and_bloat` 硬违例令 `code_governance_gate["ok"] = False` 并并入总 `aligned`；
  - ⑤ `deprecated_api_ui_warnings`（按 `DEPRECATED_API_MAP` 检查 `dashboard_*_ui.py`）与 `coordination_bloat_warnings`（证据 JSON `> 256 KB`）作为可见非阻断告警，不令 `aligned = False`。

## 6. 物理六层 AST 门禁与规范双锁退场合同

### 6.1 物理子包与 AST 单向依赖门禁
- **物理六层**：`arch_layer_catalog.PHYSICAL_LAYER_PACKAGES = {"runtime": 1, "policy": 2, "storage": 3, "orchestration": 4, "telemetry": 5, "interfaces": 6}`；全部六层均以物理子包承载（含 `synodx/runtime/{acp,adapters,discovery,evidence,execution,launch}`，包根仅保留 `synodx/{__init__,__main__}.py`），模块身份以完整限定名（FQN）唯一确定。
- **`duplicate_module_identity`**：同包内同时存在 `<name>.py` 与 `<name>/__init__.py` 时直接判定 `aligned: false`。
- **完整限定名 AST 单向门禁**：递归扫描 `synodx/*.py` 与 `synodx/<subpkg>/**/*.py`（跳过 `dashboard_static`、`__pycache__`）；未知子包记 `unmapped_modules`；完整解析绝对导入、`level >= 1` 相对导入与 `ImportFrom` 别名（含局部/条件导入），阻断子包模块向上导入（`upward_layer_import`，含平铺→子包与混合循环）、子包 `rank_src < 6` 导入 `OUTER_INTERFACE_MODULES`（`core_imports_outer_interface`）。
- **递归规模门禁**：`code_size_and_bloat_gate.audit_python_size_and_bloat` 递归扫描 `synodx/**/*.py`，按规范化相对路径匹配基线豁免，物理子包下强制 `<= 400L`、单函数 `<= 100L`；`synodx/interfaces/governance/verification_helpers.py` 从 `synodx/policy/lifecycle/api_deprecation_registry.py` 消费 `DEPRECATED_API_MAP` 单一事实，不再另立硬编码字典。
- **物理子包领域扩展**：L2 `synodx/policy/` 扩展承接配置校验/对齐与分配器配额/统计/诊断；L4 `synodx/orchestration/` 扩展承接派发计划绑定校验、语义标题解析、升级工作区快照与交接。
- **纯后端存量棘轮**：纯后端上帝文件按切片拆解后，随 `code_size_and_bloat_gate.LEGACY_LINE_CAPS` 精确物理行数向下棘轮锁紧防回弹，仍受只减不增硬门禁约束。
- **L5 `synodx/telemetry/` 领域扩展**：承接归档压缩拆解（`synodx/telemetry/gc/archive_{compressor_primitives,markup_link_scanner,protection_rules,tar_io,restore_engine}.py`）与 Bootstrap 自举优化拆解（`synodx/telemetry/bootstrap/bootstrap_{observation_collectors,holdout_evaluator,cost_upper_bound}.py`），锁 1 临界区与对外契约保持不变。

### 6.2 规范双锁与 `gc coordination-exit {plan, apply}` 合同
- **锁 1（生产者共同持有）**：`request_archive_compressor.request_archive_compression_lock(root)` 对应
  `.runtime/locks/request-archive-compressor.lock`。凡向 `coordination/requests/<id>/` 落盘
  `--wp-audit-receipt`、`--raw-output`、`--receipt` 的生产者——`dispatch_command._archive_lock_for_requests`
  （经 `_publish_with_archive_lock` 覆盖 `_emit` 与 staged/bridge/wp 审计发布）及
  `dispatch_audit_wave._publish_terminal_seat_artifacts` 的落盘替换 IO——均与
  `gc coordination-exit apply` 共用锁 1，确保 `pre_unlink_check` 与 `unlink` 处于所有生产者共同持有的临界区内，
  彻底封堵落盘旁路。
- **锁 2（台账）**：`apply_coordination_exit_plan` 在锁 1 内再取 `locked_file(req_dir / "plan-review-ledger.json")`，复核五重终态、权威引用与 `min_age_hours` 并记录目录文件集与 `mtime` 快照后，锁内对存活 `verified_ids` 生成压缩计划并调用 `apply_request_archive_compression_locked(..., pre_unlink_check=...)`；写入 `.runtime/gc-receipts/coordination-exit-<ts>.json` 回执（含 `verified_ids`、`skipped_toctou`），绝不删 Git 分支或 worktree。
- **fail-closed 发现与权威引用**：`coordination_exit_orchestrator` 递归枚举 `req_dir` 下全部 `*.json`
  （逐目录与文件 `paths.reject_reparse_chain`），零文件名跳过；不可读/损坏/非 dict JSON、未知 Schema、
  缺失必要字段或含正式 `BLOCK_VERDICTS` / `open_blockers > 0` 一律保护；权威核验覆盖
  `audit_receipt_path`、`wp_audit_receipt_path`、`receipt_path`、`raw_output_path`、`wp_audit_receipt`、
  `result_file`、`raw`、`superseded_audit_receipt_paths`（列表），以及 `plan-review-ledger.json`
  （含 `r1_submissions` / `r2_submissions`）、`plan-approval-receipt.json`、`dispatch-manifest.json`
  （含 `final_code_audit.seats.*`）中的回执路径，任一缺失、重解析点逃逸或无法判定阻断状态一律保护；
  空候选短路，`not eligible_ids` 时直接返回空压缩计划。
- **TOCTOU 快照与 `*.lock` 保护**：`*.lock`（含 `plan-review-ledger.json.lock`、`plan-approval-receipt.json.lock`）排除出压缩候选、删除候选及业务活跃 `mtime` 统计；每次 `unlink` 前 `pre_unlink_check(req_dir, expected_tx_outputs, unlinked_so_far)` 仅允许本次事务登记的新建归档/manifest 与本事务前序已验证删除引起目录变化，遇外部新增/修改或五重终态漂移立即中止该请求 `unlink` 并记 `skipped_toctou`。
- **CLI 准入**：`run_coordination_exit_plan` 在 `min_age_hours < 24.0` 且无 `--allow-short-active-window` 时失败，输出 `stage_timings_ms`、`reclaimable_bytes`、`plan_digest`；`apply_coordination_exit_plan` 校验 `confirm`、`expected_digest` 与活跃窗口破玻璃后执行，缺任一项 fail-closed。
