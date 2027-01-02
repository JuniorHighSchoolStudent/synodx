# 受治文档生命周期、演进治理与派发门禁合同

- **范围**：承接原 `docs/design.md` §7.6.1（关键受治文档全生命周期管理）、§11.4 派发治理自举门禁、`builtin.doc_governance` 软插件边界、Feature/架构演进治理协同规则、L1 活跃视图退场边界及 §11 判据 #20、#43、#44。
- **维护责任 / 权威**：从属 [docs/design.md](../../design.md#761-关键受治文档全生命周期管理合同) 与 [AGENTS.md](../../../AGENTS.md)，由治理层维护者更新。
- **状态**：有效（核心审计/修订/门禁已实现；通用历史流水语义识别与自动退出编排标为 `planned`）。
- **来源**：`synodx/interfaces/governance/governed_doc_lifecycle.py`、`synodx/interfaces/governance/dispatch_governance_gate.py`、`synodx/interfaces/governance/doc_hygiene_auditor.py`、`synodx/interfaces/governance/arch_doc_sync_auditor.py`、`synodx/interfaces/governance/semantic_ssot_gate.py`。

## 1. 薄内核与 `builtin.doc_governance` 软插件边界

- **内核层（`doc_truth_auditor.py`）**：对全仓执行仓内相对 Markdown 链接、GFM 标题 `#anchor`、HTML/SVG 资源与 XML 完整性、CLI 覆盖与路线图双表联合 DAG 校验。
- **软插件层（`builtin.doc_governance` / `doc_hygiene_auditor.py`）**：存在 `.synodx/doc-governance-policy.json` 或 `coordination/doc-governance-policy.json` 时自动启用（外部普通业务项目默认不注入，损坏配置 fail-closed），执行六层架构依赖倒置（`arch_layer_catalog.py`）、代码绑定真值（`governed-doc-code-bindings/1`）、禁词/陈旧短语/必检词、frontmatter 与实时模块/CLI 计数审计。
- **架构文档真值与语义 SSOT 自动体检（`arch_doc_sync_auditor.py` & `semantic_ssot_gate.py`）**：
  - `arch_doc_sync_auditor.py` 在 `docs audit` 与 `verify` 中自动校验受治文档内联源码路径与 `*.py:start-end` 行号存在性（支持 `{a,b}` 展开并输出迁移建议）、六层物理子包与 `docs/design.md` 拓扑同步、全部 MCP 工具在 `README.md` 与 `docs/design/` 的双向覆盖，以及设计合同绑定源码与核心治理门禁模块（`verification.py`、`verify_change_routing.py`、`code_size_and_bloat_gate.py` 等）的正文可见性；
  - `semantic_ssot_gate.py` 对共享领域词汇、Hex64 原语、顶层类唯一性、历史向上边棘轮与前后端语义契约执行 AST 静态阻断。
- **防膨胀、可达性与日志规范护栏**：软插件同步执行 Markdown 体积/行宽/单元格上限（`doc_size_limits_by_path/glob`）、设计目录可达性与深度（`design_index_reachability`：`max_depth <= 2` + BFS 反孤儿）及 `CHANGELOG.md` 的 Keep a Changelog 规范审计。
- **锁安全受审修订与派发自举门禁**：`active_pins` 锁定目标原字节时拒绝原地覆盖并生成暂存后继提案（`governed-doc-successor-proposal/1`）；`docs apply` 默认 `require_explicit_tier=True` 并核验源池门禁与跨家族法定人数后经 WAL 围栏原子写入。`dispatch_governance_gate.py`（`docs audit --check-dispatch-request`）机械校验 `dispatch-governance-manifest/1`、逐提交 `.py` 摘要、累计污染家族与 `plan-approval-receipt/1`。
- **双钩子派生投影与原子化切片收口（`slice-closeout-receipt/1`）**：`post_merge_projection_hook.py` 统一支持 `post-merge` 与 `post-commit` 受管链式包装钩子（`docs hook install --post-commit / --all`），消除主线直接追加提交后的 `git_head_mismatch`；`slice_closeout.py` 提供 `docs refresh-bindings` 与 `docs closeout` 原子收口命令（事务化更新 `CHANGELOG.md`、`docs/roadmap.md`、刷新 `.synodx/doc-code-bindings.json` 哈希、同步派生状态投影并执行自举审计，失败自动回滚）。
- **`dispatch_governance_gate.py` 物理子包分工**：`synodx/policy/quorum/gate_writeset_parser.py`（L2 写集与规范路径解析）与 4 个 L6 `synodx/interfaces/governance/gate_{shortage_snapshot,shortage_records,host_bridge_verifier,advisory_verifier}.py`（短缺快照/记录、宿主桥接与顾问席校验器）；门禁对外入口与契约保持不变。
- **`dispatch_governance_gate.py` 物理子包分工（v2）**：`dispatch_governance_gate.py` 另将材料摘要、污染/桥接、范围与入口、计划与策略、收据完整性、被替代收据、审监派发校验、正式席位分组与清单执行委托至 `synodx/interfaces/governance/gate_{material_digest,taint_and_bridge,scope_and_entry,plan_and_policy,receipt_integrity,superseded_receipts,audit_dispatch_check,formal_seat_groups,manifest_runner}.py`，保持门禁入口与契约不变。

## 2. 支持产品 Feature 完善与架构演进的治理协同规则

为确保治理规范**护航持续演进而不阻滞产品完善**，所有 Feature 与架构迭代遵循统一演进路径（配套工程规则见 [AGENTS.md](../../../AGENTS.md#文档组织)）：

1. **内部重构 / 局部修复**：对外契约、公开 Schema 与安全不变量未变时，**免改 `docs/design*`**。
2. **Feature 迭代 / 契约升级**：正文仅原位合并更新所属权威子合同（不连坐 L0 或无契约变化文档的正文）；若变更涉及多个槽位共享的公开入口代码，须同步核对并刷新全部实际受影响槽位的 `bound_code_digest`（`doc_truth_auditor.py` 逐槽机械校验）。
3. **新 Feature 领域或 16 KB 裂变**：允许按需新增子合同（`max_depth <= 2`），同提交完成上层 BFS 挂接、登记新绑定槽位与精确策略路径键。
4. **架构级演进**：调整六层边界、新增公开协议 Schema 或统一 CLI 子命令时，经 `plan-review` 跨家族方案评审冻结后同步更新 L0 总纲、`arch_layer_catalog.py`、`README.md` 与对应子合同。
5. **前瞻设计兼容**：允许子合同以 `status: draft | planned | active` 诚实标注演进中能力（未实现草案 0 代码绑定），支持先设计后实现而不伪造已交付。

## 3. L1 活跃视图与活文档防淤积边界

- **现行机械门禁（`implemented`）**：精确路径 `forbidden_terms_by_path`、`stale_phrases_by_path`、`required_tokens_by_path`、`doc_sha256` 绑定漂移校验，以及 Markdown 体积/行宽/单元格护栏（`doc_size_limits_by_path/glob`，覆盖 `docs/design.md`、`docs/design/**/*.md`、`README.md`、`docs/runtime-adapters.md`、`docs/roadmap.md`、`docs/roadmap-archive.md`；**不含 `.html` 文件**）。
- **现行工程规则与人工复核**：历史交付流水统一沉淀至 `CHANGELOG.md` 与 `coordination/requests/*/result.md`，严禁向 `README.md`、`docs/runtime-adapters.md`、`docs/diagrams/index.html` 重新堆积历史流水；`docs/diagrams/index.html` 由人工与终审核验。
- **后继自动化强化（`planned`）**：通用历史流水语义识别与自动迁出机制、跨视图统一终态自动退出引擎（归属状态管理强化切片）；**有效未闭合阻断与 `hold` 项永不自动消失**。

## 4. 本域可否决验收判据（原 §11 #20、#43、#44）

- **#20**：两棵业务 worktree 共用同一协作根；人工可从 `STATUS` 追到双方原件与证据；手改生成状态不静默生效，决定文件经显式校验导入。
- **#43**：交付、评审、合入或用户变更后，集成者在同一检查点提交状态更新；监督者定位过时/矛盾项并跟踪处置，二者均不直接改派生状态或代签监督阻断闭合。
- **#44**：完成、取消、撤回、合并或被替代的项退出默认当前工作视图，仍能追溯原件、终态依据与承接义务；有效未闭合阻断不得随旧任务归档消失。

## 5. 子域路由

- 证据留存、归档清理与四层状态自动退出：[evidence-and-archive.md](evidence-and-archive.md)
- 长程“回头看”完整度治理（`draft` / 未实现）：[long-horizon-lookback.md](long-horizon-lookback.md)
- 确定性架构守护、Trace 回放与 22 项不变量（`planned`）：[trace-replay-and-invariants.md](trace-replay-and-invariants.md)
