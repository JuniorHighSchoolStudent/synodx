# 角色分离、法定人数与独立审监合同

- **范围**：承接原 `docs/design.md` §4.1（角色完全可配置）、§4.2（可选阶段职责模板）、§7.4（评审和接收）、§7.5（独立监督者）、0 票权顾问席法定边界与 §11 判据 #5、#13、#14、#17、#51。
- **维护责任 / 权威**：从属 [docs/design.md](../../design.md#41-角色完全可配置) 与 [AGENTS.md](../../../AGENTS.md)，由协作治理层维护者更新。
- **状态**：有效。新版主线是纯 `REVIEW` 内容评审加独立执行过程监督。`2R+1S`、`SUP` 与 `advisory_plus_1r1s` 只留在旧合同兼容分支（`legacy`）。
- **来源**：`synodx/policy/quorum/family_quorum_policy.py`、`synodx/policy/quorum/audit_quorum_replacer.py`、`synodx/policy/quorum/dispatch_quorum.py`、`synodx/policy/config/layered_config_manager.py`、`synodx/policy/config/config_schema_and_merge.py`、`synodx/policy/config/config_governance_digest.py`、`synodx/orchestration/projects/project_external_onboarder.py`。
- **图示**：[请求到派发](../../diagrams/03-request-to-dispatch.svg)、[执行与握手](../../diagrams/04-execution-and-handshake.svg)。选路键见 [configuration.md](../configuration.md)。

## 1. 新版主线：内容评审与执行过程监督

两套席位不混用。0 票权顾问不替代正式票。新项目写入 `s1_review_mode="dual_s1_or_mixed"`（`external_onboard_publish.py`）。缺字段的旧配置视为 `legacy`，已有显式值保持。

| 车道 | 新版主线 | 不做什么 |
|---|---|---|
| 内容评审 `REVIEW-*` | 重大方案优先 2×异族 S1；只剩一席合格 S1 时为 1×S1+2×S2 | 三席都是纯 `REVIEW`，不占监督票 |
| L0 | 每次变更的确定性验证 | 不占模型席 |
| L1 常规小包 | 单名异族正式审核（支持 `free_s1_first` 零倍率 S1 优先 → S2） | 不重审架构，禁付费 S1 溢出 |
| L2 阶段合包 | 单名异族深审（支持 `free_s1_first` 零倍率 S1 优先 → S2） | 不靠标签单独升档，禁付费 S1 溢出 |
| L3 最终快照 | Lookback + 异族 S1 双轮 | 未达标即停，提交一次裁决 |
| 执行过程监督 | 规则检查（零模型，已落地）→ 疑点交 S3 → 复杂异常交 S2 | S3/S2 自动分级按批次验收（`planned`） |

- **内容评审**：`dual_s1` 必须两名异族 S1。`dual_s1_or_mixed` 先找这一对；只有家族池不足（`insufficient_cross_family_audit_pool` 或 `insufficient_distinct_audit_families`）才改 `REVIEW-1`=S1、`REVIEW-2/3`=S2。缺任一必需席，或没有任何合格 S1，就暂停。作者家族排除。正式席 `origin_family` 两两互斥。同源顾问与调度监督都不投内容票。`REVIEW-1` 必须是 S1；原家族其他合格模型可接替，账本保留初选 `s1_family`。细节见 [workflow-and-plan-review.md](workflow-and-plan-review.md)。
- **L1/L2 单席与档位策略**：在 `dual_s1` 或 `dual_s1_or_mixed` 模式下，即使项目保持 `audit_quorum_shortage_strategy="strict_hold"`，显式设置 `min_formal_seats=1` / `milestone_min_formal_seats=1` 仍直接启用单席正式 `REVIEW`（仅 `legacy` 兼容模式在 `strict_hold` 下抬回至少 2 席）。`l1_tier_policy` 与 `l2_tier_policy` 支持 `free_s1_first`（优先零倍率异族 S1、其次 S2，阻断付费或未知费用 S1）、`s2_only`、`free_s1_only` 与 `legacy`；`l1_allow_paid=false` / `l2_allow_paid=false` 时未知费用候选一律判为不合格。
- **执行过程监督**：顺序固定为确定性规则、S3 轻量、S2 深度。监督模型 `declared_readonly=true` 且 `tool_access="none"`，不改代码、不重派、不投内容票。监督事件不递归触发监督。只有 Scheduler 可在权限、预算和次数内纠正或暂停，默认最多自动纠正一次。未配置、未授权、无合格模型或超上限时显式未覆盖，不得显示监督已完成。`rules_only` 只跑规则。`allow_paid=false` 只拒绝倍率不是有限 `0.0` 的席，符合门槛的免费只读席仍可入选（`dispatch_wave_supervision.py`）。
- **严格最低成本推荐组合**（显式声明，不是代码缺省）：`dual_s1_or_mixed` + 关闭伴随顾问（`advisory_seats_enabled=false`）+ `free_first_weighted` + 两条成本容忍 `0.0` + 高成本池限 `["REVIEW"]` + 项目级 `0.0` 倍率池与 `pricing-catalog/1` + L1/L2 单席 `free_s1_first` 且 `prevent_routine_s1_spillover=true` + `dispatch_supervision` 取 `rules_only`、`allow_paid=false`。键义见 [selection-and-cost.md](../scheduler/selection-and-cost.md)。

## 2. 角色可配置与独立性

- **角色 ID 不是内核枚举**。增删改与归档只走配置。角色名不授予权限，角色 prompt 不决定验收。配置只作用于新 attempt。
- **独立性看审查对象**。方案作者不自动成为每个下游包的作者。合包取责任主体并集。审查范围含原方案时再次排除原方案作者。归属不明则暂停。
- **正式席身份**：每个 `REVIEW-*` 须有独立 `actor/attempt/session`，并与全部作者及同轮其他正式席家族互斥，且满足 `audit_role_min_tiers`。对称 3+3 为 `tier_s1 > tier_s2 > tier_s3`，对齐 `tier_e1 > tier_e2 > tier_e3`，`tier_taxonomy_version: 2`。
- **代际迁移**：未声明版本的历史配置、补丁、缓存与回执按 v1 一次映射（`tier_s -> tier_s2`、`tier_s2 -> tier_s3`），旧弱档不得隐式提权。已冻结回执不改写。新回执写 `tier_taxonomy_version: 2`。
- **可选阶段模板**：产品、工程、体验、实现、审查、QA、发布与复盘按任务激活。QA 或审查修复使旧票失效。上游设置不得降低本仓审核门槛。

## 3. 旧合同兼容分支（`legacy`）

`s1_review_mode="legacy"`（含缺字段）仍走旧法定人数。它不是新版推荐默认。新版纯评审路径仅当模式为 `dual_s1` 或 `dual_s1_or_mixed`，且 `quorum_min_reviewers<=2`、`quorum_min_supervisors<=1`。抬高这两项下限后，新版路径不启用。

| 兼容项 | 代码仍在的约束 |
|---|---|
| 人数常量 | `quorum_min_reviewers=2`、`quorum_min_supervisors=1`（旧称 `2R+1S`）；低于下限报 `quorum_invalid` |
| 可加高 | 可配 `3R+2S` 等；缺角色、类型非法或低于下限均拒绝 |
| 短缺策略 | 默认 `audit_quorum_shortage_strategy="strict_hold"` |
| `advisory_plus_1r1s` | 同源旗舰作 0 权重顾问，不降级档位 |
| `advisory_plus_2r1s_degraded` | 只降级 `REVIEW` 到 `tier_s2`/`tier_e1`，拒绝 `tier_s3`；`SUP` 不降级 |
| 顾问开关 | 默认开启 1 席、`voting_weight: 0`；`advisory_seats_enabled:false` 时常规与短缺顾问都拒派 |
| 单席 L1/L2（`legacy`） | 仅 `legacy` 模式下受 `strict_hold`/`hold` 与嵌套 `on_disagreement` 限制，`strict_hold` 抬回至少 2 席；新版 `dual_s1*` 不受 `strict_hold` 抬席限制 |
| 旧 `major` | 保持完整下限与 `REVIEW+SUP`；`SUP` 不替代新版内容评审 |
| 付费顾问帽 | 缺省 `advisory_paid_cost_cap_ratio=0.20`；推荐组合写 `0.0` 即只用免费顾问 |

- `advisory_seats_explicit` 不是配置字段，raw 层伪造报 `unknown_config_field`。相同治理摘要在顾问缺省开关切换前后语义不同，须结合 `base_commit` 解释。
- 活动短缺若仍要求顾问，至少一席同源 `tier_s1` 且票权为 0。工作区入口在顾问关闭时拒派显式 `ADVISORY-*`。
- 旧审批、旧回执不跨策略复用，也不按新档位重解释。

## 4. 接收、监督闭合与任务控制

- **交付对账（§7.4）**：交接含 `WorkRef`、`base_commit`、`task_head`、`receiving_ref`、改动路径、验证回执、未闭合项与恢复点。HEAD 或相关输入变化使旧评审失效。无回复不是同意。
- **独立监督五项（§7.5）**：进程名 `coordinator`，语义角色 `supervisor`。核查是否推向出口、是否越过唯一写边界、是否漏验或重复计算、是否放宽范围或判据、通过与关闭是否有原件和独立资格。
- **意见闭合**：监督会话只追加 `SupervisionOpinion`（`advisory/blocking/escalation` × `open/resolved/retracted`）。实现者与集成者不得代签关闭 `blocking`。须由原审阅者，或未参与修复的具名独立替补闭合。监督源池不可用时只阻塞受依赖的接收，无关切片继续。
- **规则层**：合法等待不叫模型。逾期漏派或无理由跳过免费候选进入疑点。重复派发、身份不符、预算耗尽、停止未证、执行或验证失败直接阻断。规则不能确定时返回证据不足。同一事件不重复调用，额度按波次共享，不随执行者或会话重置。
- **结论漂移**：批次回执用 `drift_reason` 区分 `snapshot_unavailable`、`head_changed`、`write_set_changed`、`outside_write_set_changed`。任一异常都阻止旧快照放行。
- **任务控制**：`POST /api/v1/scheduler/feature-command` 与 `GET /api/v1/scheduler/feature` 只记录意图和进度，不传入正式票，也不产生派发授权。父方案绑定、跨提交继承与波次合并见 [wave-dag-and-trellis.md](../scheduler/wave-dag-and-trellis.md)。

## 5. 本域可否决验收判据（原 §11 #5、#13、#14、#17、#51）

- **#5**：CLI `exit 0` 但缺要求产物、假 PASS 文本、review 缺席或 review HEAD 陈旧均不能交付/接收。
- **#13**：独立监督席发现预置 `blocking` 后受影响接收被阻而无关切片继续；伪造 `resolved`、缺席监督或过期输入意见均不能放行。
- **#14**：同一监督输入只触发一次有效审查；并行意见追加不覆盖历史；纠错保留原文与反证链；换监督会话不重跑相同验证。
- **#17**：不改代码可新增自定义角色并绑定模板槽位；改名不改权，循环依赖/缺角色引用/不满足能力或独立性时拒派；停用与改配不篡改在途 attempt。
- **#51**：接收前从原件/HEAD/未闭合义务对账失败、有有效增量证据却无据全量重验、同一事实引用误计为独立审核票或旧状态退出当前视图却丢未闭合义务承接均不得接收。

## 6. 子域路由

- 工作流推荐与方案交叉评审：[workflow-and-plan-review.md](workflow-and-plan-review.md)
- 握手、续接、轮换与跨会话消息：[sessions-and-handoff.md](sessions-and-handoff.md)
