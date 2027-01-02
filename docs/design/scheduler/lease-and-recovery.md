# 租约围栏、WAL 恢复与停止证明合同

- **范围**：承接原 `docs/design.md` §7.2（进程、会话和证据分开）与 §11.4 第 1 条（跨进程实例租约与后代停止证明）及 §11 判据 #2、#3、#4、#7、#12、#19、#45、#50。
- **维护责任 / 权威**：从属 [docs/design.md](../../design.md#72-进程会话和证据分开) 与 [AGENTS.md](../../../AGENTS.md)，由恢复与隔离层维护者更新。
- **状态**：有效（epoch 围栏、WAL、看门狗与跨进程实例租约已实现；合入终态自动回收编排标为 `planned`）。
- **来源**：`synodx/storage/fencing/scheduler_instance_lease.py`、`synodx/storage/fencing/epoch_authority_registry.py`、`synodx/storage/fencing/recovery_wal_journal.py`、`synodx/storage/ledgers/persistent_event_cursor_stream.py`、`synodx/orchestration/scheduler/stage_budget_runtime_hook.py`、`synodx/orchestration/pipeline/rolling_feature_storage.py`。

## 1. 进程、会话与证据三分离

- attempt 状态闭集：`queued` / `claimed` / `running` / `awaiting_review` / `awaiting_owner` / `delivered` / `failed` / `interrupted` / `cancelled`。调度态不表示 `merged` 或领域 sign-off。
- 进程 `exit 0` 仅证明正常退出；缺少要求的提交、产物或验证时严禁进入 `delivered`。
- **两阶段启动对账**：同一事务取得 claim 与启动意图后再起进程并绑定运行标记；句柄登记前崩溃时，重启须按 attempt 标记、PID 创建时间、session 与 cwd 对账，未证停止前进入 `interrupted`，严禁仅因 lease 到期即起第二个 writer。
- **授权移交与外部执行器三态**：`feature-lifecycle/1` 聚合单任务生命周期（支持 `plan_bound` 下多版本方案演进绑定并留存有界 `plan_history`、`delegate/revoke` 单调 `lease_epoch` 跨端委托换代、`complete_acceptance/fail/cancel` 终态流转及 `COMMAND_RETENTION=256` 有界幂等回执），滚动与分阶段执行统一以 `task_id` 寻址 `feature-runs/<sha256(task_id)>`（兼容既有 `plan_id` 目录回退）并以跨进程文件锁保护 `progress.json`，在方案双审与波次工作包执行前经 `stage-budget-ledger/1` 原子预留与结算阶段预算。
  跨进程游标流 `PersistentEventCursorStream` 写盘锁失败时严格 fail-closed（禁止回退纯内存序号造成双脑），统一汇聚 `feature-lifecycle`、`stage-budgets`、`plan-cross-review`、`wave-worktree-integration` 与 `handshake-event` 事件。
  重启对账严格区分三态（`mobile_task_turn_recovery.py` 与 `feature_handoff.py`）：① 确知未启动（`process_spawned=False`）在上限内重排 `requeued_not_started`，不触发孤儿隔离且不扣修订额度；② 已生效并证停（`qualified_stop_proven=True`）补齐终态投影 `backfilled_applied`；③ 状态未知/未证停则进入隔离（`isolated_unknown_inflight` / `quarantine`）并自动暂停同分支后续排队回合。

## 2. 跨进程租约围栏、WAL 与单写入发布

- **单调 `epoch` 租约（`scheduler-instance-lease/1`）**：按「先推进 `epochs.json`、后原子写 `<turns_dir>/lease/state.json`」维护单调 `epoch`（默认 `ttl_sec=15.0`，域 `5..300`；非 Windows 平台返回 `501 unsupported_platform_fencing`，拒绝静默降级）。
- **冲突与接管阻断**：活跃租约被抢占返 `409 lease_owner_still_active`；`epochs.epoch > lease.epoch` 判 `epoch_diverged_stale`；存在未决 `launch_intent_at` 或后代未证停时阻断接管（`lease_takeover_blocked`）且不推进 `epoch`。锁序严格单向：`registry_file_lock → dir_lock`。
- **Win32 NTFS WAL 与原子发布**：数据库提交后经临时文件 + `fsync` + 原子替换发布事件与带 `revision` 的投影；发布失败重启仅补发同 ID 记录，状态不一致显示 `publication_pending` 并阻断关键下游。
- **无头看门狗与后代进程树停止证明**：`stdin` 强制 EOF，输出落盘并按 `os.fstat` 字节增长结合双计时器防挂起；超时或取消后递归清理后代进程树（Windows `CreateToolhelp32Snapshot` + `GetProcessTimes` + `taskkill /T /F`；POSIX 独立进程组 `killpg` + `ps`）。快照采集失败、缺少 `create_time_ns` 或后代仍存活一律 fail-closed 置 `qualified_stop_proven=False`，转入 `worktree_isolated` 并保留池占用，绝不自动 `git reset`/`clean`。

## 3. L3 运行态恢复与清理边界

- **已有能力（`implemented`）**：`runtime_gc_*`（默认关闭，`auto_gc_disabled`）及派发后/Dashboard 周期受控回收仅在终态且通过二次指纹、锁与 `qualified_stop_proven` 校验后回收，保留不可变 `gc-receipts`；`compact_collaboration_ledgers` 同步清理已消失工作树遗留的孤儿 `derived-status/worktrees/<key>/` 投影目录。
- **后继增强（`planned`）**：建立跨请求/跨视图的统一合入终态自动退出编排。

## 4. 本域可否决验收判据（原 §11 #2、#3、#4、#7、#12、#19、#45、#50）

- **#2**：child 已启动而 coordinator 未登记完即退出，重启识别旧 attempt，不再起第二个 writer。
- **#3**：lease 过期但旧进程仍存活不抢同一树；迟到回执因 `epoch` 失配被拒。
- **#4**：取消后无本 attempt 残留进程；不终止人工或其他会话进程，不删未提交工作。
- **#7**：Desktop 已认领时 CLI 不并发派发；Desktop 离线不自动证明工作树可回收。
- **#12**：运行库损坏或丢失时暂停自动写入，依据进程与仓库原证据恢复，不全量重派。
- **#19**：库提交后文件发布失败重启仅补发同 ID 记录；`current/STATUS` revision 不一致显 `publication_pending` 并阻断关键下游。
- **#45**：输入/HEAD 漂移使旧评审退出有效票数；过期观测显 `stale/unknown`、owner 与复核条件；未对账矛盾或 `publication_pending` 阻断相关派发/接收而无关路径继续。
- **#50**：停派期间仍监控并合并错过 tick；原生恢复未申报为实际能力时不冒充原会话恢复；固定逻辑核对不当作永久上下文或无限会话预算。
