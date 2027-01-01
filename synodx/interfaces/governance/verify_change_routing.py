"""Layer 6 subpackage: change-domain classification, test discovery & outcome recording."""
from __future__ import annotations

import ast, fnmatch, json, os, re, tempfile, threading, unittest
from collections.abc import Mapping, Sequence
from pathlib import Path

DOCS_ONLY_EXACT_PATHS = frozenset({
    "README.md", "AGENTS.md", "CLAUDE.md", "CHANGELOG.md", "LICENSE",
    ".gitignore", ".gitattributes",
    ".synodx/doc-governance-policy.json", ".synodx/doc-code-bindings.json",
})
DOCS_ONLY_PREFIXES = ("docs/", "examples/", ".github/", ".githooks/")
FRONTEND_PREFIXES = ("frontend/", "synodx/dashboard_static/")
FRONTEND_CONTRACT_TESTS = ("tests.test_dashboard_shell_and_bubble",)
_VALID_PY_MOD_RE = re.compile(r"[_a-z]\w*\.py$", re.IGNORECASE)
_TMP_SEG_RE = re.compile(r"^(?:synodx-verify-home-[^/]+(?:/(?:tmp|home))?/|tmp[^/]+/)+(.*)$")
_TMP_LEAF_RE = re.compile(r"^(?:synodx-verify-home-[^/]+(?:/(?:tmp|home))?|tmp[^/]+)$")


def _is_discoverable_test_file(name: str) -> bool:
    return fnmatch.fnmatch(name, "test*.py") and bool(_VALID_PY_MOD_RE.match(name))


def _norm_path(raw: str) -> str:
    text = raw.strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text


def is_docs_or_meta_path(rel_path: str) -> bool:
    norm = _norm_path(rel_path)
    return norm in DOCS_ONLY_EXACT_PATHS or norm.startswith(DOCS_ONLY_PREFIXES)


def is_frontend_path(rel_path: str) -> bool:
    return _norm_path(rel_path).startswith(FRONTEND_PREFIXES)


def existing_frontend_contract_tests(root: Path) -> list[str]:
    base = Path(root)
    return [
        mod for mod in FRONTEND_CONTRACT_TESTS
        if (base / (mod.replace(".", "/") + ".py")).is_file()
    ]


def classify_changed_domains(
    root: Path,
    changed_files: Sequence[str],
    *,
    core_gate_files: frozenset[str],
) -> dict:
    """Classify changed paths into deterministic fast-lane or fail-closed domains."""
    normalized = sorted({_norm_path(item) for item in changed_files if item and item.strip()})
    if not normalized:
        return {
            "domain": "no_changes", "python_files": [], "frontend_files": [],
            "docs_files": [], "unknown_files": [], "frontend_tests": [],
        }
    if any(path in core_gate_files for path in normalized):
        return {
            "domain": "core_gate",
            "python_files": [p for p in normalized if p.endswith(".py")],
            "frontend_files": [p for p in normalized if is_frontend_path(p)],
            "docs_files": [p for p in normalized if is_docs_or_meta_path(p)],
            "unknown_files": [], "frontend_tests": [],
        }
    docs_files, frontend_files, python_files, unknown_files = [], [], [], []
    for path in normalized:
        if is_docs_or_meta_path(path):
            docs_files.append(path)
        elif is_frontend_path(path):
            frontend_files.append(path)
        elif path.endswith(".py") and (path.startswith("synodx/") or path.startswith("tests/")):
            python_files.append(path)
        else:
            unknown_files.append(path)
    frontend_tests = existing_frontend_contract_tests(root) if frontend_files else []
    if unknown_files:
        domain = "unknown"
    elif python_files:
        domain = "python"
    elif frontend_files:
        domain = "frontend_only"
    else:
        domain = "docs_only"
    return {
        "domain": domain, "python_files": python_files, "frontend_files": frontend_files,
        "docs_files": docs_files, "unknown_files": unknown_files, "frontend_tests": frontend_tests,
    }


def resolve_verify_jobs(jobs: int | None = None) -> int:
    if jobs is not None:
        if isinstance(jobs, bool) or not isinstance(jobs, int) or jobs <= 0:
            raise ValueError("invalid_verify_jobs")
        return jobs
    raw = os.environ.get("SYNODX_VERIFY_JOBS")
    if raw is not None and raw != "":
        if not (raw.isascii() and raw.isdigit()) or int(raw) <= 0:
            raise ValueError("invalid_verify_jobs")
        return int(raw)
    return min(8, max(1, os.cpu_count() or 1))


def _temp_roots_norm() -> list[str]:
    roots: set[str] = set()
    for raw in (tempfile.gettempdir(), os.environ.get("TEMP"), os.environ.get("TMP"), os.environ.get("TMPDIR")):
        if not raw:
            continue
        for cand in (raw, str(Path(raw).resolve())):
            norm = cand.replace("\\", "/").rstrip("/")
            if norm:
                roots.add(norm.lower() if os.name == "nt" else norm)
    return sorted(roots, key=len, reverse=True)


def _canonical_subtest_val(val: object, depth: int = 0) -> str:
    if depth >= 3:
        return repr(type(val).__qualname__)
    if val is None or isinstance(val, (bool, int, float, bytes)):
        return repr(val)
    if isinstance(val, (str, os.PathLike)):
        raw = os.fspath(val)
        if isinstance(raw, bytes):
            return repr(raw)
        norm = raw.replace("\\", "/")
        cmp = norm.lower() if os.name == "nt" else norm
        for root in _temp_roots_norm():
            if cmp.startswith(root + "/"):
                tail = norm[len(root) + 1:]
                m = _TMP_SEG_RE.match(tail)
                if m:
                    return repr("<TMP>/" + m.group(1) if m.group(1) else "<TMP>")
                if _TMP_LEAF_RE.match(tail):
                    return repr("<TMP>")
                return repr("<TMP>/" + tail)
        return repr(norm)
    if isinstance(val, (tuple, list)):
        body = ",".join(_canonical_subtest_val(x, depth + 1) for x in val)
        return f"{type(val).__name__}({body})"
    if isinstance(val, (set, frozenset)):
        items = sorted(_canonical_subtest_val(x, depth + 1) for x in val)
        return f"{type(val).__name__}({','.join(items)})"
    if isinstance(val, dict):
        pairs = sorted(
            f"{_canonical_subtest_val(k, depth + 1)}:{_canonical_subtest_val(v, depth + 1)}"
            for k, v in val.items()
        )
        return f"dict({','.join(pairs)})"
    cls = type(val)
    if isinstance(val, type) or callable(val):
        om = getattr(val, "__module__", "") or ""
        oq = getattr(val, "__qualname__", None) or getattr(val, "__name__", "")
        return f"<obj:{cls.__module__}.{cls.__qualname__}:{om}.{oq}>"
    return f"<inst:{cls.__module__}.{cls.__qualname__}>"


class RecordingTestResult(unittest.TextTestResult):
    """Shared deterministic outcome collector for serial and sharded verify runs."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.recorded_outcomes: list[list[str]] = []
        self._subtest_occ: dict[str, int] = {}

    def _stable_subtest_key(self, parent_test, subtest) -> str:
        msg = getattr(subtest, "_message", None)
        msg_part = _canonical_subtest_val(msg) if isinstance(msg, str) else ""
        params = getattr(subtest, "params", None) or {}
        p_parts = sorted(f"{k}={_canonical_subtest_val(v)}" for k, v in params.items())
        body = ",".join(part for part in (msg_part, *p_parts) if part)
        base = f"{parent_test.id()}#sub({body})"
        occ = self._subtest_occ.get(base, 0) + 1
        self._subtest_occ[base] = occ
        return f"{base}#{occ}"

    def _rec(self, test, label: str) -> None:
        self.recorded_outcomes.append([test.id(), label])

    def addSuccess(self, test):
        super().addSuccess(test)
        self._rec(test, "ok")

    def addSkip(self, test, reason):
        super().addSkip(test, reason)
        if getattr(test, "test_case", None) is not None and hasattr(test, "params"):
            self.recorded_outcomes.append([self._stable_subtest_key(test.test_case, test), "subtest_skip"])
        else:
            self._rec(test, "skipped")

    def addFailure(self, test, err):
        super().addFailure(test, err)
        self._rec(test, "failure")

    def addError(self, test, err):
        super().addError(test, err)
        self._rec(test, "error")

    def addExpectedFailure(self, test, err):
        super().addExpectedFailure(test, err)
        self._rec(test, "expected_failure")

    def addUnexpectedSuccess(self, test):
        super().addUnexpectedSuccess(test)
        self._rec(test, "unexpected_success")

    def addSubTest(self, test, subtest, err):
        super().addSubTest(test, subtest, err)
        kind = "subtest_ok" if err is None else (
            "subtest_failure" if issubclass(err[0], test.failureException) else "subtest_error"
        )
        self.recorded_outcomes.append([self._stable_subtest_key(test, subtest), kind])


def _is_trivial_init_py(path: Path) -> bool:
    try:
        src = path.read_text(encoding="utf-8-sig")
        compile(src, str(path), "exec", dont_inherit=True)
        tree = ast.parse(src, filename=str(path))
    except (OSError, SyntaxError, UnicodeDecodeError, ValueError):
        return False
    for stmt in tree.body:
        if isinstance(stmt, ast.Pass):
            continue
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str):
            continue
        return False
    return True


def _iter_module_scope_stmts(stmts):
    for stmt in stmts:
        yield stmt
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        for attr in ("body", "orelse", "finalbody"):
            sub = getattr(stmt, attr, None)
            if isinstance(sub, list):
                yield from _iter_module_scope_stmts(sub)
        for sub_list in (getattr(stmt, "handlers", ()), getattr(stmt, "cases", ())):
            for branch in sub_list:
                yield from _iter_module_scope_stmts(branch.body)


def _has_custom_load_tests(path: Path) -> bool:
    try:
        src = path.read_text(encoding="utf-8-sig")
        compile(src, str(path), "exec", dont_inherit=True)
        tree = ast.parse(src, filename=str(path))
    except (OSError, SyntaxError, UnicodeDecodeError, ValueError):
        return True
    for stmt in _iter_module_scope_stmts(tree.body):
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and stmt.name == "load_tests":
            return True
        if isinstance(stmt, (ast.Import, ast.ImportFrom)) and any(
            a.name == "*" or (a.asname or a.name.split(".")[0]) == "load_tests" for a in stmt.names
        ):
            return True
        if isinstance(stmt, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            tgts = stmt.targets if isinstance(stmt, ast.Assign) else (stmt.target,)
            if any(isinstance(n, ast.Name) and n.id == "load_tests" for t in tgts for n in ast.walk(t)):
                return True
    return False


def discover_verify_test_files(
    root: Path, *, platform_name: str | None = None,
) -> tuple[list[str], str | None]:
    if (os.name if platform_name is None else platform_name) != "nt":
        return ([], "posix_descendant_isolation_unproven")
    base = Path(root).resolve()
    tests_dir = base / "tests"
    init_root = tests_dir / "__init__.py"
    if not init_root.is_file():
        return ([], "tests_package_init_missing")
    if not _is_trivial_init_py(init_root):
        return ([], "non_trivial_package_init")
    files: list[str] = []
    for cur_raw, dirs, names in os.walk(tests_dir):
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d != "__pycache__")
        cur = Path(cur_raw)
        if cur != tests_dir:
            pkg_init = cur / "__init__.py"
            if pkg_init.is_file():
                if not _is_trivial_init_py(pkg_init):
                    return ([], "non_trivial_package_init")
            else:
                if any(_is_discoverable_test_file(n) for n in names):
                    return ([], "namespace_test_subdir")
                dirs.clear()
                continue
        for name in sorted(names):
            if not _is_discoverable_test_file(name):
                continue
            fpath = cur / name
            if _has_custom_load_tests(fpath):
                return ([], "custom_module_load_tests")
            files.append(fpath.relative_to(base).as_posix())
    return (sorted(set(files)), None)


def check_module_sharding_eligibility(root: Path, modules: Sequence[str]) -> str | None:
    base = Path(root).resolve()
    for mod in modules:
        parts = mod.split(".")
        for depth in range(1, len(parts) + 1):
            init_p = base.joinpath(*parts[:depth], "__init__.py")
            if init_p.is_file() and not _is_trivial_init_py(init_p):
                return "non_trivial_package_init"
        mod_p = base.joinpath(*parts[:-1], parts[-1] + ".py")
        if mod_p.is_file() and _has_custom_load_tests(mod_p):
            return "custom_module_load_tests"
    return None


def _build_shard_worker_env(base_dir: Path, extra_env: Mapping[str, str] | None = None) -> dict[str, str]:
    home, tmp_dir = base_dir / "home", base_dir / "tmp"
    home.mkdir(parents=True, exist_ok=True)
    tmp_dir.mkdir(parents=True, exist_ok=True)
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "PYTHONSTARTUP", "PYTHONHOME")}
    env.update({
        "HOME": str(home), "USERPROFILE": str(home), "TEMP": str(tmp_dir), "TMP": str(tmp_dir),
        "TMPDIR": str(tmp_dir), "SYNODX_REGISTRY_PATH": str(base_dir / "registry.json"),
        "SYNODX_VERIFY_JOBS": "1", "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8",
    })
    for k, v in (extra_env or {}).items():
        if v is not None:
            env[str(k)] = str(v)
    return env


def _read_shard_result(path: Path) -> tuple[dict | None, bool]:
    if not path.is_file():
        return (None, False)
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return (None, False)
    ok = isinstance(parsed, dict) and isinstance(parsed.get("ok"), bool) and isinstance(parsed.get("tests_run"), int)
    return (parsed, True) if ok else (None, False)


def _compute_job_assign_fallback(
    active_lock: threading.Lock, release_state: Mapping, reap_outcomes: Mapping,
) -> str | None:
    with active_lock:
        if not release_state["attach_failed"] or release_state["ever_released"] or not reap_outcomes:
            return None
        for ro in reap_outcomes.values():
            errs = list(ro.get("cleanup_errors") or [])
            if "job_attach_failed" in errs:
                if ro.get("idle_reap_proven") is not True or set(errs) != {"job_attach_failed"}:
                    return None
            elif ro.get("stop_proven") is not True or errs:
                return None
        return "job_assign_unproven"


def _aggregate_shard_records(
    records: Sequence[dict], shard_count: int, saw_exc: bool,
    fallback_reason: str | None, reap_outcomes: Mapping, collect_meta: dict | None,
) -> tuple[bool, int]:
    total_tests = total_skip = total_fail = total_err = 0
    outcomes, pids, timings = [], [], []
    all_ok = (not saw_exc) and (len(records) == shard_count)
    for rec in sorted(records, key=lambda r: r["worker_index"]):
        out = rec.get("output") or ""
        if rec.get("timed_out"):
            print(f"SHARD_TIMEOUT index={rec['worker_index']} stop_proven={rec.get('stop_proven')}")
        if out and not rec["ok"]:
            print(out, end="" if out.endswith("\n") else "\n")
        d = rec.get("data")
        if isinstance(d, dict):
            total_tests += int(d.get("tests_run", 0))
            total_skip += int(d.get("skipped", 0))
            total_fail += int(d.get("failures", 0))
            total_err += int(d.get("errors", 0))
            outcomes.extend(d.get("outcomes") or [])
            if d.get("worker_pid") is not None:
                pids.append(int(d["worker_pid"]))
            timings.append({
                "worker_index": rec["worker_index"], "worker_pid": d.get("worker_pid"),
                "started_at": d.get("started_at"), "ended_at": d.get("ended_at"),
            })
        if not rec["ok"]:
            all_ok = False
    if collect_meta is not None:
        collect_meta.update({
            "tests_run": total_tests, "skipped": total_skip,
            "failures": total_fail, "errors": total_err, "outcomes": outcomes,
            "worker_pids": pids, "shard_timings": timings,
            "timed_out_shards": sorted(r["worker_index"] for r in records if r.get("timed_out")),
            "fallback_reason": fallback_reason,
            "reap_outcomes": {k: dict(v) for k, v in reap_outcomes.items()},
        })
    return (all_ok, total_tests)
