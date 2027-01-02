# 角色分离、法定人数与独立审监合同

- **范围**：承接原 `docs/design.md` §4.1（角色完全可配置）、§4.2（可选阶段职责模板）、§7.4（评审和接收）、§7.5（独立监督者）、0 票权顾问席法定边界与 §11 判据 #5、#13、#14、#17、#51。
- **维护责任 / 权威**：从属 [docs/design.md](../../design.md#41-角色完全可配置) 与 [AGENTS.md](../../../AGENTS.md)，由协作治理层维护者更新。
- **状态**：有效（核心法定人数、短缺策略、0 票权顾问席默认开启与显式关闭双权限、产品默认 `2R+1S` 与付费顾问 20% 成本硬上限均已实现）。
- **来源**：`synodx/policy/quorum/family_quorum_policy.py`、`synodx/policy/quorum/audit_quorum_replacer.py`、`synodx/policy/quorum/dispatch_quorum.py`、`synodx/policy/config/layered_config_manager.py`、`synodx/policy/config/config_schema_and_merge.py`、`synodx/policy/config/config_governance_digest.py`、`synodx/orchestration/projects/project_external_onboarder.py`。

## 1. 角色完全可配置与独立性边界

- **用户自定义角色 ID**：角色 ID 不是内核枚举；新增、编辑、启停与归档通过配置完成，不修改调度器代码。角色名不授予权限，角色 prompt 不决定任务是否验收；配置变更仅作用于新 attempt，不改写在途身份。
- **独立性按审查对象确定**　方案作者仅因只读参与讨论或提供输入，不自动成为每个下游代码包作者；合包取覆盖成果责任主体并集；审查范围包含原方案时再次排除原方案作者；无法确认归属时暂停裁决。
- **内容评审与过程监督独立性**　项目可选[纯评审席模式](workflow-and-plan-review.md)；历史 `SUP` 为旧合同独立签收席。过程监督不占内容评审席位、不投正式票：`S3` 不投正式票，`S2` 监督 Scheduler 时不投方案票。目标流程由确定性规则逐事件检查，发现疑点交 S3 轻量监督，复杂异常交 S2 深度监督；监督模型不改代码或重派，监督事件不递归触发监督；仅 Scheduler 可按授权纠正或暂停，受权限/预算/次数限制默认最多自动纠正一次。缺合格监督模型时显式报未覆盖，不得显示已完成监督。
- **同源不审与独立身份**：作者不得通过换 role 名或同 session 切换模型自签；每个正式评审席（`REVIEW-*`）与独立监督席（`SUP-*`）须具备独立 `actor/attempt/session` 身份，并与全部作者家族及同轮其他正式审监席保持 `origin_family` 两两互不相交，满足 `audit_role_min_tiers` 能力下限（对称 3+3 体系 `tier_s1 > tier_s2 > tier_s3` 对齐 `tier_e1 > tier_e2 > tier_e3`，`tier_taxonomy_version: 2`）。
- **代际迁移与零隐式提权**：未声明 `tier_taxonomy_version` 的历史配置、补丁、缓存与回执均按 v1 解释并一次性无损映射（`tier_s -> tier_s2`、`tier_s2 -> tier_s3`），确保旧弱档绝不隐式提权；已冻结历史回执原件不改写，新回执统一写出 `tier_taxonomy_version: 2`。
- **可选阶段职责模板（借鉴 gstack，不复制 skill）**：产品/范围、工程、体验、实现、代码审查、QA、发布/文档与复盘按任务激活，不常驻进程；QA/审查修复使旧票失效；上游设置不得降低本仓独立审核门槛。

## 2. 法定人数、短缺双分支与 0 票权顾问席（`implemented`）

| 维度 | 现行实现基线（`implemented`） |
|---|---|
| 常规默认法定人数 | 默认可配法定人数 **`2R+1S`**（`quorum_min_reviewers=2`, `quorum_min_supervisors=1`），`layered_config_manager.py` 与 `project_external_onboarder.py` 同步继承该常量；常规下限 `>= 2R+1S`，不足时 fail-closed 报 `quorum_invalid`。 |
| 顶级旗舰不足短缺策略 | 默认 `audit_quorum_shortage_strategy = "strict_hold"`（fail-closed）；支持 `advisory_plus_1r1s`（同源旗舰作 0 权重顾问、不降级）或 `advisory_plus_2r1s_degraded`（仅降级 `REVIEW` 可用 `tier_s2`/`tier_e1`、拒绝 `tier_s3`，`SUP` 永不降级）。 |
| 0 票权同源顾问席 | `DEFAULT_ADVISORY_SEATS_ENABLED = True`、`DEFAULT_ADVISORY_SEAT_COUNT = 1`（免费优先并受 `advisory_paid_cost_cap_ratio` 上限约束，默认 `0.20`，设 `0.0` 仅用免费顾问）；严格 `voting_weight: 0`、`advisory_only: true`，不替补法定席。 |

- **双权限合同（`advisory_seats_enabled` vs `shortage_advisory_allowed`）**：默认保留同源 `tier_s1` 0 权重顾问并受付费上限保护，显式 `advisory_seats_enabled: false` 关闭常规与短缺顾问；`advisory_seats_explicit` 仅为内部派生标记（不在 `_FIELDS`），raw 层伪造即报 `unknown_config_field`。
- **短缺顾问开关边界**：`advisory_seats_enabled` 为 `True` 且短缺策略为 `advisory_plus_1r1s`/`advisory_plus_2r1s_degraded` 时 `shortage_advisory_allowed = True`；显式 `false` 时置 `False`，常规与短缺顾问均 fail-closed 拒派。
- **跨提交摘要解释**：切换 `DEFAULT_ADVISORY_SEATS_ENABLED` 前后，相同 `effective_policy_digest` 的隐式默认语义不同，须结合 `base_commit` / revision 解释；显式 `advisory_seats_enabled: false` 与默认开启态产生不同治理摘要（`compute_effective_governance_policy_digest`），不得跨版本混同。
- **付费 0 票权顾问成本硬上限（`implemented`）**：同源 0 票权付费顾问受 `advisory_paid_cost_cap_ratio`（默认 `0.20`，相对正式执行+正式审监成本）硬上限约束；恰达上限放行，超限优先免费或合规替代，必需顾问无合规替代时显式 `HOLD`（`advisory_paid_cost_cap_exceeded`），不更新任何欠额。选路与欠额语义见 [选路与成本均衡合同](../scheduler/selection-and-cost.md)。
- **可配置更高法定人数**：默认值非硬编码，可按需配置 `3R+2S` 等更高法定人数；法定人数与短缺下限均为可配整数（`quorum_min_reviewers >= 2`、`quorum_min_supervisors >= 1`，短缺分支按项目人数泛化），缺角色引用、低于下限或类型非法均 fail-closed 拒绝。
- **Opt-In 1R 方案与工作区评审边界**：仅在非 `strict_hold`/`hold` 项目于 `routine_package_review_policy` 显式开启 `min_formal_seats=1` 或 `milestone_enabled=true` + `milestone_min_formal_seats=1` 且满足嵌套 `on_disagreement` 与写集门禁时，方案评审与工作区审监允许单席异族 `REVIEW-1`（`tier_s2`+）；`strict_hold`/`hold`（无论默认或显式配置来源）、非短缺多席组合与 `major` 始终保持完整正式席下限及 `REVIEW+SUP`，且 `advisory_seats_enabled: false` 在工作区入口直接拒派显式 `ADVISORY-*` 席位，活动短缺强制要求至少一席同源 `tier_s1` 0 票权顾问。

## 3. 评审、接收与独立监督者（`supervisor`）

- **交付与增量对账（§7.4）**：交接必含 `WorkRef`、`base_commit`、`task_head`、`receiving_ref`、改动路径、验证回执、未闭合项与恢复点。HEAD 或相关输入变更使旧评审失效；接收前执行增量对账，复用 `GateAdapter` 受支持增量范围；无回复绝不视为同意。
- **独立监督五项职责（§7.5）**：后台守护进程命名为 `coordinator`，语义监督角色为 `supervisor`。监督核查：① 是否推进既定出口；② 是否越过唯一写入边界；③ 是否漏验/重复计算；④ 是否放宽范围/判据；⑤ 通过与关闭是否有原件与独立资格。
- **审核触发与席位匹配**　先按审查对象与写集定档，再按项目配置选异族审核席。每次变更执行 L0。小包 `implementation` 默认 L1 轻审，阶段合包 `milestone` 走 L2 深审，最终 `final_lookback` 走 L3。受保护路径和核心门禁提高代码审核档位。顾问意见不计正式票，`REVIEW-n` 表示席号，R1/R2 表示轮次。调度监督单独计量。

**可选项目预设（表 1 精简，非现行默认）**

| 阶段 | 选席与触发 | 修订上限 | 通过与超限 |
|---|---|---|---|
| 方案讨论 | S1 主持，重大方案异族双轮 | 2 | 绑定版本审批后交接 |
| 实施与拆包 | 按能力预算分配 E1/E2/E3 | 1 | 只修有证据的失败包 |
| L0 确定性验证 | 每次变更跑适用单测、增量验证与文档门禁 | 0 | 失败返回对应执行者 |
| L1 常规小包 | 单名异族审核员轻审，S2 默认 | 1 | 通过释放后继，不重审架构 |
| L2 阶段合包 | 单名异族审核员深审，S2 默认 | 2 | 聚焦接口、组合风险与未覆盖项 |
| L3 最终回头看 | 最终快照一次 Lookback+顶级异族双轮 | 2 | 未达标停止，提交一次裁决 |
| 交付 | 项目适配器核验业务结果 | 0 | 分别显示已验证/接收/提交/合入/发布 |

- **父方案绑定**　CLI 用 `--review-metadata` 传 JSON，MCP、Dashboard 与波次工作包用 `review_metadata`。新架构方案须声明 `kind=architecture_change`。实施、合包和回头看传 `kind/task_id/stage_id/wp_id/parent_plan_id/parent_plan_sha256/base_commit`，波次可从已验真的方案绑定继承。核对权威台账、当前版本、策略和写集覆盖后返回路由，不签发新批准。缺少绑定、越界或声明风险 `risk_flags` 时暂停，由调用方明确处理变更。恢复只补原轮缺席，不重发已收票或自动创建新版本。
- **跨提交继承**　父方案将 `synodx:parent-scope/disjoint-linear-v1` 写入冻结验收条件后，Scheduler 可将同一批准用于不同写集的后续实施包。未声明时沿用同一基线约束。`base_commit` 始终指向原批准，`execution_head` 指向本次执行或审查；`routing_digest` 同时绑定批准与本次历史证明。后端逐提交核对线性历史、树、写集和文件类型。跨出范围、中间改过待写文件、合并历史或无法证明时暂停。只读合包和回头看可以复查已改文件。每次代码审查重新取当前 HEAD、写集字节及实际作者，不能携带先前的代码通过票。父方案仍在审时返回等待，只有运行锁释放后才提示缺席。
- **单次波次交接**　启用继承的工作包必须由 Scheduler 在同一项目、父方案和稳定 `slice_id` 下成波派发。每个波次携带固定任务、验证器和执行约束。相同切片不能靠改变提交、提示或尝试编号再次执行。首次写入受理记录并核实真实写租约后才能启动执行者。合并时在同一临界区复核在途状态、租约、代次、载荷、批准与策略，执行文件比较和回写，再持久化完成投影。取消与提交互斥，迟到结果被拒。停止未证明或崩溃导致结果不明时保持隔离，须先核实原任务并单独裁决。已回写仅说明工作树收到改动，不能充当代码审核、提交或整包验收。
- **任务命令与预算判定**　任务以 `task_id` 定位，命令以 `command_id` 和输入摘要去重，更新必须命中 `expected_revision`。只保留最近 64 个事件，旧游标用快照补齐。绑定计划记录待核实的版本，请求验收只记录意图。阶段预算按 `submit / revise / approve` 分开判定，计算已耗和预留，费用关闭时额度与用量均为零。自动审批须有明确授权、相同阶段和版本、足额正式通过票与去重后的独立证据。该判定本身不能签发批准或启动执行。
- **任务控制接口**　已认证的项目所有者可向 `POST /api/v1/scheduler/feature-command` 发送项目和任务标识、预期操作者、命令标识、预期修订号、动作及受限载荷。动作支持创建、绑定待核实计划、暂停或恢复任务意图、请求验收。用 `GET /api/v1/scheduler/feature` 传入 `project`、`task_id` 与可选的 `after` 读取进度。两者均要求项目与当前 Hub 一致。暂停意图不终止在途进程。后端的 `feature_stage_decision` 只为已绑定任务提供阶段准入判断，核对项目、任务版本、父批准和文件范围，拒绝跨项目预算。客户端不能通过该接口传入正式票或产生派发授权。
- **Desktop 断线**　工具目录过旧或 MCP 断开时，沿用原项目、任务、父摘要和切片，用 `dispatch --wave-dry-run` 预检原清单。先查实际回执。送达或停止状态不明时不得重发、换键或由前端代写。跨端交接仍须核实原租约和授权。
- **工作包波次的调度监督**　规则层逐事件检查，合法等待不触发模型，逾期漏派或无理由跳过免费候选进入疑点；重复派发、身份不符、预算耗尽、停止未证、执行或验证失败直接阻断。规则无法确定时返回证据不足；只读初筛用 S3、复杂异常交 S2，不能用 S1 内容票替代。未配置、未授权、无合格模型或超上限显式报未覆盖。相同事件不重复调用，跨问题共享波次额度；计数不随执行者、尝试或会话重置。模型仅提建议，纠正和暂停权保留在 Scheduler。
- **波次合并屏障**　波次在写回之前核对预期工作包与全部终态记录。停止未证明或记录不能可信归属时先隔离。原执行、写集、验证等门禁通过后才检查监督结论。受控回调接收独立摘要副本，只有明确通过才可以继续原有的回写前比较；异常、缺件和拒收均不可合并。监督事件按项目、批准版本、HEAD 和排序后的工作包及写集确定波次，同一波次的问题共享调用额度，重启或乱序不得刷新额度。
- **工作区审查中断**　对于 Scheduler 预选的新模式只读席，只有执行器以 `process_exited` 异常退出、确认进程已停止、没有有效结论、未取消且无其他否决时，才允许在原逻辑席位恢复一次。再次启动前核对项目策略和原写集锚点，排他登记恢复标记并保留失败凭据。失败归档不完整、证据不明或结果已存在时暂停。技术恢复与格式重试合计最多两次真实调用，不重新派发同组已返回的席位。
- **结论与漂移**　收件和验真按首个非空行及该角色的完整结论匹配。英文冒号后允许零或一个 ASCII 空格，保留原始输出摘要。批次回执用 `drift_reason` 区分 `snapshot_unavailable`、`head_changed`、`write_set_changed` 和 `outside_write_set_changed`。任一异常都阻止旧快照放行。应等写操作结束后在稳定快照上审查，不能只因审查对象外的文件有变就把本包的字节标为已变。
- **监督只读与意见闭合**：监督会话对源码与业务状态严格只读，仅输出只追加 `SupervisionOpinion`（种类 `advisory/blocking/escalation` 与生命周期 `open/resolved/retracted` 分轴）。实现者与集成者不得代签关闭 `blocking`；须由原审阅者或具名未参与修复的独立替补复核闭合。监督源池不可用时仅阻塞受依赖关键接收，无关工作继续。

## 4. 本域可否决验收判据（原 §11 #5、#13、#14、#17、#51）

- **#5**：CLI `exit 0` 但缺要求产物、假 PASS 文本、review 缺席或 review HEAD 陈旧均不能交付/接收。
- **#13**：独立监督席发现预置 `blocking` 后受影响接收被阻而无关切片继续；伪造 `resolved`、缺席监督或过期输入意见均不能放行。
- **#14**：同一监督输入只触发一次有效审查；并行意见追加不覆盖历史；纠错保留原文与反证链；换监督会话不重跑相同验证。
- **#17**：不改代码可新增自定义角色并绑定模板槽位；改名不改权，循环依赖/缺角色引用/不满足能力或独立性时拒派；停用与改配不篡改在途 attempt。
- **#51**：接收前从原件/HEAD/未闭合义务对账失败、有有效增量证据却无据全量重验、同一事实引用误计为独立审核票或旧状态退出当前视图却丢未闭合义务承接均不得接收。

## 5. 子域路由

- 工作流推荐与方案交叉评审：[workflow-and-plan-review.md](workflow-and-plan-review.md)
- 握手、续接、轮换与跨会话消息：[sessions-and-handoff.md](sessions-and-handoff.md)
