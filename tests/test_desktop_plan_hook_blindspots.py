"""Regression tests for Slice 1 (Track C): Desktop Plan hook intent, turn-state, and lock safety."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from synodx.interfaces.remote import desktop_plan_hook_runner as hook_mod
from synodx.interfaces.remote.desktop_plan_hook_runner import evaluate_desktop_plan_hook
from synodx.orchestration.projects.project_external_onboarder import onboard_external_project


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Tester"], check=True, capture_output=True)
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "app.py"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "init"], check=True, capture_output=True)


class DesktopPlanHookBlindspotsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="synodx-hook-c1-")
        self.base = Path(self._tmp.name)
        self.registry = self.base / "onboarded-projects.json"
        self._saved_reg = os.environ.get("SYNODX_REGISTRY_PATH")
        os.environ["SYNODX_REGISTRY_PATH"] = str(self.registry)
        self.repo = self.base / "managed-repo"
        _init_git_repo(self.repo)
        onboard_external_project(self.repo, mode="observe", registry_path=self.registry)

    def tearDown(self) -> None:
        if self._saved_reg is None:
            os.environ.pop("SYNODX_REGISTRY_PATH", None)
        else:
            os.environ["SYNODX_REGISTRY_PATH"] = self._saved_reg
        self._tmp.cleanup()

    def _agy(self, art_dir: Path, conv_id: str, text: str, *, inv_num: int = 0, perm: str = "") -> dict:
        payload: dict = {
            "hookEventName": "PreInvocation",
            "invocationNum": inv_num,
            "conversationId": conv_id,
            "artifactDirectoryPath": str(art_dir),
            "workspacePaths": [str(self.repo)],
            "lastUserInput": text,
        }
        if perm:
            payload["permissionMode"] = perm
        return evaluate_desktop_plan_hook("antigravity", payload)

    def test_ac1_positive_and_negative_corpus_across_all_three_hosts(self) -> None:
        positives = [
            "如何优化当前并发调度瓶颈",
            "优化并发调度以降低延迟",
            "为什么并发任务这么慢",
            "optimize parallel worktree latency",
            "为什么所有session的任务都这么慢？synodx 有实现了拆小包，并发处理的能力？",
        ]
        negatives = [
            "如何查看当前并发数",
            "怎么查调度日志",
            "git worktree list 怎么用",
            "延迟怎么看",
            "并发机制是什么",
            "show throughput by prefix",
            "worktree fixture",
            "查看提速前后的日志",
            "如何查看降延迟开关状态",
            "降延迟怎么看",
            "提速是多少",
            "> [ERROR] parallel latency slow fix",
            "```text\noptimize parallel latency fix\n```",
            'Explain this code:\n```python\nif line.startswith("```"):\n    print("optimize parallel latency")\n```',
        ]
        for idx, text in enumerate(positives):
            art = self.base / f"pos-art-{idx}"
            agy = self._agy(art, f"pos-{idx}", text)
            codex = evaluate_desktop_plan_hook(
                "codex", {"hook_event_name": "UserPromptSubmit", "cwd": str(self.repo), "prompt": text}
            )
            claude = evaluate_desktop_plan_hook(
                "claude", {"hook_event_name": "UserPromptSubmit", "cwd": str(self.repo), "prompt": text}
            )
            self.assertTrue(agy.get("injectSteps"), f"antigravity missed positive: {text}")
            self.assertIn("Pre-Proposal Gate", agy["injectSteps"][0]["systemMessage"]["systemMessage"])
            self.assertIn("coop_review_plan", codex["hookSpecificOutput"]["additionalContext"], text)
            self.assertIn("coop_review_plan", claude["hookSpecificOutput"]["additionalContext"], text)

        for idx, text in enumerate(negatives):
            art = self.base / f"neg-art-{idx}"
            self.assertEqual(self._agy(art, f"neg-{idx}", text), {}, f"antigravity false-positive: {text}")
            self.assertEqual(
                evaluate_desktop_plan_hook(
                    "codex", {"hook_event_name": "UserPromptSubmit", "cwd": str(self.repo), "prompt": text}
                ),
                {},
                f"codex false-positive: {text}",
            )
            self.assertEqual(
                evaluate_desktop_plan_hook(
                    "claude", {"hook_event_name": "UserPromptSubmit", "cwd": str(self.repo), "prompt": text}
                ),
                {},
                f"claude false-positive: {text}",
            )

    def test_ac2_turn_state_machine_incrementing_resetting_aba_and_rule3(self) -> None:
        art = self.base / "state-art"
        state_file = art / "scratch" / ".synodx_plan_hook_state.json"

        with mock.patch.object(hook_mod.time, "time", return_value=1000):
            r1 = self._agy(art, "c1", "如何优化当前并发调度瓶颈", inv_num=0)
            self.assertTrue(r1.get("injectSteps"))
            saved = json.loads(state_file.read_text(encoding="utf-8"))
            self.assertEqual(saved["c1"]["count"], 1)
            self.assertEqual(saved["c1"]["last_injected_ts"], 1000)
            self.assertEqual(saved["c1"]["last_seen_prompt_sha256"], saved["c1"]["last_injected_prompt_sha256"])

            # Same turn tool continuation (inv_num > 0) stays silent even after 120s
        with mock.patch.object(hook_mod.time, "time", return_value=1120):
            self.assertEqual(self._agy(art, "c1", "如何优化当前并发调度瓶颈", inv_num=1), {})
            # Same prompt inv=0 after 30s re-injects
            r_late = self._agy(art, "c1", "如何优化当前并发调度瓶颈", inv_num=0)
            self.assertTrue(r_late.get("injectSteps"))
            self.assertEqual(json.loads(state_file.read_text(encoding="utf-8"))["c1"]["count"], 2)

            # A -> ordinary query B (inv=2) -> A (inv=3) re-injects under incrementing invocationNum
            self.assertEqual(self._agy(art, "c1", "git status 看一下", inv_num=2), {})
            r_aba = self._agy(art, "c1", "如何优化当前并发调度瓶颈", inv_num=3)
            self.assertTrue(r_aba.get("injectSteps"))
            self.assertEqual(json.loads(state_file.read_text(encoding="utf-8"))["c1"]["count"], 3)

            # Distinct prompt under incrementing invocationNum re-injects
            r_new = self._agy(art, "c1", "优化并发调度以降低延迟", inv_num=4)
            self.assertTrue(r_new.get("injectSteps"))
            self.assertEqual(json.loads(state_file.read_text(encoding="utf-8"))["c1"]["count"], 4)

            # R1-02: Newline boundary changes quote scope (A -> B -> A must re-inject)
            self.assertTrue(self._agy(art, "c-nl", "> log:\noptimize parallel latency", inv_num=0).get("injectSteps"))
            self.assertEqual(self._agy(art, "c-nl", "> log: optimize parallel latency", inv_num=1), {})
            self.assertTrue(self._agy(art, "c-nl", "> log:\noptimize parallel latency", inv_num=2).get("injectSteps"))
            self.assertEqual(json.loads(state_file.read_text(encoding="utf-8"))["c-nl"]["count"], 2)

        # Rule 3: empty prompt + permissionMode=plan persists last_injected_ts and count, debounces within 30s
        with mock.patch.object(hook_mod.time, "time", return_value=2000):
            r3_a = self._agy(art, "c-empty", "", inv_num=0, perm="plan")
            self.assertTrue(r3_a.get("injectSteps"))
            s_empty = json.loads(state_file.read_text(encoding="utf-8"))["c-empty"]
            self.assertEqual(s_empty["last_injected_ts"], 2000)
            self.assertEqual(s_empty["count"], 1)
            self.assertEqual(s_empty["last_injected_prompt_sha256"], "")
        with mock.patch.object(hook_mod.time, "time", return_value=2010):
            self.assertEqual(self._agy(art, "c-empty", "", inv_num=0, perm="plan"), {})
            self.assertEqual(json.loads(state_file.read_text(encoding="utf-8"))["c-empty"]["last_injected_ts"], 2000)
        with mock.patch.object(hook_mod.time, "time", return_value=2035):
            self.assertTrue(self._agy(art, "c-empty", "", inv_num=0, perm="plan").get("injectSteps"))

    def test_ac2_legacy_bool_migration_and_multi_conversation_merge(self) -> None:
        art = self.base / "legacy-art"
        state_file = art / "scratch" / ".synodx_plan_hook_state.json"
        state_file.parent.mkdir(parents=True, exist_ok=True)
        state_file.write_text(json.dumps({"legacy-conv": True, "other-conv": True}), encoding="utf-8")

        # Legacy True upgrades and injects even when invocationNum > 0
        res = self._agy(art, "legacy-conv", "优化并发调度以降低延迟", inv_num=2)
        self.assertTrue(res.get("injectSteps"))
        data = json.loads(state_file.read_text(encoding="utf-8"))
        self.assertIsInstance(data["legacy-conv"], dict)
        self.assertEqual(data["legacy-conv"]["count"], 2)
        self.assertEqual(data["other-conv"], True)

        # Concurrent multi-conversation updates preserve every conversation key
        errors: list[Exception] = []

        def _worker(idx: int) -> None:
            try:
                out = self._agy(art, f"thr-{idx}", f"优化并发调度以降低延迟 {idx}", inv_num=0)
                if not out.get("injectSteps"):
                    errors.append(AssertionError(f"missing inject for thr-{idx}"))
            except Exception as exc:
                errors.append(exc)

        with mock.patch.object(hook_mod, "ANTIGRAVITY_LOCK_TIMEOUT_SEC", 0.5):
            threads = [threading.Thread(target=_worker, args=(i,)) for i in range(6)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        self.assertEqual(errors, [])
        merged = json.loads(state_file.read_text(encoding="utf-8"))
        self.assertIn("legacy-conv", merged)
        self.assertIn("other-conv", merged)
        for idx in range(6):
            self.assertEqual(merged[f"thr-{idx}"]["count"], 1)

    def test_ac2_fault_degradation_corrupt_cross_process_lock_reparse_and_claude_independence(self) -> None:
        # 1. Corrupt JSON fails open without clobbering corrupt file; consecutive calls both soft-inject
        art_corrupt = self.base / "corrupt-art"
        corrupt_file = art_corrupt / "scratch" / ".synodx_plan_hook_state.json"
        corrupt_file.parent.mkdir(parents=True, exist_ok=True)
        corrupt_file.write_text("{broken-json", encoding="utf-8")
        self.assertTrue(self._agy(art_corrupt, "c1", "优化并发调度以降低延迟", inv_num=0).get("injectSteps"))
        self.assertTrue(self._agy(art_corrupt, "c1", "优化并发调度以降低延迟", inv_num=1).get("injectSteps"))
        self.assertEqual(corrupt_file.read_text(encoding="utf-8"), "{broken-json")

        # 2. Cross-process held sidecar lock times out cleanly (~15ms), does not write, soft-injects
        art_lock = self.base / "lock-art"
        lock_state = art_lock / "scratch" / ".synodx_plan_hook_state.json"
        lock_path = lock_state.with_name(lock_state.name + ".lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        holder = subprocess.Popen(
            [
                sys.executable, "-c",
                "import sys, time; from pathlib import Path; "
                "from synodx.runtime.io_primitives import acquire_file_lock, release_file_lock; "
                "p = Path(sys.argv[1]); h = open(p, 'a+b'); acquire_file_lock(h); "
                "print('LOCKED', flush=True); time.sleep(3.0); release_file_lock(h); h.close()",
                str(lock_path),
            ],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            self.assertEqual(holder.stdout.readline().strip(), "LOCKED")
            t0 = time.monotonic()
            res = self._agy(art_lock, "c-lock", "优化并发调度以降低延迟", inv_num=0)
            elapsed = time.monotonic() - t0
            self.assertTrue(res.get("injectSteps"))
            self.assertLess(elapsed, 0.5)
            self.assertFalse(lock_state.exists())
        finally:
            holder.terminate()
            holder.wait(timeout=5)
            if holder.stdout:
                holder.stdout.close()
            if holder.stderr:
                holder.stderr.close()

        # 3. Atomic replace failure degrades soft-open without raising
        art_err = self.base / "replace-err-art"
        with mock.patch.object(hook_mod, "atomic_write_compact_json", side_effect=PermissionError("ro")):
            self.assertTrue(self._agy(art_err, "c-ro", "优化并发调度以降低延迟").get("injectSteps"))

        # 4. Pre-lock reparse check rejects art_dir, state_file, and .lock independently with zero side effects
        for label, target_kind in (("art", "art"), ("state", "state"), ("lock", "lock")):
            art_rep = self.base / f"reparse-{label}"
            st_p = art_rep / "scratch" / ".synodx_plan_hook_state.json"
            lk_p = st_p.with_name(st_p.name + ".lock")
            target_p = art_rep if target_kind == "art" else (st_p if target_kind == "state" else lk_p)
            with mock.patch.object(hook_mod, "is_reparse_point", side_effect=lambda p, tp=target_p: Path(p) == tp):
                self.assertTrue(self._agy(art_rep, f"c-{label}", "优化并发调度以降低延迟").get("injectSteps"))
            self.assertFalse((art_rep / "scratch").exists())
            self.assertFalse(lk_p.exists())

        # 5. Claude ExitPlanMode hard deny remains completely independent and fail-closed
        claude_deny = evaluate_desktop_plan_hook(
            "claude", {"hook_event_name": "PreToolUse", "cwd": str(self.repo), "tool_name": "ExitPlanMode"}
        )
        self.assertEqual(claude_deny["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_disconnected_recovery_directive_and_architecture_dual_review(self) -> None:
        impl_prompt = "按方案继续执行"
        arch_prompt = "新架构方案设计：重构工作包调度"
        for host in ("codex", "antigravity", "claude"):
            impl_payload: dict = {
                "cwd": str(self.repo),
                "prompt": impl_prompt,
                "hook_event_name": "UserPromptSubmit",
            }
            if host == "antigravity":
                impl_payload = {
                    "hookEventName": "PreInvocation",
                    "invocationNum": 0,
                    "conversationId": "impl-recovery",
                    "artifactDirectoryPath": str(self.base / "impl-recovery-art"),
                    "workspacePaths": [str(self.repo)],
                    "lastUserInput": impl_prompt,
                }
            impl_result = evaluate_desktop_plan_hook(host, impl_payload)
            if host == "antigravity":
                impl_text = impl_result["injectSteps"][0]["systemMessage"]["systemMessage"]
            else:
                impl_text = impl_result["hookSpecificOutput"]["additionalContext"]
            self.assertIn("coop_dispatch_wave", impl_text, host)
            for flag in ("--project", "--wave-manifest", "--slice-id", "--wave-dry-run"):
                self.assertIn(flag, impl_text, f"{host} missing {flag}")
            for token in (
                "MCP 未连接", "工具目录过旧", "同一", "task_id", "stage_id", "wp_id",
                "父摘要", "实际回执", "禁止重发", "改键绕过", "原租约", "授权交接", "改代码",
            ):
                self.assertIn(token, impl_text, f"{host} missing {token}")
            self.assertNotIn("coop_review_plan", impl_text, host)
            self.assertNotIn(str(self.repo), impl_text, host)
            self.assertNotIn(str(self.base), impl_text, host)

            arch_payload: dict = {
                "cwd": str(self.repo),
                "prompt": arch_prompt,
                "hook_event_name": "UserPromptSubmit",
            }
            if host == "antigravity":
                arch_payload = {
                    "hookEventName": "PreInvocation",
                    "invocationNum": 0,
                    "conversationId": "arch-dual-review",
                    "artifactDirectoryPath": str(self.base / "arch-dual-review-art"),
                    "workspacePaths": [str(self.repo)],
                    "lastUserInput": arch_prompt,
                }
            arch_result = evaluate_desktop_plan_hook(host, arch_payload)
            if host == "antigravity":
                arch_text = arch_result["injectSteps"][0]["systemMessage"]["systemMessage"]
            else:
                arch_text = arch_result["hookSpecificOutput"]["additionalContext"]
            self.assertIn("coop_review_plan", arch_text, host)
            self.assertIn("Round 1 Blind Review", arch_text, host)
            self.assertIn("Round 2 Cross-Review", arch_text, host)

    def test_ac3_in_process_latency_under_30ms_and_zero_subprocess(self) -> None:
        art = self.base / "perf-art"
        # Warm once to avoid first-import/first-dir creation overhead
        self._agy(art, "warm", "优化并发调度以降低延迟")
        samples_ms: list[float] = []
        with mock.patch("subprocess.run", side_effect=AssertionError("unexpected subprocess")):
            for idx in range(5):
                t0 = time.perf_counter()
                res = self._agy(art, "perf-1", f"优化并发调度以降低延迟 {idx}", inv_num=idx)
                samples_ms.append((time.perf_counter() - t0) * 1000.0)
                self.assertTrue(res.get("injectSteps"))
            t_deb = time.perf_counter()
            self.assertEqual(self._agy(art, "perf-1", "优化并发调度以降低延迟 4", inv_num=5), {})
            deb_ms = (time.perf_counter() - t_deb) * 1000.0
        samples_ms.sort()
        self.assertLess(samples_ms[len(samples_ms) // 2], 30.0)
        self.assertLess(deb_ms, 30.0)


if __name__ == "__main__":
    unittest.main()
