# 增量测试与提交 CI 回归治理合同

- **范围**：定义 SynodX 的四级验证分层（L0 本地提交 → L1 PR 增量 → L2 主线全量与浏览器 E2E → L3 发版前跨仓联调）、变更域路由规则、Git 钩子与分支保护纪律。
- **维护责任 / 权威**：从属 [docs/design.md](../../design.md#761-关键受治文档全生命周期管理合同) 与 [AGENTS.md](../../../AGENTS.md#质量门禁)，由工程质量与 CI 维护者更新。
- **状态**：有效（已由 `synodx/interfaces/governance/verification.py`、`synodx/interfaces/governance/verify_change_routing.py`、`synodx/interfaces/governance/verify_shard_runner.py`、`.githooks/` 与 `.github/workflows/ci.yml` 实现并实测）。
- **来源**：`synodx/interfaces/governance/verification.py`、`synodx/interfaces/governance/verify_change_routing.py`、`synodx/interfaces/governance/verify_shard_runner.py`、`.github/workflows/ci.yml`。

---

## 1. 四级验证分层矩阵

| 层级 | 触发时机 | 执行命令 / CI Job | 覆盖范围与目标耗时 | 失败语义 |
|---|---|---|---|---|
| **L0 本地提交门禁** | `git commit`（`.githooks/pre-commit`） | `python -B -m synodx verify --changed`（含 `frontend/` 变更时附带 `npm run typecheck`） | 仅跑变更域对应快车道：纯文档 ~1s、纯前端 ~5s、Python 局部改动跑 AST 影响域单测 + 规模/六层/`docs audit`/`git diff --check` | 任何失败阻断提交 |
| **L1 PR 与分支推送回归** | `git push`（`.githooks/pre-push`）及 GitHub PR / 非 `main` 分支推送 | `ci.yml`：`incremental-python`（Linux + Windows）+ `frontend-build-and-sync` + `package-hygiene` | 跨平台增量单测、前端 `npm ci && npm run build` 产物同步校验、wheel/sdist 零违禁项与离线零依赖安装冒烟（目标 1–4 分钟） | 任一必选检查红灯禁止合入 |
| **L2 主线全量与浏览器 E2E** | 合入 `main`、PR 打 `full-ci` 标签、每周定时巡检或手动触发 | `ci.yml`：`full-regression`（Linux + Windows）+ `playwright-e2e`（Ubuntu Chromium） | 全部 5,170+ Python 单元测试 + 6 层架构/文档/规模全门禁 + 4 组真实 Chromium Playwright E2E 回归 | 主线红灯优先止血修复，禁止带红合入新特性 |
| **L3 发版前跨仓 E2EE 联调** | 发布新版本 Tag（如 `v0.1.0`）或改动 Remote Control Protocol v1 前 | 本地起 `synodx dashboard`（`127.0.0.1`）对接 `synodx-remote` `@synodx/bridge` + `@synodx/relay` | 验证 X25519 + AES-256-GCM 双向密文 RPC、`owner` 聚合视图与 `viewer` 白名单脱敏、离线 `pip install --no-deps` 启动 | 未通过禁止打版发布 |

---

## 2. 变更域路由与 Fail-Closed 铁律

`python -m synodx verify --changed [--base <ref>]` 由 `synodx/interfaces/governance/verify_change_routing.py` 对变更路径执行确定性分类，在保持研发高速反馈的同时维持 `fail-closed` 安全边界：

| 变更域 | 识别规则 | 实际执行路径 | `VERIFY_MODE` |
|---|---|---|---|
| **核心门禁变更** | 触及 `CORE_GATE_FILES`（`verification.py`、`verify_change_routing.py`、`verify_shard_runner.py`、`headless_watchdog_helpers.py`、`cli.py`、`arch_layer_catalog.py`、`pyproject.toml` 等） | 强制回退完整 `verify --full`（即使联用 `--changed --modules` 亦不可绕过） | `full_fallback` |
| **无改动 / 纯文档与配置** | 仅改 `README.md`、`AGENTS.md`、`CHANGELOG.md`、`docs/**`、`examples/**`、`.synodx/doc-*.json`、`.github/**`、`.githooks/**` | 秒级执行 `doc_governance_checks`（链接/锚点/六层/绑定/防膨胀/CLI 覆盖）+ `git diff --check` | `no_changes` / `docs_only` |
| **纯前端与静态产物** | 仅改 `frontend/**`、`synodx/dashboard_static/**`（可混纯文档） | 运行前端壳契约单测（`tests.test_dashboard_shell_and_bubble`）+ `doc_governance_checks` + `git diff --check`（CI 同时跑完整 `npm run build` 同步比对） | `frontend_incremental` |
| **Python 模块或测试** | 改 `synodx/**/*.py` 或 `tests/**/*.py`（可混文档/前端） | 递归构建全六层子包相对导入 AST 反向依赖图，仅跑受影响测试集（混前端时并入前端契约测试）+ 全治理门禁 | `changed` |
| **未知路径 / 零映射 / 语法损坏** | 未识别路径、无关联测试的 `.py`、AST 解析错误或非法 `--base` 引用 | 一律 `fail-closed` 自动回退 `verify --full` | `full_fallback` |

---

## 3. 分支治理、钩子启用与 Playwright 边界

1. **本地一键启用钩子**：克隆仓库后执行 `git config core.hooksPath .githooks` 即启用 `pre-commit` 与 `pre-push`；需强跑全量时设 `SYNODX_PREPUSH_FULL=1`。
2. **主线分支保护（`main`）**：禁止绕过 PR 直接推送未经验证的改动；PR 合入必须通过 `Frontend Build & Asset Sync`、`Build Wheel/Sdist & Hygiene Audit` 及 `Incremental Verify (windows-latest)`（高风险或核心门禁 PR 加贴 `full-ci` 标签提前触发 L2）。`ubuntu-latest` 上的 Python 测试矩阵当前因 POSIX 文件围栏待适配（`unsupported_platform_fencing`）标为非阻断可观测信号，待 Linux 围栏切片收口后晋升为硬阻断。
3. **零运行依赖与 Playwright 隔离**：`pyproject.toml` 永久维持 `dependencies = []`；Playwright + Chromium 仅在 CI 的独立 `playwright-e2e` job 或开发者本地测试环境中安装，绝不写入核心包运行依赖。
4. **验证真实性红线**：严禁以 `--no-verify` 规避失败门禁，也不得仅凭 CI 文件存在宣称验证通过；所有合入与发版结论必须绑定实际执行记录。
5. **多进程分片并行与回退契约（`-j`/`--jobs`、`SYNODX_VERIFY_JOBS`）**：`verify`（`--full`、`--changed`、`--modules`）默认解析 `min(8, max(1, os.cpu_count()))` 个分片并可通过 `-j`/`--jobs` 或 `SYNODX_VERIFY_JOBS` 指定正整数（非法值返回退出码 `2`）。Windows 经 `python -I -S -B` 启动隔离 worker 并在 `go\n` 握手前绑定匿名 Win32 Job Object，独立隔离 `HOME`/`TEMP` 并注入 `SYNODX_VERIFY_JOBS=1` 防递归。
6. **诚实并行度与安全串行回退**：POSIX、非平凡 `__init__.py`、自定义 `load_tests`、不支持嵌套 Job（未放行分片且全部空闲进程证明回收）及外部仓全空套件均输出 `VERIFY_SHARD_FALLBACK=<reason>` 并回退串行，同时如实打印 `VERIFY_REQUESTED_JOBS` 与 `VERIFY_JOBS`。
