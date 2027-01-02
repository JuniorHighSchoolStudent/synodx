# 运行时与模型扩展约定

- **范围**：定义 `RuntimeAdapter`、`ExecutionProfile`、跨用户客观能力发现、ACP/结构化 CLI 传输、无头子进程防挂起看门狗与声明式执行器接入合同。
- **维护责任 / 权威**：从属 [docs/design.md](design.md) 与 [AGENTS.md](../AGENTS.md)；隔离样例与各切片验收/合入状态以 [实施路线](roadmap.md) 及 [CHANGELOG.md](../CHANGELOG.md) 为准。
- **状态**：完整接入设计合同（已合入主线的有界组件覆盖六层 **854** 个模块与 **32** 个统一 CLI 子命令；完整通用插件适配器持续演进）。
- **来源**：[docs/design.md](design.md#41-角色完全可配置)、[docs/design/configuration.md](design/configuration.md)、[docs/design/scheduler/probe-lifecycle.md](design/scheduler/probe-lifecycle.md)。

## 1. 分离的配置维度

| 维度 | 职责 |
|---|---|
| Role | 目标、输入输出、允许职责与独立性要求 |
| ExecutionProfile | 绑定 runtime、provider/model、预算、权限及账号组 |
| RuntimeAdapter | 某类 agent 的启动、协议、事件、取消、恢复与能力探针 |
| ProjectAdapter | 项目事实、任务引用、工作目录及原证据位置 |
| GateAdapter | 项目原验证命令、验收条件与接收入口 |

原生模型网关由宿主 agent 管理时，profile 可不单列 provider；需显式 provider 的宿主保留完整命名空间。适配器负责映射而不强行改写模型 ID 格式；新增 profile 不新增角色类型，新增 runtime 不改工作流拓扑。

## 2. 执行与审监角色的声明式策略绑定

`Role → ExecutionProfile → RuntimeAdapter` 完全由三层配置与用户策略声明（见 [configuration.md](design/configuration.md)），通用内核与接入规范严禁预设固定厂商或默认推荐模型。

- **客观事实探针（`discover`）**：核对本机已安装运行时版本、受支持协议参数（如 `--acp`、结构化事件流、推理档位与会话恢复）及结构化语义错误（`is_error` → `semantic_probe_error`），中立保留 `model_source`（`official` / `custom`）、`observed_model_id` 与 `invocation_mode`。
- **静态目录 ≠ 可用凭证**：帮助文档或目录列出某模型 ID 仅代表宣告或目录可见，不证明已登录、配额充足或满足质量；执行前须核对分层能力证据与 `pool_gates` 启停门禁，停用池或能力不足时 fail-closed 阻断，严禁静默回退到其他模型。
- **推理档位与多池共享**：`compile_model_invocation_params` 对 `supported_efforts`（`low` / `medium` / `high` / `xhigh`）执行 fail-closed 校验，禁止静默吞参数。共享同一后端套餐池（`backend_pool_id` / `account_group`）的不同模型 profile 须保持独立 `actor/attempt/session` 身份，共同计入该池 AIMD 并发上限、停用门禁与 `pool_usage_weights`。

## 根据配置清单与能力推荐

操作模式（`ask` / `work`）与模型档位解耦：按当前池执行器声明与项目策略识别问答、离线打包与隔离写入等可用能力，再按具体模型、操作模式、执行器指纹及有效期核验证据（分层证据与 TTL 契约见 [probe-lifecycle.md](design/scheduler/probe-lifecycle.md)）。同一模型可具备多种调用方式，但只读成功不能替代隔离写入验证，打包补丁通道操作范围仍以适配器声明为准。

- **目录发现边界**：`RuntimeAdapter` 从宿主正式模型目录、配置 schema 或 ACP `configOptions` 发现候选项；缺少发现接口时允许用户显式登记并标手工来源。不扫描私有账户文件，不猜测 model ID，不按名称相似合并不同 provider 条目。
- **执行身份回执**　选席的 `model` 代表请求的型号，探测证据仅说明当次探测的结果。每次执行从该次运行时结果保留 `execution.observed_model_id`，即使未指定验证命令也应保留。缺失、非字符串或空白时记为 `unknown`，不得从选席或历史探测补值。已报告但不匹配的型号仍按原门禁拒收。验证命令返回成功只证明测试结果，不补足执行身份。
- **诚实快照语义**：目录快照记录 runtime/version、provider/model ID、可选参数、来源、观测时间与有效期，区分「宿主列出」「账号可用」与「实际调用已验证」。账户或网络不可达标 `unknown`，目录过期时刷新或提示确认，绝不显示虚假绿色状态。
- **证据驱动推荐**：先过滤角色必需能力、权限、预算、平台与输出合同，再比较适用实测证据与用户偏好；未知指标保留 `unknown` 不填零，缺质量数据时只输出可行候选与待验证项。推荐仅生成候选与切换影响，不静默改变 active profile 或在途 attempt。

## 3. 通用适配器接口与准入合同

以下固定通用接口语义；现有主线承接限定有界子集，不能将局部 CLI/ACP 桥接视为全部通用插件 API 已交付：

- `probe`：获取版本与能力，严格区分 `supported`、`unsupported`、`unknown`。
- `start`：接收已授权 attempt、工作目录、profile、输入与预算，返回精确进程/会话身份。
- `events`：输出规范化进展、权限等待、工件、usage 与终态事件；不将原始 token 流等同有效进展。
- `cancel`：递归停止本 attempt 进程树并举证，不终止用户已有无关进程。
- `recover`：核对原会话与进程；原生恢复不可用时不得假装续接，改为受控新 attempt 或人工接管。

接入准入须实测：正常退出与缺工件、结构化事件、取消与进程树清理、权限等待、恢复或明确不支持、错误/额度/认证状态、实际模型标识、未知成本、Windows 路径及 UTF-8。声明式配置禁止注入任意 shell 命令，参数须结构化传递。

## 4. 已合入主线的有界运行时组件

以下组件已合入本地主线 `main`（精确交付与验证证据见 [实施路线](roadmap.md) 与 [CHANGELOG.md](../CHANGELOG.md)）：

- **跨用户环境发现与三级配置回退**：`runtime_environment_discovery.py` 的 `resolve_runtime_executable` 支持裁剪 `PATH` 与额外 shim 目录，`discover_user_environment` 采集分层证据并将异常配置归入 `quarantined_profiles`；`runtime_model_probe.py` 支持项目级 → `~/.synodx/model-probes.json` → 主项目缓存三级只读回退与 24h 目录缓存。
- **声明式执行器档案与能力边界（`dispatch_executor_profile.py`）**：支持项目级 `.git/synodx/turn-executors.json` → `~/.synodx/turn-executors.json` 回退；`load_turn_executors` 强制校验 `declared_readonly` 为布尔值（`observe` 只读项目拒绝未声明执行器）；`ask`/`work` 能力边界诚实区分 `tool_access`、`execution_style` 与 `sensitive_read_isolation`（详参 [audit-capability-routing.md](design/scheduler/audit-capability-routing.md)）。
  - 客户端中介只读证明（`readonly_fs_mediation`）：拒绝 `--agent-profile` 中 `dontAsk`/`bypassPermissions`/`auto` 绕过模式，且须匹配 `synodx/**/*.py` 与绝对路径后端可执行工件 SHA-256 及项目本地未过期指纹证明。
- **ACP v1 与只读补丁桥接（`acp-exec` / `patch-apply-exec`）**：`acp_exec_bridge.py` 提供品牌中立 ACP v1 JSON-RPC over stdio 探测、流式执行、权限仲裁、精确 `observed_model_id` 与结构化 Token 用量提取（`runtime_usage_extractor.py`）；`patch-apply-exec` 承接只读模型的结构化补丁受控落地。
- **ACP 只读预算权限仲裁原语（`acp_usage_catalog.py` / `acp_tool_policy.py`）**：`normalize_readonly_budget_limit` 严格保留显式 `0` 并拒绝 `bool`/负数/非整数；`select_permission_outcome` 在粘滞熔断（显式 `circuit_broken=True` 或 `stats.readonly_budget_circuit_broken=True`）时跨 `policy` 无条件返回 `cancelled` 且零文件系统访问。
- **ACP 预算启用期非持久拒批与零目录扫描**：启用只读预算时，全部拒批出口仅选 `reject_once` 否则 `cancelled`（绝不选 `reject_always`），放行仅选 `allow_once`（绝不回退 `allow_always`）；字节预算下零 `os.scandir` 拒绝未计量目录搜索、非 `read`、无路径、缺失 `workspace_root` 与目录读取，并如实标注 `readonly_byte_budget_enforcement="client_fs_return_bytes_only"`。
- **ACP 客户端单调预算账本与代际有界取消收尾（`acp_client_{requests,session,transport}.py`）**：`run_prompt()` 暴露 `max_readonly_{tool_calls,return_bytes}`、`prior_readonly_{tool_calls,return_bytes}` 与 `cancel_drain_timeout_sec`；维护独立不可撤销单调账本（标准无 ID `fs/read_text_file` 保守独立计费，可选 `toolCallId` 为运行时兼容扩展），截断或恰好达字节上限同步置三处字节耗尽锁存（跨 `close()` 零 FS 返 `cancelled`）。
- **ACP 熔断看门狗与未确认取消禁复用**：权限与直连 `fs/read_text_file` 连续超限超 3 次即锁存代际熔断并启看门狗（捕获 `OSError`/`ValueError` 记诊断），仅无 `error` 且具备合法 ACP v1 `stopReason`（`cancelled` 或终态枚举）的原响应确认复用；超时、`eof`、同 ID `error` 或缺失 `stopReason` 一律置未确认（`close()` 跳过 `session/close` 直接有界终止，下轮 `run_prompt()` 抛 `session_unconfirmed_after_cancel`），本轮恒抛不可重试 `readonly_budget_circuit_broken`。
- **ACP CLI 预算透传与权限范围（`acp-exec`）**：`--max-readonly-{tool-calls,return-bytes}` 按 `is not None` 保留显式 `0` 并拦截非法入参（退出码 `2`、错误码白名单），仅在 `--permission-policy allow_readonly` 下约束客户端仲裁操作（字节限额仅计客户端 `fs/read_text_file` UTF-8 返回字节；`deny_all`/`allow_all` 诚实上报 `"unconfigured"`）。
- **ACP 桥接单次快照与跨重试预算守恒（`acp_exec_bridge*.py`）**：`run_acp_turn` 单次读取不可变 `last_turn_stats` 快照贯穿计量校验、`acp-exec-result/1` 9 项遥测与跨 `capacity_retries` 守恒；截断/达上限时粘滞锁存饱和下轮 `prior` 而信封保留真实累计字节，模糊 0 字节耗尽停止重试并置 `retryable=False`，缺失计量证据返回 `readonly_budget_accounting_unverified`。
- **无头子进程隔离与双计时器看门狗（`watched-exec`）**：`process_env_policy.py` 与 `headless_subprocess_watchdog.py` 统一裁剪宿主阻断环境变量与钩子回流、强制闭合 `stdin` EOF、以落盘文件 `os.fstat` 字节增长驱动双计时器防挂起、校验 `protected_paths` SHA-256 防篡改，并在超时/取消时递归清理后代进程树产出 `qualified_stop_proven`（详参 [lease-and-recovery.md](design/scheduler/lease-and-recovery.md)）。
- **L1 统一执行端口与外部 I/O 出口边界（`planned`）**：全仓 13 处线程池传播与 9 类外部 I/O 原始交换录放合同见 [trace-replay-and-invariants.md](design/governance/trace-replay-and-invariants.md)。

## 5. 外部扩展与固定样例边界

- **OpenCode / 用户扩展 agent**：接入时按实际安装版本探针选择 ACP 或结构化 CLI 传输，不将官网示例视作本机验证；未安装或未验证前诚实标 `unknown`。
- **固定样例权限细化候选**：早期隔离样例权限细化草案已归档至私有历史孵化仓，现行运行时权限边界以本文与 [docs/design/console/state-and-safety.md](design/console/state-and-safety.md) 为准。

## 6. 常驻 MCP 的在线发布与回滚

同一用户、同一 SynodX 安装目录下的 `synodx mcp` 连接共享活动版本。接入进程持有 stdio，处理业务请求的 Python 子进程每次只执行一个请求。更新只影响完成切换后接纳的请求。已经在执行的调用及其派生的方案评审和工作包进程沿用原快照。项目配置和账本仍由原模块管理。

[CLI 入口](../synodx/interfaces/cli/cli_product_extensions.py)将管理命令交给[版本库](../synodx/interfaces/remote/mcp_release.py)。[常驻接入进程](../synodx/interfaces/remote/mcp_gateway.py)负责接纳和分帧，[工作进程](../synodx/interfaces/remote/mcp_worker.py)负责预检或单次调用。

### 操作步骤

在受信任的安装目录中执行以下命令。Git 安装使用已提交的 HEAD，忽略工作区和暂存区。普通安装使用 wheel 的 RECORD 逐项验真。首次接入自动建立快照，也可预先发布。修改安装内容后需显式发布，项目级 MCP 工具没有发布权限。

```sh
python -m synodx mcp --project . --release status
python -m synodx mcp --project . --release publish --expect-generation 0
python -m synodx mcp --project . --release publish --expect-generation 1
python -m synodx mcp --project . --release rollback --expect-generation 2
```

示例从空版本库开始。第二次发布前先安装通过验收的新版。实际操作使用最近一次查询得到的 `generation`，并发发布后重新查询。相同内容重复发布不增加代次。回滚切回上一份通过验证的快照并递增代次，不回退业务数据。每条连接可用 `ping` 的 `result._meta.synodx` 核对 `release_id`、`generation` 和 `gateway_pid`。握手和发现协议保持兼容。JSON 行和 Content-Length 两种分帧均按请求 ID 对应回复，允许完成顺序不同。单连接最多同时处理四个请求，达到上限时暂停接纳。

### 切换条件与故障边界

- 快照位于用户主目录下的 .synodx/mcp-releases 目录，按安装路径和文件内容摘要隔离。发布预检用独立解释器加载候选代码，最长 30 秒，不阻塞已激活版本接纳请求。Windows 使用扩展路径访问快照，子进程从解释器目录启动并按绝对路径导入固定版本，避免超长工作目录导致启动失败。切换时在文件锁内比较代次并原子替换指针。每次执行前复核快照，运行中不清除旧版本。
- 预检比较完整初始化结果、工具、资源、资源模板、提示词目录，以及传输和存储兼容标识与存储模块摘要。未实现的发现方法按不支持处理，分页发现和兼容性变化拒绝切换。新增发现方法须升级传输标识，改变共享数据语义须升级存储标识。此类变更需要单独安排迁移。
- 工作进程异常退出或响应损坏只影响当前请求。写操作可能已经提交，需按业务编号核对原账本。接入进程不会自动重放，下一次调用使用独立进程。不同版本对同一资源的写入继承原有锁、代次和审批约束。
- 活动快照损坏时拒绝执行，可指定代次回滚。指针损坏时停止接纳，需由本机管理员恢复受信状态。接入进程本身、解释器和宿主协议升级需要重连。首次从旧版迁移时，让旧调用完成后自然重连。此机制不接管既有旧版进程，也不更新 Dashboard 或宿主缓存。
