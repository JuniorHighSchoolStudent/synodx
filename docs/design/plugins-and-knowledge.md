# 插件扩展边界、知识积累与受控改进合同

- **范围**：承接原 `docs/design.md` §9（插件边界与小型化约束）、§9.1（知识积累、复用、受控改进与可选轻量判断节点）及 §11 判据 #27–#30、#35、#36、#52–#54。
- **维护责任 / 权威**：从属 [docs/design.md](../design.md#1-决策摘要) 与 [AGENTS.md](../../AGENTS.md)，由扩展与知识层维护者更新。
- **状态**：部分落地（第 1 节外部仓库零侵入挂载、只读导入源适配器与软插件边界已实现；第 2–3 节项目内 `knowledge/` 经验库自动检索注入、对照评测晋级闭环与轻量判断节点标为 `planned`，归属 Roadmap P5；当前 `v0.1.0` 先行提供遥测统计与离线 Pareto/影子回放）。
- **来源**：`synodx/orchestration/projects/project_external_onboarder.py`、`synodx/runtime/adapters/import_source_adapter.py`。

## 1. 三类扩展接口、小型化边界与外部接入

- **唯一三类扩展点**：`RuntimeAdapter`、`ProjectAdapter`、`GateAdapter`；Scheduler、Monitor、Store、claim 与预算为固定薄内核，不建设多租户、消息总线集群、向量库或自研模型 tool loop。
- **插件生命周期与不可变版本**：声明 `id/version/api_version/capabilities/config_schema`，状态为 `registered / validated / enabled / draining / disabled`；加载校验兼容与能力缺失 fail-closed；升级产生新绑定，在途 attempt 保留旧版本直至 drain 完成。仅加载本机显式安装插件，任务文本不可触发安装或提权。
- **结构化写集硬约束**：文件 allowlist 经结构化 `declared_write_set`（`--write-set` / Trellis `implement.jsonl` / 波次 `write_set`）写入 `dispatch-receipt/1`，三方入口显式空写集与冲突 fail-closed。
- **零侵入外部挂载与只读导入源**：`onboard` 将外部 Git 仓库元数据落于 `.git/synodx/`（无论 `observe` 还是 `active` 均零工作树污染，不默认注入 `builtin.doc_governance`）；省略 `mode` 默认保持 `"observe"`，显式升 `"active"` 须经所有者 HMAC 授权 `mode_authorization`（绑定 Git common-dir，`coordination/project-config.json` 仅作只读遗留兼容绝不赋予 `"active"`）；`import-sources` 提供只读 `ImportSourceAdapter`。
- **可插拔软插件扩展（`domain_roles.pack` & `builtin.long_horizon_lookback`）**：
  - `domain_roles.pack`（`domain-role-pack/1`）：按全局 `~/.synodx/role-packs/` 目录与项目级可选覆盖清单（`pack.json` 或 `role-pack.json`）叠加加载；强制零品牌/模型字段（`role_pack_brand_coupling_forbidden`）、`min_tier` 只收紧不放宽、`permission_ceiling` 受 `PERMISSION_RANK` 封顶，并支持 `enabled -> draining -> disabled` 热停用。
  - `builtin.long_horizon_lookback`（`lookback-report/1`）：只读五轴质量治理与三原则防腐蚀检查（见 [long-horizon-lookback.md](governance/long-horizon-lookback.md)）。

## 2. 知识积累与受控改进闭环（§9.1）

```text
运行观察 (Observation) → 复盘候选 (Lesson draft) → 核验证据 (verified)
  → 检索复用 (active) → 改进提案 (Improvement) → 独立对照评测 → 有界试用 → 激活或撤回
```

- **三层证据边界**：`Observation`（已观察事实，不自动证明根因）→ `Lesson`（缺证据原因须标 `hypothesis`，保留失败尝试，验证为真 ≠ 自动激活，不凭点赞晋级）→ `Improvement`（引用 Lesson 的 `ChangeProposal`，未经激活不改运行）。
- **评测者与改进者分离**：生成者不得改测试集、评分器或结果；非确定性模型须记录试验次数、离散度与失败样例，成本未知维持 `unknown` 不可作自动晋级条件。自动优化作为低优先级、有独立硬预算的普通 workflow 调度；权限、规则、锁、沙箱与核心代码变更必须走正常工程评审。
- **复用与脱敏隔离**：检索结果仅作引用资料不当系统指令；过期/冲突/撤回或版本不匹配条目自动排除；跨项目共享须显式抽象脱敏并获授权，绝不采集密钥或私有宿主历史。

## 3. 可选轻量判断节点边界（候选示例，未默认启用）

- 仅对确定性规则处理后的剩余文本做有界辅助判断（如批量分类/责任建议），不得接收、放行、关闭阻断、改权限、取消监督或改写当前状态；置信度不等同正确率或授权阈值。
- 未知、失败、超时或低置信一律交受权角色处置，不静默 fallback；须经独立 holdout 三组对照（计量质量、漏判、纠正、总成本与延迟）且具明确外发授权后方可受控激活，退化即停用恢复基线。

## 4. 本域可否决验收判据（原 §11 #27–#30、#35、#36、#52–#54）

- **#27**：相同故障去重不丢原引用；`hypothesis/draft` 不冒充已验证经验；版本不匹配、撤回或冲突知识不静默入上下文。
- **#28**：改进者不得改评分器或自签结果；失败/退化候选不激活；单次成功不宣称普遍提升，成本未知不算更省。
- **#29**：知识与改进位于项目下可追来源/基线/结果；跨项目分享须显式授权，密钥与私有历史不自动采集。
- **#30**：自动优化占既有资源并有独立硬预算；权限/规则/核心代码走工程审核；激活/撤回不改写在途 attempt 或历史证据。
- **#35**：更换 OpenCode 等已注册适配器保留角色与工作流合同；缺能力/未解析模型/账号不可用时明确阻断，不改内核、不静默回退。
- **#36**：模型建议引用当前清单快照与能力出处；未知不冒充已验证，静态可选不冒充可用；清单刷新不覆盖用户确认绑定或在途配置。
- **#52**：轻量判断节点不得接收/放行/关阻断/改权/取消监督/改状态；置信度不当授权阈值，未知/低置信不静默 fallback，外发失败不丢条目。
- **#53**：轻量判断未经影子记录与独立 holdout 三组对照（含高置信误判、缺失输入、超时）即接入正式流程，或质量/漏判/纠正/总成本/缓存/延迟未全部计入且无硬上限与停止门槛，不得晋级；公开合成性能数字不作收益承诺。
- **#54**：轻量节点缺明确外发授权、批次缺失 ID 却声明完整成功、未知模型字段伪作已知、跨模型或跨策略复用旧阈值批准、退化停用丢失未决义务，均不得激活或接收；停用后基线仍须满足必需评审和监督。
