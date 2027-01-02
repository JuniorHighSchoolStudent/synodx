<div align="center">

<h1>SynodX</h1>

<h3>装在本机的多 AI 编程协作管家与离线控制台</h3>

<p>
  把电脑上已登录的 <b>Claude Code</b>、<b>Codex</b>、<b>Gemini</b>、<b>Grok</b>、<b>OpenCode</b> 等 CLI 工具管成有分工的小团队：<br />
  临时隔离目录写代码 · 换别家大模型交叉审代码 · 后台进程卡死自动回收 · 代码改完自动体检架构与文档。
</p>

<p>
  <a href="#项目是干什么的">为什么需要 SynodX</a> ·
  <a href="#能做什么">6 项核心能力</a> ·
  <a href="#前置配置与审查席位设置"><b>前置配置与席位</b></a> ·
  <a href="#导入项目的两种方式"><b>免安装 / 安装导入</b></a> ·
  <a href="#如何验证与日常工作流"><b>如何验证</b></a> ·
  <a href="#系统架构与演进边界">系统架构</a> ·
  <a href="#统一-cli-命令速览">CLI &amp; MCP</a> ·
  <a href="#使用规则发布门禁与许可证">规则与许可证</a> ·
  <a href="docs/diagrams/index.html">架构图集</a>
</p>

<p>
  <sub>主线 <code>v0.1.0</code> 基于 Python 3.11+ 标准库（<b>零第三方运行依赖</b>），涵盖六层 **813** 个模块与 **32** 个统一 CLI 子命令。详见 <a href="docs/roadmap.md">实施路线</a> 与 <a href="CHANGELOG.md">CHANGELOG.md</a>。</sub>
</p>

<p>
  <img src="docs/diagrams/00-readme-hero.svg" alt="SynodX 多 AI 编程协作工作台全景" width="100%" />
</p>

</div>

---

## 项目是干什么的

在一台电脑上同时混用 Claude Code、Codex、Gemini、Grok 等多个 AI 编程工具时，开发者经常会踩到 **4 个真实痛点**：

| 平时混用多个 AI 工具的痛点 | SynodX 怎么帮你管起来 |
|---|---|
| **1. 同一个模型自写自审，顺着自己的盲区错下去** | 自动避开写代码的模型家族，换**另一家厂商的大模型**做代码评审与独立复核 |
| **2. 开多个终端并行改文件容易撞车，后台子进程还会偷偷卡死** | 写代码放进**临时 Git 工作树**锁定可改文件范围；看门狗盯住耗时与输出增长，假死自动清理整棵进程树 |
| **3. 多套订阅额度、免费池和付费池全靠手切，用超了才发现烧钱** | 集中管理各模型池开关，支持**免费额度优先试跑**、[欠费隔离与重探](docs/design/scheduler/probe-lifecycle.md) |
| **4. 代码天天迭代，`README`、架构图和 `docs/` 却慢慢腐烂失步** | 内置 `docs audit` 自动扫描代码分层、失效源码路径/行号、漏写模块和过期架构图 |

**核心定位**：SynodX 是运行在本机的多 AI 协作调度内核与离线工作台——不上传代码到第三方中转，直接复用本机已登录的 AI CLI，统一管理分阶段派发、异族评审、进程看门狗与文档自举。

---

## 能做什么

<table>
<tr>
<td width="33%" valign="top">

### 1. 实测摸清本机可用 AI 工具

按探测配置自动检查本机装了哪些 AI CLI、能只读审代码还是能改代码、模型属于什么规格，并将连通结果缓存 7 天，免去每次重复试探。

</td>
<td width="33%" valign="top">

### 2. 内容审核与过程监督分轨（拒绝自写自审）

内容审核全程使用纯 `REVIEW` 席（`s1_review_mode="dual_s1_or_mixed"`）：重大方案跑满异族双轮（优先 `2×S1`，短缺时 `1×S1+2×S2`）；L1 小包与 L2 合包支持 `free_s1_first`（优先零倍率异族 S1、其次 S2，禁付费 S1 溢出）；L3 最终快照执行 Lookback + S1 双轮。执行过程监督走「确定性规则（0 调用）→ S3 → S2」只读通道，不占内容票（S3/S2 自动升级标 `planned`）。

</td>
<td width="33%" valign="top">

### 3. 最低成本选路、task_id 逐次账本与工作树隔离

支持零容差最低成本组合（`free_first_weighted`、容忍带 `0.0`、关闭冗余零票顾问、高成本池限 `REVIEW`、L1/L2 `free_s1_first` 与 `rules_only` 零调用监督）。同一大任务从方案双审、版本 `supersedes`、波次拆包到工作区审查共用单一 `task_id`，`analytics --report` 输出去重后的**逐次调用与消耗明细**，严格区分项目倍率 `0.0` 与供应商美元四态成本（未知标 `unknown`）。

</td>
</tr>
<tr>
<td width="33%" valign="top">

### 4. 后台进程防卡死看门狗

同时盯着子进程的总耗时和磁盘输出是否还在继续增长；一旦发现后台 AI 命令假死挂起，立即连同整棵子孙进程树干净回收（`watched-exec`）。

</td>
<td width="33%" valign="top">

### 5. 本地离线控制台 + IDE MCP + 手机端查看

本地控制台支持 [synodx-remote](https://github.com/JuniorHighSchoolStudent/synodx-remote) 加密移动访问。`synodx mcp` 支持[在线发布和回滚](docs/runtime-adapters.md#6-常驻-mcp-的在线发布与回滚)。

</td>
<td width="33%" valign="top">

### 6. 架构与文档自动体检

一行 `synodx docs audit` 自动查出代码跨层违规引用、文档里的死链与失效源码路径/越界行号、新增子包或命令漏写，以及把未落地规划画进现行架构图的问题。

</td>
</tr>
</table>

---

## 前置配置与审查席位设置

SynodX 不捆绑厂商 SDK，也不托管 API Key。起步只需两步：**声明本机已安装的 AI 工具**（全局配一次），以及**设定项目的审查席位与最低成本策略**。

### 1. 模型发现与 CLI 启动模板（`~/.synodx/`，配一次全机通用）

系统按「项目 `<repo>/.git/synodx/` → 全局 `~/.synodx/`」顺序读取两份 JSON，可直接复制仓内现成模板改路径起步：

```bash
mkdir -p ~/.synodx
cp examples/model-probes.example.json ~/.synodx/model-probes.json
cp examples/turn-executors.example.json ~/.synodx/turn-executors.json
```

<table>
<tr>
<td width="50%" valign="top">

**① 模型发现规则 `~/.synodx/model-probes.json`**

告诉 SynodX 如何通过运行命令（`command`）或读本地文件（`json_file` / `text_file`）获取每个模型池（`pool`）的可用模型列表，自动识别所属厂商与规格档位（旗舰 `tier_s1`、主力 `tier_s2`、执行 `tier_e1..e3`）：

```json
{
  "schema": "model-probes/1",
  "tier_taxonomy_version": 2,
  "probes": [
    {
      "pool": "codex-pool",
      "source": {"kind": "json_file", "path": "~/.synodx/codex-models.json"},
      "parse": {"kind": "json_list", "list_key": "models", "id_key": "id", "label_key": "label"}
    },
    {
      "pool": "opencode-pool",
      "source": {"kind": "command", "argv": ["opencode", "models"], "timeout_sec": 15},
      "parse": {"kind": "lines_regex", "pattern": "^([a-zA-Z0-9._/-]+)$"}
    }
  ]
}
```

</td>
<td width="50%" valign="top">

**② CLI 启动模板 `~/.synodx/turn-executors.json`**

告诉 SynodX 怎么启动对应 CLI。分只读审代码（`"modes": ["ask"]`，**必须写明 `"declared_readonly": true`** 才能进审查席位和只读项目）与改代码（`"modes": ["work"]`）：

```json
{
  "executors": [
    {
      "pool": "codex-pool", "modes": ["ask"], "declared_readonly": true,
      "capability_boundary": {"tool_access": "readonly_repo", "execution_style": "interactive_tools"},
      "argv_template": ["codex", "exec", "--sandbox", "read-only", "-m", "{model}", "-C", "{project_root}", "-o", "{output_file}", "-"],
      "stdin_mode": "prompt", "output_mode": "output_file", "timeout_sec": 360, "idle_timeout_sec": 120
    },
    {
      "pool": "opencode-pool", "modes": ["work"], "declared_readonly": false,
      "argv_template": ["opencode", "run", "-m", "{model}", "--file", "{prompt_file}"],
      "non_interactive": {"argv": ["--no-interactive"]},
      "stdin_mode": "eof", "output_mode": "stdout", "timeout_sec": 600, "idle_timeout_sec": 180
    }
  ]
}
```

</td>
</tr>
</table>

> 命令占位符与完整协议见 [运行时接入约定](docs/runtime-adapters.md)、[model-probes 示例](examples/model-probes.example.json) 与 [turn-executors 示例](examples/turn-executors.example.json)。

### 2. 审查席位、过程监督与最低成本设置（`<repo>/.git/synodx/project-config.json`）

如 `00-readme-hero.svg` 右侧双轨与底部账本所示，SynodX 将**内容评审（纯 `REVIEW`）**与**过程监督（只读巡检）**物理分轨，并把同一大任务的全部调用聚合到单一 `task_id`：

| 关键配置项 | 最低成本推荐值 | 作用与边界（代码缺省见 [分层配置合同](docs/design/configuration.md)） |
|---|---|---|
| `s1_review_mode` | `"dual_s1_or_mixed"` | 重大方案跑满 R1+R2 纯 `REVIEW`：优先 `2×异族 S1`，缺第二席 S1 时切 `1×S1 + 2×异族 S2` |
| `routine_package_review_policy` | `l1/l2_tier_policy: "free_s1_first"`，单席 `1` | L1 小包与 L2 合包优先选零倍率异族 S1、其次 S2，阻断付费 S1 溢出；`l1/l2_allow_paid: false` 时未知费用不合格 |
| `advisory_seats_enabled` | `false`（`advisory_seat_count: 0`） | 关闭同源零票顾问自动伴随调用，消除 L1/L2 与波次审计的额外模型消耗 |
| `cost_balance_mode` / 容忍带 | `"free_first_weighted"`，容忍带 `0.0` | 免费 E3 优先试跑；`cost_tolerance_ratio=0.0`、`cost_tolerance_abs=0.0` 截断高价候选 |
| `pricing_catalog_path` | `".git/synodx/pricing-catalog.json"` | 绑定本地 `pricing-catalog/1` 定价目录，分离项目倍率 `0.0` 与供应商美元四态成本 |
| `plugin_configs.dispatch_supervision` | `mode: "rules_only"`，`allow_paid: false` | 每次派发先跑 0 模型调用的确定性规则检查，不消耗额外模型额度 |
| `pool_gates` / `pool_allowed_roles` | 高成本池限 `["REVIEW"]` | 按需启停源池，或将高成本池（如订阅受限池）仅用于正式 `REVIEW` 席 |

**先在下一节执行 `onboard --mode observe` 完成只读导入**，再用 `config preview` 预览选路影响后写入：

```bash
# 0. 只读导入目标仓库（配置与账本落入 <repo>/.git/synodx/，零工作树污染）
synodx onboard /path/to/repo --mode observe

# 1. 定义严格最低成本策略补丁（纯 REVIEW + L1/L2 零倍率 S1 优先 + 零容差 + 零调用规则监督）
PATCH='{
  "tier_taxonomy_version": 2,
  "s1_review_mode": "dual_s1_or_mixed",
  "advisory_seats_enabled": false,
  "advisory_seat_count": 0,
  "cost_balance_mode": "free_first_weighted",
  "ranking_preference": "cost_first",
  "cost_tolerance_ratio": 0.0,
  "cost_tolerance_abs": 0.0,
  "advisory_paid_cost_cap_ratio": 0.0,
  "routine_package_review_policy": {
    "enabled": true, "milestone_enabled": true,
    "min_formal_seats": 1, "milestone_min_formal_seats": 1,
    "l1_tier_policy": "free_s1_first", "l2_tier_policy": "free_s1_first",
    "prevent_routine_s1_spillover": true
  },
  "plugin_configs": {
    "dispatch_supervision": {"enabled": true, "mode": "rules_only", "allow_paid": false, "max_calls": 0}
  }
}'

# 2. 先预览选路影响，确认无误后写入项目配置
synodx config preview --project /path/to/repo --scope project --impact --patch-json "$PATCH"
synodx config set --project /path/to/repo --scope project --no-cas --patch-json "$PATCH"

# 3. 按大任务 task_id 查看汇总与逐次调用消耗明细（项目倍率 0.0 与美元四态成本分列）
synodx analytics --report --task-id <id> --project-root /path/to/repo
```

---

## 导入项目的两种方式

`onboard --mode observe` 默认只读，配置与台账置于 `<repo>/.git/synodx/`，零业务目录污染。启用隔离工作树写任务时用 `config set` 将 `mode` 升为 `"active"`（勿用 `onboard --force` 重建配置）。

<table>
<tr>
<td width="50%" valign="top">

### 方式一：免安装直接导入（零环境侵入）

核心包保持 `dependencies = []`，只要电脑装有 **Python `>= 3.11`**，拉下源码或用 `uvx` 就能直接导入现有项目：

```bash
git clone https://github.com/JuniorHighSchoolStudent/synodx.git
cd synodx

# Linux / macOS 免安装只读导入目标仓库
PYTHONPATH="$PWD" python3 -m synodx onboard /path/to/repo --mode observe
# Windows PowerShell 免安装只读导入目标仓库
$env:PYTHONPATH="$PWD"; python -m synodx onboard D:\work\repo --mode observe
# 或用 uvx 单行免克隆导入
uvx --from git+https://github.com/JuniorHighSchoolStudent/synodx \
  synodx onboard /path/to/repo --mode observe
```

免安装启动网页控制台或接进 IDE `stdio` MCP：

```bash
PYTHONPATH="/path/to/synodx" python3 -m synodx dashboard --project /path/to/repo
PYTHONPATH="/path/to/synodx" python3 -m synodx mcp --project /path/to/repo
```

</td>
<td width="50%" valign="top">

### 方式二：全局安装后导入（日常多项目推荐）

适合在多个业务仓库之间经常使用 `synodx` 命令行、控制台与 IDE MCP：

```bash
# 1. 独立环境安装（推荐 pipx；需自托管手机加密中继可装 ".[mobile-crypto]"）
git clone https://github.com/JuniorHighSchoolStudent/synodx.git
pipx install ./synodx

# 2. 只读导入你的业务 Git 仓库
synodx onboard /path/to/repo --mode observe

# 3. 需要启用临时隔离工作树改代码时，原地将 .git/synodx/project-config.json 切为 active
synodx config set --project /path/to/repo --scope project --no-cas --patch-json '{"mode":"active"}'
```

启动 `127.0.0.1` 离线控制台或配置到 IDE MCP：

```bash
synodx dashboard --project /path/to/repo
synodx mcp --project /path/to/repo
```

</td>
</tr>
</table>

---

## 如何验证与日常工作流

导入项目后，前两步验证**业务项目**已配通跨模型审查与隔离编码；后两步验证 **SynodX 自检（或启用文档治理插件的项目）**（无外部 CLI 见 [隔离样例操作指南](docs/isolated-pilot.md)）：

1. **验证业务项目的模型发现与跨家族审查席位是否就绪**：
   ```bash
   synodx project-status --project-root /path/to/repo --sync --format markdown
   ```
   看 `Ready exec pools`、`Ready readonly audit pools` 与 `Cross-family audit ready: True`。为 `False` 时检查只读池的 `declared_readonly: true`，并确认项目使用上一节的 `dual_s1_or_mixed`。

2. **验证业务项目换别家大模型审代码 &amp; 临时隔离工作树写代码**：
   ```bash
   # 对业务仓尚未 git commit 的改动发起跨厂商审查（自动排除作者模型家族）
   synodx dispatch --project-root /path/to/repo --working-tree-audit \
     --task-file review-brief.md --author-family google-gemini \
     --audit-purpose diff_review --write-set src/app.py

   # 在 active 模式下派外部模型到临时 Git Worktree 改代码，跑过业务项目自己的测试才写回主目录
   synodx dispatch --project-root /path/to/repo --ephemeral-worktree --sync-matrix \
     --task-file task.md --write-set src/app.py --verify-cmd "pytest -q"
   ```

3. **验证架构分层与文档防漂移自动体检（SynodX 自检 / 已启用 `builtin.doc_governance` 的仓库）**：
   ```bash
   synodx docs audit --root /path/to/synodx
   ```
   自动检查六层反向引用、函数/文件超长、死链与失效源码路径/行号、新增子包/CLI/MCP 漏写及过期架构图（外部业务仓默认未启用文档治理软插件，返回 `skipped_by_soft_plugin: true`）。

4. **验证 SynodX 自身开发回归单测与本地 Git 提交钩子**：
   ```bash
   python -m synodx verify --root /path/to/synodx --changed   # 按改动影响范围跑单测 + 架构与文档体检
   git -C /path/to/synodx config core.hooksPath .githooks    # 可选：启用 SynodX 仓内 pre-commit / pre-push 钩子
   python -m synodx verify --root /path/to/synodx --full     # 合入主线或发版前跑全量单测与全套门禁
   ```

---

### 确认目标后持续执行

先确认目标、架构与可写模块。Scheduler 每轮读取项目验收结果，只给当前缺口分配文件、执行者和验证器；模块内可增新文件，改删仍受授权约束，可在「任务」页查看阶段事件与暂停、恢复。

本地所有者经 `plan-review authorize-modules` 确认边界后，用 `--execute-approved` 启动后台进程；恢复按[工作包检查点](docs/design/scheduler/wave-dag-and-trellis.md#按工作包复用检查点)保留成果，仅按最新验收缺口拆包。参见[模块授权示例](docs/design/scheduler/wave-dag-and-trellis.md#授权模块与操作)与[按验收结果滚动拆包](docs/design/scheduler/wave-dag-and-trellis.md#按验收结果滚动拆包)。

## 系统架构与演进边界

<p align="center">
  <img src="docs/diagrams/01-architecture-overview.svg" alt="图 1 SynodX 目标产品架构与系统边界" width="100%" />
</p>

如上图（`01-architecture-overview.svg`）自上而下所示，三条接入面双向汇入**统一任务控制接口**，由唯一派发权威 **SynodX Scheduler** 读写双层零侵入存储（`~/.synodx/` 主机探测缓存与 `<repo>/.git/synodx/` 项目权威账本），并驱动方案讨论、分级执行、纯 `REVIEW` 成果审核及虚线并行的只读过程监督，最终落入**单向六层代码结构**（下层严禁反向导入上层，`docs audit` 与 `verify` 静态阻断）：

| 层级 | 包目录 | 负责什么 |
|---|---|---|
| **L1 运行时层** | `synodx/runtime/` | 按配置发现可用模型、实测读写连通性、启动外部 CLI / ACP 进程并统计 Token 用量 |
| **L2 策略层** | `synodx/policy/` | 合并全局与项目配置、控制模型池开关与免费优先选路、按不同厂商避嫌分配审查席位 |
| **L3 存储层** | `synodx/storage/` | SQLite 本地事务、多进程防抢写文件锁、可用模型记录、会话账本与花费台账 |
| **L4 编排层** | `synodx/orchestration/` | 并行任务编排、临时隔离工作树、编码前方案盲审、多项目排队、写任务审批与会话续接 |
| **L5 观测层** | `synodx/telemetry/` | 盯总耗时与输出增长的防卡死看门狗、回收假死进程树、执行时间线归集与临时文件清理 |
| **L6 入口与门禁层** | `synodx/interfaces/` | 32 个 CLI 子命令、`127.0.0.1` 控制台、24 个 MCP 工具、手机配对/加密中继与架构文档体检 |

<p align="center"><sub>
  架构图集（<a href="docs/diagrams/index.html">docs/diagrams/index.html</a>）：
  <a href="docs/diagrams/00-readme-hero.svg">图 0 全景</a> ·
  <a href="docs/diagrams/01-architecture-overview.svg">图 1 系统边界</a> ·
  <a href="docs/diagrams/02-design-principles.svg">图 2 三权与双轨</a> ·
  <a href="docs/diagrams/03-request-to-dispatch.svg">图 3 并发与验收</a> ·
  <a href="docs/diagrams/04-execution-and-handshake.svg">图 4 监督与握手</a> ·
  <a href="docs/diagrams/05-knowledge-loop.svg">图 5 P5 经验闭环</a> ·
  <a href="docs/diagrams/06-multi-agent-dag-and-watchdog.svg">图 6 账本与自举</a>
</sub></p>

### 当前已落地能力（`v0.1.0`） vs Roadmap 待落地规划

下表区分**当前可用能力**与**后续规划**（详见 [实施路线](docs/roadmap.md)）：

| 能力方向 | 当前已落地实现 | 待落地规划（未作为整套启用） |
|---|---|---|
| **团队与角色配置** | `~/.synodx/` + `.git/synodx/project-config.json` 分层配置、源池开关、角色白名单与异族席位规则 | 声明式 `team.yaml` 团队模板、常驻定时触发器与第三方插件 SDK（P4） |
| **统一任务工作台与审监分轨** | 纯 `REVIEW` 席 `dual_s1_or_mixed`、L1/L2 `free_s1_first` 单审与 `rules_only` 零调用确定性规则监督 | 工作台四区共用游标视图、S3/S2 自动分级升级、预授权自动推进与跨端自动租约换代（`planned`） |
| **大任务 `task_id` 逐次账本** | 单一 `task_id` 跨方案双审/`supersedes`/拆包/波次/审核自动继承，`analytics --report` 输出去重逐次调用与四态成本明细 | 控制台任务页内嵌成本区与实时事件游标联动（`planned`） |
| **角色协同与交接** | 多端 MCP 显式握手账本（`.git/synodx/handshakes/ledger.json`）、Trellis 只读进度、`plan-review` 盲审、工作区异族审查与 `session` 接力 | 终态会话与握手超保留窗口自动折入历史归档视图（P4） |
| **花费统计与经验积累** | 耗时/Token/花费台账、欠费冷却与重探、`analytics` 离线策略对比回放 | 项目内 `knowledge/` 经验库自动沉淀检索、固定评测集对照验证与自动晋级闭环（P5） |
| **架构与文档防腐烂** | `docs audit` / `verify` 自动检查六层依赖、死链、失效源码路径/行号、子包/CLI/MCP 漏写与架构图真实性 | 跨多周期的长程模块完整度半自动复盘草案（P4） |

---

## 统一 CLI 命令速览

通过 `synodx <子命令>`（或免安装 `python -m synodx <子命令>`）调用 **32** 个统一 CLI 子命令，并通过 `synodx mcp` 提供 **24** 个 `stdio` MCP 工具：

<details open>
<summary><b>32 个 CLI 子命令分组速查表</b></summary>

| 分类 | 子命令 | 用来做什么 |
|---|---|---|
| 探测与开关 | `discover` · `allocate` · `pool-gate` | 实测本机 AI 工具与模型规格、试算执行与审查席位、校验或导出独立池开关策略文件 |
| 派发与评审 | `dispatch` · `audit-wave` · `plan-review` | 派发隔离工作树任务或未提交代码跨模型审查、并发多席评审、编码前盲审方案 |
| 桥接与统计 | `acp-exec` · `patch-apply-exec` · `analytics` | 经 ACP 协议调外部 Agent、安全应用补丁、查看花费统计与候选策略回放 |
| 看门狗与验证 | `watched-exec` · `gc` · `verify` · `lookback` | 防卡死运行后台命令、清理过期临时文件、执行增量或全量测试与门禁、运行五轴长程回头看与三原则质量审计 |
| 配置与接入 | `config` · `onboard` · `import-sources` | 查看/预览/修改分层配置、零侵入只读挂载 Git 仓库、只读索引本地历史会话 |
| 文档与状态 | `docs` · `project-status` | 自动体检架构与文档同步度及收口、查看或 `--sync` 刷新各池与跨模型审查就绪态 |
| 会话与控制台 | `session` · `inbox` · `dashboard` · `mcp` | 长会话接力续接与跨会话传信、多项目待办确认、启动离线控制台或 IDE `stdio` MCP |
| 手机与中继 | `pair` · `voice` · `relay` | 扫码配对手机端审批、本地优先语音转任务草稿、自托管端到端加密盲中继 |
| 隔离演示样例 | `init` · `run` · `status` · `pause` · `resume` · `serve` · `resources` | 免外部大模型初始化独立演示库、步进、查状态、暂停恢复、预览与清点资源 |

</details>

<details>
<summary><b>24 个标准 <code>stdio</code> MCP 工具速查表（<code>synodx mcp</code>）</b></summary>

| MCP 工具名 | 用途（支持传 `project_root` 或 `project_id` 定位仓库） |
|---|---|
| `coop_self_host_status` · `coop_status_snapshot` | 查询（可传 `sync`）模型池可用性、欠费冷却与跨模型审查就绪度；读池开关与文档体检快照 |
| `coop_review_plan` · `coop_review_working_tree` · `coop_verify_changed` · `coop_dispatch_wave` | 对多文件/架构方案自动跑满两轮异族双审（R1 盲审 + R2 交叉互评，强制对标社区 + OpenAI/Google/Anthropic/DeepSeek 最新技术先验）；对未提交 `write_set` 调起异族代码审查；跑增量单测与门禁；按声明波次清单并行派发隔离工作树 WP 并在验证通过后原子合入 |
| `coop_session_register` · `coop_session_rotate` · `coop_session_preflight` · `coop_trellis_status` | 免命令行登记窗口模式；会话到寿原子轮换并生成 `<=4KB` 干净接力包；开新窗前执行四维活动会话与写锁防冲突预检；查 `.trellis/` 进度 |
| `coop_handshake_offer` · `coop_handshake_inbox` · `coop_handshake_transition` · `coop_handshake_wait` | 按角色或目标模式发握手单；查信箱与锁写集跃迁；基于落盘事件流零 LLM Token 阻塞等待握手或收口完成确认 |
| `coop_handoff_pack` · `coop_session_chain_arm` · `coop_session_chain_watch` · `coop_lookback_audit` | 生成 `handoff-pack/1` 干净续接交接包；声明式挂载 `session-chain/1` 自动续派链与有界单次轮询（`<= 300s`）；执行只读五轴回头看与三原则质量审计 |
| `coop_pool_gate` · `coop_onboard_project` · `coop_docs_audit` | 查询或开关模型池；检查或只读导入项目；执行架构分层与文档防漂移体检 |
| `coop_config_get` · `coop_config_preview` · `coop_config_apply` | 读取当前生效配置；预览配置改动对席位的影响；带版本校验安全写回配置 |

</details>

---

## 使用规则、发布门禁与许可证

### 1. 日常使用安全规则

| 维度 | 行为承诺与红线 |
|---|---|
| **默认只读零打扰** | 控制台默认只监听本机 `127.0.0.1`；外部项目首次 `onboard` 默认 `observe` 只读且状态全在 `.git/synodx/`，未手动切为 `active` 绝不改业务文件 |
| **宁可报错也不暗箱替换** | 模型池被停用、额度用尽或凑不齐非作者审查席位时直接报错停下，**绝不在后台偷偷换成同厂商/低规格模型，也绝不私自放宽写权限** |
| **凭据与隐私红线** | 只复用本机已登录 CLI，不上传密钥；向公开仓提交内容时严禁带入个人域名、私服地址、账号密钥、本机绝对路径或运行期日志 |

### 2. 开发提交与发版四级门禁

运行 `python -B -m tests.performance` 可[单独验证性能与超时配置](docs/design/governance/testing-and-ci.md#4-功能验收运行超时与性能回归)。

核心包维持 `dependencies = []`（修改 `frontend/` 后须执行 `cd frontend && npm ci && npm run build` 同步静态资源），禁止用 `--no-verify` 跳过检查（详见 [AGENTS.md](AGENTS.md) 与 [测试与 CI 规范](docs/design/governance/testing-and-ci.md)）：

| 级别 | 触发时机 | 必过检查 |
|---|---|---|
| **L0 提交** | `git commit`（`git config core.hooksPath .githooks`） | `python -m synodx verify --changed` 跑受影响单测与架构/文档自动体检 |
| **L1 PR** | `git push` 及 PR | 跨平台增量单测、前端构建产物同步、`wheel`/`sdist` 打包洁净度 |
| **L2 主线** | 合入 `main` / `full-ci` | `python -m synodx verify --full` 全量单测、全套门禁与浏览器端到端测试 |
| **L3 发版** | 打版本 Tag 前 | `pip install --no-deps` 离线安装冒烟、与 [synodx-remote](https://github.com/JuniorHighSchoolStudent/synodx-remote) 加密联调、更新 [CHANGELOG.md](CHANGELOG.md) |

### 3. 许可证规则（`MITNC-1.1` / Source-Available）

采用 **`MIT + No Capture License (MITNC-1.1)`**（SPDX：`LicenseRef-MITNC-1.1`），法律条文以 [LICENSE](LICENSE) 为准：

- **个人、科研与普通企业商用等同 MIT**：保留版权声明与 `LICENSE` 即可免费使用、修改、私有部署、集成与商用；日常把代码发给第三方 AI 辅助编程不受限。
- **禁止“不对称封锁型”大模型方抓取训练（No Capture）**：抓取公开代码训练通用基础大模型却对公众封锁合法科研/软件/防御安全能力（且未开源对应模型权重）的机构属“被排除方”，禁止抓取、训练、蒸馏、评测或使用本项目。

---

## 文档与深入阅读导航

| 你想了解什么 | 权威入口 |
|---|---|
| 模型发现、CLI / ACP 启动配置与现成模板 | [运行时接入约定](docs/runtime-adapters.md) · [model-probes 示例](examples/model-probes.example.json) · [turn-executors 示例](examples/turn-executors.example.json) |
| 跨模型审查席位、缺席策略与全部配置项说明 | [分层配置合同](docs/design/configuration.md) · [角色分离与法定人数](docs/design/collaboration/index.md) |
| 暂未安装外部大模型 CLI 时的本机离线演示 | [隔离样例操作指南](docs/isolated-pilot.md) · [草案配置示例](examples/executor-profile.proposed.yaml) |
| 产品全局设计、六层边界与 22 份模块说明 | [产品设计总纲](docs/design.md) · [多端 Desktop × Trellis 握手合同](docs/design/collaboration/desktop-trellis-handshake.md) · [架构图表索引](docs/diagrams/index.html) |
| 当前已落地进度、P4/P5 待落地规划与历史记录 | [实施路线](docs/roadmap.md) · [变更日志](CHANGELOG.md) · [历史切片归档](docs/roadmap-archive.md) |
| 代码贡献规范与四级测试门禁 | [AGENTS.md](AGENTS.md) · [测试与 CI 规范](docs/design/governance/testing-and-ci.md) · [CLAUDE.md](CLAUDE.md) |

项目仓库：[JuniorHighSchoolStudent/synodx](https://github.com/JuniorHighSchoolStudent/synodx)
