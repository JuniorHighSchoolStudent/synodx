# 控制台入口、工作流变更与前后端一致性合同

- **范围**：承接原 `docs/design.md` §8.1（统一入口/只读探索/配置推荐）、§8.2（在途节点插入与 `RunAmendment`）、§8.3（Web 控制台）、§8.4（HTTP+SSE 一致性与操作表）及 §11 判据 #21–#26/#41/#42。
- **维护责任 / 权威**：从属 [docs/design.md](../../design.md#8-配置与命令草案) 与 [AGENTS.md](../../../AGENTS.md)，由控制台与交互层维护者更新。
- **状态**：有效（核心本地 HTTP+SSE 控制台与 CAS 意图入口已实现；完整可视化图编排持续演进）。
- **来源**：`dashboard_server.py`、`dashboard_scheduler_routes.py`、`dashboard_fanout_intent_routes.py`、`api_{projects,trace_unified,analytics_unified}_routes.py`、`api_response_envelope.py`。

## 1. 统一 Intent 入口、只读探索与在途节点插入（§8.1 & §8.2）

- **统一 Intent 写入口**：Web、CLI、MCP 与宿主插件共享同一后端应用层；写操作提交具名 typed intent，携带 `expected_revision` 与幂等请求 ID，权限、独立性、资源与握手校验在后端执行。`applied` 仅表示定义或入队生效，不表示业务已完成。
- **自然语言只读探索与配置推荐**：只读扫描已授权仓库生成带来源与 revision 的项目画像（事实/推断/未知分开），不自动运行测试、安装依赖或读取私有账户；推荐未应用不改变配置、不启用不可用角色、不静默 fallback。
- **在途节点插入与 `RunAmendment`（§8.2）**：对边 `U → V` 插入节点 `N` 经 `prepare → validate → activate` 与 `expected_revision` CAS 生效。`U` 已完成而 `V` 未认领时，安全点追加 `RunAmendment` 从 `N` 继续并复用 `U` 证据；`V` 已认领或运行中默认仅影响未来实例，绝不把旧 `V` 追认为已过 `N`。版本回退仅影响未来派发，不撤销已有外部副作用。

## 2. Web 控制台与 HTTP+SSE 状态一致性（§8.3 & §8.4）

- **轻量同源定位**：本机 coordinator 直接提供静态资源、快照查询与 SSE 增量订阅，与 CLI、`STATUS.md` 展示同一语义 `revision`。关键握手未完成文件发布前同显 `publication_pending`。
- **断线与重连语义**：客户端按 `event_id` 去重与 `cursor` 续订，缺事件或版本失配重拉完整快照；断连显式标 `stale`，不误判完成或空队列；关浏览器不停止后台调度，后台离线仅展示离线与启动指引。
- **语义可见性与可访问性**：绿色仅代表该节点所需证据已满足；进行中/排队/待人工/阻断/失败/未知均配文字与图标；未应用预览、旧版本与真实运行严格区分；支持键盘导航与等价列表视图。
- **离线零 CDN 静态 SPA 托管**：`GET /` 托管预构建离线静态 SPA（`synodx/dashboard_static/`，零外部 CDN，`dependencies = []`）；静态目录缺失时 fail-closed 返回 `503 dashboard_static_missing`。
  - **静态资产安全托管**：`GET /assets/*` 经 `unquote`、根与软链逃逸校验及白名单 MIME 返回 `immutable` 缓存与 `nosniff`，越界返 `404`。
  - **探测身份校验**：`/manifest.webmanifest` 含 `"id": "synodx-dashboard"` 与 `"short_name": "SynodX"`；`probe_coop_dashboard_api` 双校验以防误复用旧控制台。
- **`page_route` 代理前缀与令牌守卫**：`/` 经 `page_route` 注入 `window.__SYNODX_BASE_PATH__` 前缀，并内置扫码参数（`pair_cid`/`pair_code`）自动完成配对；非回环与隧道活跃请求不注入会话令牌或 `synodx_loopback_session` Cookie。
- **跨进程持久 SSE 游标流与遥测通知**：`PersistentEventCursorStream`（`<runtime_dir>/event-stream/`）跨 CLI、MCP 与 Dashboard 桥接带 `cursor_id` 的增量事件（尾窗 512 条，缺口返 `resync_required` 补快照）；无游标的 `telemetry_updated` 按 `(project_id, revision)` 触发快照刷新且不推进 `lastEventId`，断连显 `stale`。
- **统一 Chrome Tracing / Perfetto 画布（`流程与评审` 视图）**：单一画布统一可折叠阶段/泳道树（复合键 `(stage_id, lane_id)`，缺省 `__default__`）、带人类可读 `semantic_title` 的水平 Span 切片与页内 Bezier 因果流箭头，无外挂 DAG 卡片；缺失/非法 `ts_ms` 的 Span 收入无时间戳条带，不生成虚假连线或 `NaN`；任务/Span 主标题均为语义摘要，内部编码仅作次级元数据。
- **紧凑空闲折叠时间轴**：总跨度 > 15 分钟且含长空闲时默认紧凑模式，将长空闲折叠为固定断轴（标真实空闲时长）并放大活跃 Span 宽度；工具条一键切回严格线性时间轴；刻度防重叠且不遮挡阶段表头；因果箭头按 `state` 区分：`satisfied`（或缺失）实线，`pending`/`unknown` 虚线。
- **时间线交互与拖拽缩放（F-5/F-6）**：紧凑模式外圈留白 `0ms`。左泳道 `132px` 可折叠。支持适应、框选放大和拖拽平移。任务面板可查看最新任务。
- **多页连续加载与合并**：任务与时间线按 `pagination.next_cursor` 分页去重追加；合并要求同 `project_id`/`task_key`/`run_version` 与一致 `projection_revision`（漂移丢弃旧响应或提示刷新）。跨页边仅在端点无冲突、两端已载入且 `ts_ms` 有限非负（保留 `0`）时提升为页内 Flow；否则留 `cross_page_flows` 标 `unresolved_endpoint: true`。
- **按需底部 Span Inspector 抽屉（`SpanInspectorDrawer`）**：未选中收起；选中展示状态徽标、语义标题/副标题、起止时间、阶段/泳道、一键跳转任务闭环、任务语义摘要（切片/WP/裁决/错误码）、上下游分组因果流、含淘汰原因的调度归因、模型/家族、结构化 Token 明细与四态成本及技术元数据。仅 `redacted === true` 标「只读脱敏」，空值显「暂无/未知」；池/档位优先 `scheduling_evidence.selected` 回退 `model_attribution`，枚举中文化。
- **版本绑定认证导出**：Chrome Trace JSON 导出分项目级/任务级；`scope=task` 严格绑定已成功加载且匹配选中任务的时间线非空 `projection_revision`，携带会话鉴权头并兼容代理前缀；修订缺失或后端 `409`（`trace_projection_drift`）时提示刷新重试，严禁静默回退项目级导出；项目级超预算返回 `413`。
- **双栏计划交叉评审视图**：左栏按计划族分组显示摘要与状态徽标（默认折叠 `superseded` 版本，保留最新及活跃/未封轮计划，可一键展开），右栏显示详情；`complete_scan=false`、`ambiguous_plan_id=true` 或 `plan=null` 给出原因与冲突数，仅匹配/冲突 SHA 非空时渲染版本切换（`?plan_sha256=`），`viewer` 不暴露 SHA 详情。详情显示规范整数 `r1_count`/`r2_count`/`required_seat_count`、已封轮各席结论与批准回执摘要。
  - **未封轮 Blind R1 隔离条件**：响应根对象 `blind_r1_redacted === true || blind_isolated === true || r1_sealed === false` 任一成立即判隔离（前两者 `true`、`r1_sealed` 为 `false`）；任意角色一律隐藏 `finding_id`/`claim`/`evidence`/`suggested_fix`，仅呈现只读脱敏态与隔离横幅。
- **查询身份绑定与切换失败隔离**：切换 `projectId`/`taskKey`/`runVersion`/`planId`/`planSha256` 时立即清空旧时间线、任务、计划列表与详情，重置游标与 `projection_revision` 并取消在途请求。
  展示状态以当前查询身份键（如 `${projectId}::${taskKey}::${runVersion}`、`${projectId}::${planId}::${planSha256}`）绑定，键不匹配不渲染；新请求 404/503/网络错误或漂移也清空旧数据，绝不把上一查询的画布、任务列表、计划 `approved`、回执、SHA 与版本控件泄漏到新标题下。
- **设置中心五域互不重叠 SSOT 划分**（`设置与互联`）：
  - `调度与审监策略`：预设速配、审监席位与短缺治理、成本均衡、3+3 Tier SSOT v2 矩阵及字段级三层来源标记。
  - `模型源池与能力`：聚合源池启停、默认自动调用、权重、全局并发上限、`EXEC/REVIEW/SUP/ADVISORY` 角色授权、黑白名单与模型分级覆盖。
  - `插件与业务规范`：插件启用/停用 CAS 开关与只读结构化规范/任务索引抽屉（覆盖 `project_spec.trellis` 与 `domain_roles.pack`，`viewer` 仅返回计数与状态脱敏摘要）。
  - `项目接入与远程互联`：本地 `observe` 只读探测接入、远程导入、Owner 全局导入白名单、扫码配对与外网隧道控制。
  - `运行监控与诊断`：统一分析指标与可折叠运维工具。
- **分级体系 v2 与跨作用域 CAS 写边界**：含分级/倍率字段（`model_tier_overrides`、`model_credit_multipliers`、`audit_role_min_tiers`、`degraded_audit_fallback_tiers`）的补丁携带整数 `tier_taxonomy_version: 2`；`audit_role_min_tiers` 对 `REVIEW`/`SUP` 仅允许 `tier_s1` 或 `tier_s2`。
  - 全局独占字段（如 `pool_concurrency_limits`、`allowed_import_roots`、`allowed_remote_hosts`）按 `target_scope="global"` 绑定 `global_sha256` 独立提交，与 `project_sha256` 分离；409 提示重新载入，切换项目清空未保存草稿。
- **只读脱敏、安全渲染与统一分析出口**：`viewer` 禁用写入并跳过仅 Owner 的设备清单接口；扫码二维码以 `data:image/svg+xml` 呈现，严禁注入原始 HTML/SVG；监控视图消费 `/api/v1/analytics?format=unified`（零调用废弃别名）；运维写动作（GC 计划/执行、文档审计、Nginx 配置）走 `POST` 且零外部 CDN。
- **全站三层选中态与中文枚举**：四个控制台视图统一三层选中态：主侧栏主色指示条 + 柔和底色 + 加粗，二级导航/主页签柔和底色 + 细描边，筛选芯片轻量描边。调度模式、GC 健康、预设、探测失败、阶段/计划状态等协议枚举中文化（原码入 tooltip），大数千分位，移除裸 API/JSON 路径，既有测试钩子兼容。
- **工作台与待处理数单一事实来源（`工作台` 视图）**：导航徽标、工作台 KPI 与任务页共用同一待处理计数，`viewer` 快照一致。现行是活跃任务卡片、交付摘要、暂停/恢复和快捷回合（`observe` 禁 `work` 写入）。目标任务页（`planned`）顶部固定任务号、项目、版本、预算余量、待决定和上次事件时间。四区（阶段路线、工作包图、审批与审监设置、收件箱与成本）共用同一事件游标。写命令校验身份、项目权限、期望版本和幂等键。同键同载返回已记录结果，同键异载拒绝。事件缺口先补快照再续读。倍率为零只表示本项目计量口径，不表示供应商零收费。详见 [state-and-safety.md](state-and-safety.md)。
- **任务与会话双页签治理（`任务与会话` 视图）**：收敛为「待办与审批」「会话与回合」两页签，纯中文，移除重复配对/隧道表单及假按钮；覆盖 `approval_digest` 回合审批与排队取消、整数 `expected_revision` 与 409 横幅的求助处置及草稿经验沉淀、6 字段工作树隔离解除、活跃授权吊销、快速需求录入、会话分桶与右侧详情抽屉（`continue`/`rotate`/`recover-rotation`）。
- **未脱敏只读接口默认闭门守卫（Fail-Closed Role Gate）**：当前 `activeProjectId` 的 `/api/v1/snapshot` 返回并核验 `redacted !== true && viewer !== true` 前保持闭门；首屏/快照失败/项目切换/`viewer` 下零请求 `/api/v1/inbox`、`/api/v1/voice/intakes` 与 `/api/v1/voice/capabilities`，切换项目立即清空工作台、待办与会话状态。

| 核心用户操作 | 可用前置 | 后端权威动作与结果边界 |
|---|---|---|
| 启动开发 | coordinator 运行中、项目已注册且未暂停 | 核验身份/权限/claim 后创建并入队 run；拒绝返具名原因 |
| 暂停新派发 | 存在活跃项目/run | 提交 CAS 暂停意图，依次投影「请求中 → 仍有 N 项 → 已静止」 |
| 继续开发 | 暂停/中断 run 存在可续作节点 | 核验工作树/HEAD/旧 writer 停止/有效评审后释放，不绕过上层暂停 |
| 重试失败节点 | 节点 `failed` 且恢复条件与预算满足 | 引用原 attempt 递增序号重派，权限/输入变更/断言失败不按网络错重跑 |
| 取消指定执行 | 非终态且具取消权限 | 有进程须先证实进程树停止、未启动先撤回 claim 再释放资源 |

## 3. 本域可否决验收判据（原 §11 #21–#26、#41、#42）

- **#21**：新需求复用模板直接入队；插入 `N` 仅改显式依赖边且原版本可追溯；`V` 已运行时不宣称当前实例已满足新增前置。
- **#22**：并发配置变更通过 `expected_revision` 拒绝冲突；新插件不覆盖已有命名，升级不改在途绑定，`disable/drain` 不丢待处理握手。
- **#23**：人工从 request 原文、patch、校验与结果追到新调度任务；模型曲解可在应用前纠正，`applied` 不显为业务完成。
- **#24**：Web、CLI、文件同 revision 一致；丢失/重复 SSE 与重连不误显完成；断线显 `stale`，关浏览器不终止调度。
- **#25**：普通用户不读 YAML 即可提交需求、预览节点、选角色、看阻断并处置本人有权事项；所有操作可追原文件与回执。
- **#26**：图与列表语义一致、键盘可达、不只靠颜色区分；未应用节点、旧版本、未知态与真实运行不混淆。
- **#41**：自然语言探索保持只读（不跑测试、不装依赖、不读私有账户或任意目录）；事实/推断/未知分开，不假设需求已获授权。
- **#42**：推荐未应用不改配置、不启不可用角色；额度不可用显原因且不派发、不静默 fallback；在途 attempt 保持原绑定。

## 4. 子域路由

- 状态监控、简单模式与身份脱敏：[state-and-safety.md](state-and-safety.md)
- 扫码配对、移动端互联、语音、盲中继与 `stdio` MCP 协议：[remote-access.md](remote-access.md)

## 5. 多项目权威路由与全量读取授权合同（Stage B 已实现）

- **唯一顺序前置接线**：`dashboard_server.py` 的 `do_GET` 按 `handle_projects_and_workspace_get → handle_trace_unified_get → handle_analytics_unified_get → handle_mobile_get → handle_control_center_get → handle_preset_get → handle_scheduler_get → handle_session_and_trace_get` 顺序派发；移除旧内联 `/api/v1/projects` 分支及 `guarded` 冗余项，同一路径仅一个分发入口、仅命中一次、零双执行。
  - `do_POST` 前置 `handle_projects_and_workspace_post` 仅承接 `POST /api/v1/projects/batch-import`，`/projects/{onboard,inspect,import-remote}` 仍归 `handle_control_center_post`。
- **多项目与工作区出口**：`GET /api/v1/projects` 输出 `synodx-projects-list/2`（项目列表、总数、`active_project_id`），`GET /api/v1/workspace/overview` 输出 `synodx-workspace-overview/1`（统一读投影与池/队列）；`viewer` 视图 `target_root=None`、`config_path=None` 且仅暴露可见项目。
- **`batch-import` 围栏**：`POST /api/v1/projects/batch-import` 仅 Owner 可调用（`resolve_actor(handler, "owner")`），`items` 须为 `1..20` 条（`[]` 或 `21` 返 `400 invalid_batch_import_items`），逐条经 `allowed_import_roots`/`allowed_remote_hosts` 白名单校验，首挂载 `mode != "observe"` 返 `403 initial_onboard_must_be_observe`；非 Owner 返 `403` 且零副作用。
- **全量 GET 授权与脱敏合同**：所有新/read 路由先执行 `authorize_read(handler)`（未授权返 `401`/`403` 且无业务数据），再以 `is_viewer_role(resolve_read_actor_role(handler))` 判定脱敏；`coop_state['allowed_project_ids']` 为唯一可见性真值（不接受 query/body 覆盖），不可见项目预裁剪、显式访问返 `403 project_access_denied`。
- **Stage-A 废弃别名矩阵（`DEPRECATED_API_MAP`）**：`/api/v1/control-center/analytics → /api/v1/analytics` 为唯一映射，旧路径保留薄只读代理与同权同脱敏，附 `Deprecation: true` 与 `X-Synodx-Deprecated: /api/v1/analytics` 响应头；`audit_deprecated_api_ui_references` 做可见软告警，Stage B 再删代理。
