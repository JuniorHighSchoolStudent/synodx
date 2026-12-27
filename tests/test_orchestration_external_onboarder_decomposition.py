"""Decomposition tests for project_external_onboarder -> 3 L4 orchestration modules."""
from __future__ import annotations

import ast
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from synodx import project_external_onboarder as facade
from synodx.orchestration import (
    external_onboard_inspect as inspect_mod,
    external_onboard_publish as publish_mod,
    external_onboard_remote as remote_mod,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
FACADE_PATH = REPO_ROOT / "synodx" / "project_external_onboarder.py"
TEST_PATH = Path(__file__).resolve()
MODULE_PATHS = {
    "synodx/orchestration/external_onboard_inspect.py": inspect_mod,
    "synodx/orchestration/external_onboard_publish.py": publish_mod,
    "synodx/orchestration/external_onboard_remote.py": remote_mod,
}
INSPECT_SYMBOLS = (
    "PROJECT_SNAPSHOT_SCHEMA", "ONBOARDING_RECEIPT_SCHEMA", "REMOTE_IMPORT_RECEIPT_SCHEMA",
    "_SCP_URL_RE", "_REMOTE_HOST_RE", "_RESERVED_DEST_STEMS", "STANDARD_DOC_CANDIDATES",
    "_PYTHON_MARKERS", "_CONFIG_NAME", "_SNAPSHOT_NAME", "_ONBOARD_WORK_REF",
    "_ONBOARD_CLAIM", "_OTHER_GATES", "ExternalOnboardingError", "_require_directory",
    "_git_line", "_git_identity", "_uses_pytest", "_python_gate", "_ecosystem_gates",
    "_detected_docs", "_existing_config", "inspect_external_project", "_registered_entries",
    "_entry_root", "_runtime_config_project_id", "_same_runtime_dir",
    "_ownership_conflict_reasons", "_iter_arg_values", "_allowed_import_root_paths",
    "_registered_root_paths", "_assert_allowed_target", "inspect_allowed_project",
)
PUBLISH_SYMBOLS = (
    "_resolve_project_id", "_output_dir", "_project_config", "_json_bytes", "_atomic_replace",
    "_write_wal_files", "_wal_publish", "_relative_payloads", "_publish", "_receipt",
    "_require_dashboard_port", "_load_existing_config", "_reused_fields", "_bind_receipt",
    "onboard_external_project",
)
REMOTE_SYMBOLS = (
    "_clean_remote_url", "_parse_scheme_url", "_has_unsafe_text", "_valid_remote_host",
    "_parse_remote_url", "_validate_import_parent", "_derive_dest_name", "_call_dns_resolver",
    "_extract_resolved_ips", "_resolve_remote_ips", "_ip_is_disallowed", "_ensure_public_ips",
    "_canonical_pinned_ip", "_git_clone_env", "_build_clone_command", "_run_clone",
    "_cleanup_destination", "_verify_cloned_repo", "import_remote_project",
)
OWNERS = {
    "synodx/orchestration/external_onboard_inspect.py": INSPECT_SYMBOLS,
    "synodx/orchestration/external_onboard_publish.py": PUBLISH_SYMBOLS,
    "synodx/orchestration/external_onboard_remote.py": REMOTE_SYMBOLS,
}
ALL_SYMBOLS = INSPECT_SYMBOLS + PUBLISH_SYMBOLS + REMOTE_SYMBOLS


def _tree(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _function_lines(path: Path) -> list[tuple[str, int, int]]:
    return [
        (node.name, node.lineno, node.end_lineno)
        for node in ast.walk(_tree(path))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]


def _imported_modules(path: Path) -> set[str]:
    modules: set[str] = set()
    for node in ast.walk(_tree(path)):
        if isinstance(node, ast.ImportFrom):
            modules.add(node.module or "")
        elif isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
    return modules


def _probe_script(first_import: str) -> str:
    return (
        "import importlib\n"
        f"importlib.import_module({first_import!r})\n"
        "import synodx.project_external_onboarder as f\n"
        "from synodx.orchestration import external_onboard_inspect as i\n"
        "from synodx.orchestration import external_onboard_publish as p\n"
        "from synodx.orchestration import external_onboard_remote as r\n"
        "assert f.ExternalOnboardingError is i.ExternalOnboardingError\n"
        "assert f.inspect_external_project is i.inspect_external_project\n"
        "assert f.onboard_external_project is p.onboard_external_project\n"
        "assert f._parse_remote_url is r._parse_remote_url\n"
    )


class DecompositionStaticTests(unittest.TestCase):
    def test_module_and_function_line_limits(self) -> None:
        self.assertLessEqual(len(FACADE_PATH.read_text(encoding="utf-8").splitlines()), 160)
        for rel in MODULE_PATHS:
            path = REPO_ROOT / rel
            self.assertLessEqual(len(path.read_text(encoding="utf-8").splitlines()), 380, rel)
        paths = [FACADE_PATH, TEST_PATH] + [REPO_ROOT / rel for rel in MODULE_PATHS]
        for path in paths:
            for name, start, end in _function_lines(path):
                self.assertLessEqual(
                    end - start + 1, 100, f"{path.name}:{name} {start}-{end}")

    def test_clean_eof_single_trailing_newline(self) -> None:
        paths = [FACADE_PATH, TEST_PATH] + [REPO_ROOT / rel for rel in MODULE_PATHS]
        for path in paths:
            text = path.read_text(encoding="utf-8")
            self.assertTrue(text.endswith("\n"), path.name)
            self.assertFalse(text.endswith("\n\n"), path.name)
            self.assertEqual(text, text.rstrip() + "\n", path.name)

    def test_all_67_baseline_symbols_identity_snapshot(self) -> None:
        self.assertEqual(len(ALL_SYMBOLS), 67)
        self.assertEqual(len(set(ALL_SYMBOLS)), 67)
        for rel, names in OWNERS.items():
            module = MODULE_PATHS[rel]
            for name in names:
                self.assertTrue(hasattr(module, name), f"{rel}:{name}")
                self.assertTrue(hasattr(facade, name), f"facade:{name}")
                self.assertIs(getattr(facade, name), getattr(module, name), name)
                value = getattr(module, name)
                if callable(value):
                    self.assertEqual(value.__module__, module.__name__, name)
        self.assertIs(facade.ExternalOnboardingError, inspect_mod.ExternalOnboardingError)

    def test_zero_back_references_and_strict_dag(self) -> None:
        for rel in MODULE_PATHS:
            source = (REPO_ROOT / rel).read_text(encoding="utf-8")
            self.assertNotIn("project_external_onboarder", source, rel)
        inspect_imports = _imported_modules(REPO_ROOT / "synodx/orchestration/external_onboard_inspect.py")
        publish_imports = _imported_modules(REPO_ROOT / "synodx/orchestration/external_onboard_publish.py")
        remote_imports = _imported_modules(REPO_ROOT / "synodx/orchestration/external_onboard_remote.py")
        self.assertFalse(any("external_onboard_publish" in m or "external_onboard_remote" in m for m in inspect_imports))
        self.assertFalse(any("external_onboard_remote" in m for m in publish_imports))
        self.assertIn("external_onboard_inspect", publish_imports)
        self.assertIn("external_onboard_inspect", remote_imports)
        self.assertIn("external_onboard_publish", remote_imports)


class DecompositionDynamicTests(unittest.TestCase):
    def test_bidirectional_subprocess_imports(self) -> None:
        for first in (
            "synodx.project_external_onboarder",
            "synodx.orchestration.external_onboard_inspect",
            "synodx.orchestration.external_onboard_publish",
            "synodx.orchestration.external_onboard_remote",
        ):
            proc = subprocess.run(
                [sys.executable, "-B", "-c", _probe_script(first)],
                cwd=str(REPO_ROOT), capture_output=True, text=True,
            )
            self.assertEqual(proc.returncode, 0, f"{first}: {proc.stderr}")

    def test_behavioral_parity_inspect_and_observe_onboard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base_a = Path(tmp) / "a"
            base_b = Path(tmp) / "b"
            for base in (base_a, base_b):
                repo = base / "parity-repo"
                repo.mkdir(parents=True)
                (repo / "README.md").write_text("# parity\n", encoding="utf-8")
                (repo / "pyproject.toml").write_text(
                    "[tool.pytest.ini_options]\n", encoding="utf-8")
            repo_a = base_a / "parity-repo"
            repo_b = base_b / "parity-repo"
            inspected_a = facade.inspect_external_project(repo_a)
            inspected_b = inspect_mod.inspect_external_project(repo_b)
            self.assertEqual(self._normalize(inspected_a, base_a),
                             self._normalize(inspected_b, base_b))
            receipt_a = facade.onboard_external_project(
                repo_a, mode="observe", registry_path=base_a / "registry.json")
            receipt_b = publish_mod.onboard_external_project(
                repo_b, mode="observe", registry_path=base_b / "registry.json")
            self.assertEqual(self._normalize(receipt_a, base_a),
                             self._normalize(receipt_b, base_b))
            self.assertEqual(receipt_a["onboarding_status"], "created")
            cfg = repo_a / ".synodx" / "project-config.json"
            self.assertTrue(cfg.is_file())
            self.assertEqual(
                json.loads(cfg.read_text(encoding="utf-8"))["project_id"], "parity-repo")

    @staticmethod
    def _normalize(payload: dict, base: Path) -> dict:
        text = json.dumps(payload, sort_keys=True)
        return json.loads(text.replace(str(base).replace("\\", "\\\\"), "<base>"))

    def test_behavioral_parity_parse_remote_url(self) -> None:
        cases = (
            ("https://github.com/org/repo.git", {"scheme": "https", "host": "github.com", "port": 443, "path": "org/repo.git"}),
            ("git@github.com:org/repo.git", {"scheme": "ssh", "host": "github.com", "port": 22, "path": "org/repo.git"}),
            ("ssh://git@github.com:2222/org/repo.git", {"scheme": "ssh", "host": "github.com", "port": 2222, "path": "org/repo.git"}),
        )
        for url, expected in cases:
            with self.subTest(url=url):
                parsed = facade._parse_remote_url(url, ["github.com"])
                self.assertEqual(parsed, remote_mod._parse_remote_url(url, ["github.com"]))
                for key, value in expected.items():
                    self.assertEqual(parsed[key], value)
        for bad in ("-oProxyCommand=evil", "http://github.com/org/repo.git",
                    "https://evil.example/org/repo.git", "ext::sh -c evil"):
            with self.subTest(bad=bad):
                codes = []
                for module in (facade, remote_mod):
                    with self.assertRaises(module.ExternalOnboardingError) as caught:
                        module._parse_remote_url(bad, ["github.com"])
                    codes.append(caught.exception.code)
                self.assertEqual(codes[0], codes[1])


if __name__ == "__main__":
    unittest.main()
