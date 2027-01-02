"""Layer 1: Declarative registry of repository external I/O exits and thread pools."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ExternalIoExitSpec:
    exit_id: str
    category: str
    module_path: str
    symbols: tuple[str, ...]
    policy: str  # "intercept" | "hermetic_or_stub" | "deny_in_replay" | "infra_non_replay"
    exchange_type: str | None = None
    notes: str = ""


@dataclass(frozen=True)
class ThreadPoolSiteSpec:
    module_path: str
    classification: str  # "propagated" | "infra_whitelist" | "pool_implementation"
    reason: str


EXTERNAL_IO_EXIT_REGISTRY: tuple[ExternalIoExitSpec, ...] = (
    ExternalIoExitSpec(
        exit_id="io.cli.mobile_launch",
        category="cli_declarative_executor",
        module_path="synodx/orchestration/mobile/mobile_task_executor.py",
        symbols=("_launch",),
        policy="intercept",
        exchange_type="CliLaunchRawExchange",
        notes="Returns 11-tuple into real _outcome() with optional output_file_bytes/file_mutations/OSError.",
    ),
    ExternalIoExitSpec(
        exit_id="io.cli.mobile_process",
        category="cli_declarative_executor",
        module_path="synodx/telemetry/watchdog/mobile_task_executor_process.py",
        symbols=("launch_executor_process",),
        policy="intercept",
        exchange_type="CliLaunchRawExchange",
        notes="Deepest process launcher behind mobile_task_executor._launch.",
    ),
    ExternalIoExitSpec(
        exit_id="io.cli.mobile_process_spawn",
        category="cli_declarative_executor",
        module_path="synodx/telemetry/watchdog/mobile_task_executor_process_helpers.py",
        symbols=("_spawn",),
        policy="intercept",
        exchange_type="CliLaunchRawExchange",
        notes="Raw subprocess.Popen spawn for declarative executor.",
    ),
    ExternalIoExitSpec(
        exit_id="io.pipeline.run_bounded",
        category="bounded_pipeline_subprocess",
        module_path="synodx/runtime/execution/runtime_execution_helpers.py",
        symbols=("run_bounded",),
        policy="intercept",
        exchange_type="BoundedSubprocessRawExchange",
        notes="Binds ReplaySubprocessHandle preserving prestart_boundary, custody, and log capture.",
    ),
    ExternalIoExitSpec(
        exit_id="io.pipeline.runtime_capture",
        category="bounded_pipeline_subprocess",
        module_path="synodx/runtime/execution/runtime_capture.py",
        symbols=("collect", "terminate_tree"),
        policy="intercept",
        exchange_type="BoundedSubprocessRawExchange",
        notes="Short-circuits OS taskkill/killpg when given a bound ReplaySubprocessHandle.",
    ),
    ExternalIoExitSpec(
        exit_id="io.pipeline.process_observation",
        category="bounded_pipeline_subprocess",
        module_path="synodx/runtime/process_observation.py",
        symbols=("observe_original",),
        policy="intercept",
        exchange_type="BoundedSubprocessRawExchange",
        notes="Emits replay_process_handle ONLY for seam-bound ReplaySubprocessHandle.",
    ),
    ExternalIoExitSpec(
        exit_id="io.probe.model_catalog",
        category="model_probe_io",
        module_path="synodx/runtime/discovery/runtime_model_probe.py",
        symbols=("_run_argv", "_read_source"),
        policy="intercept",
        exchange_type="ProbeSourceRawExchange",
        notes="Intercepts lowest probe I/O without bypassing probe_all_pools_cache_first.",
    ),
    ExternalIoExitSpec(
        exit_id="io.acp.stdio_transport",
        category="acp_stdio_transport",
        module_path="synodx/runtime/acp/acp_client_transport.py",
        symbols=("start", "_send_json", "close"),
        policy="intercept",
        exchange_type="AcpFrameStreamExchange",
        notes="Feeds NDJSON frames into real AcpStdioClient permission/budget/breaker logic.",
    ),
    ExternalIoExitSpec(
        exit_id="io.verifier.dispatch_explicit",
        category="explicit_verifier_cmd",
        module_path="synodx/interfaces/cli/dispatch_cmd_attempt_prep.py",
        symbols=("_run_explicit_verify",),
        policy="intercept",
        exchange_type="VerifierRawExchange",
        notes="Enforces verifier reentrancy ban and intercepts command execution in replay.",
    ),
    ExternalIoExitSpec(
        exit_id="io.verifier.packaged_patch",
        category="explicit_verifier_cmd",
        module_path="synodx/orchestration/dispatch/packaged_patch_executor.py",
        symbols=("_work_attempt",),
        policy="intercept",
        exchange_type="VerifierRawExchange",
        notes="Enforces verifier reentrancy ban and intercepts verify_cmd in replay.",
    ),
    ExternalIoExitSpec(
        exit_id="io.watchdog.headless",
        category="headless_watchdog_process",
        module_path="synodx/telemetry/watchdog/headless_subprocess_watchdog.py",
        symbols=("run_watched_subprocess",),
        policy="intercept",
        exchange_type="CliLaunchRawExchange",
        notes="Real OS process tree semantics separately verified by G-08-OS.",
    ),
    ExternalIoExitSpec(
        exit_id="io.watchdog.helpers",
        category="headless_watchdog_process",
        module_path="synodx/telemetry/watchdog/headless_watchdog_helpers.py",
        symbols=("terminate_process_tree", "_taskkill"),
        policy="intercept",
        exchange_type="CliLaunchRawExchange",
        notes="No-ops OS termination for bound replay handles.",
    ),
    ExternalIoExitSpec(
        exit_id="io.git.dispatch_prompt",
        category="local_git_ops",
        module_path="synodx/orchestration/dispatch/dispatch_prompt.py",
        symbols=("_stream_anchored_diff", "build_packaged_repo_context"),
        policy="hermetic_or_stub",
        exchange_type="LocalGitRawExchange",
        notes="Uses hermetic local git or pure-Python isolated snapshot in replay.",
    ),
    ExternalIoExitSpec(
        exit_id="io.git.working_tree_diff",
        category="local_git_ops",
        module_path="synodx/orchestration/dispatch/working_tree_diff.py",
        symbols=("resolve_head_commit", "_collect_working_tree_diff"),
        policy="hermetic_or_stub",
        exchange_type="LocalGitRawExchange",
        notes="Uses hermetic local git or pure-Python isolated snapshot in replay.",
    ),
    ExternalIoExitSpec(
        exit_id="io.git.worktree_integrator",
        category="local_git_ops",
        module_path="synodx/orchestration/dispatch/wave_worktree_integrator.py",
        symbols=("integrate_parallel_worktree_wave",),
        policy="hermetic_or_stub",
        exchange_type="LocalGitRawExchange",
        notes="Runs real hermetic git in L2 and transactional replay in L0/L1.",
    ),
    ExternalIoExitSpec(
        exit_id="io.git.fixture_freezer",
        category="local_git_ops",
        module_path="synodx/telemetry/trace/trace_fixture_freezer.py",
        symbols=("freeze_trace_fixture",),
        policy="hermetic_or_stub",
        exchange_type="LocalGitRawExchange",
        notes="Hermetic git or sanitized file snapshot; never writes inside .git/.",
    ),
    ExternalIoExitSpec(
        exit_id="io.worker.mcp_plan_review",
        category="subprocess_worker_spawn",
        module_path="synodx/interfaces/remote/mcp_plan_review_tools.py",
        symbols=("_start", "_feature_action", "_feature_main"),
        policy="deny_in_replay",
        exchange_type=None,
        notes="ContextVar does not cross OS subprocesses; fail-closed in replay.",
    ),
    ExternalIoExitSpec(
        exit_id="io.net.notification_webhook",
        category="network_and_notifications",
        module_path="synodx/telemetry/watchdog/notification_dedup_router.py",
        symbols=("_post_bytes",),
        policy="deny_in_replay",
        exchange_type=None,
        notes="Unconditionally raises replay_network_egress_denied during replay.",
    ),
    ExternalIoExitSpec(
        exit_id="io.git.dispatch_prompt_helpers",
        category="local_git_ops",
        module_path="synodx/orchestration/dispatch/dispatch_prompt_helpers.py",
        symbols=("_batch_check_blob_bytes", "_read_repo_blobs"),
        policy="hermetic_or_stub",
        exchange_type="LocalGitRawExchange",
        notes="Local git blob inspection helper used by dispatch_prompt.",
    ),
    ExternalIoExitSpec(
        exit_id="io.net.e2ee_blind_relay",
        category="network_and_notifications",
        module_path="synodx/interfaces/remote/e2ee_blind_relay.py",
        symbols=("_post_pending", "pump_once"),
        policy="deny_in_replay",
        exchange_type=None,
        notes="Unconditionally raises replay_network_egress_denied during replay.",
    ),
    ExternalIoExitSpec(
        exit_id="io.infra.dashboard_server",
        category="infra_non_replay",
        module_path="synodx/interfaces/dashboard/dashboard_server.py",
        symbols=("serve_dashboard",),
        policy="infra_non_replay",
        notes="Interactive HTTP server process management; not replay-reachable.",
    ),
    ExternalIoExitSpec(
        exit_id="io.infra.dashboard_service_manager",
        category="infra_non_replay",
        module_path="synodx/interfaces/dashboard/dashboard_service_manager.py",
        symbols=("start_dashboard_service",),
        policy="infra_non_replay",
        notes="Detached dashboard daemon launcher; not replay-reachable.",
    ),
    ExternalIoExitSpec(
        exit_id="io.infra.dashboard_self_recovery",
        category="infra_non_replay",
        module_path="synodx/interfaces/dashboard/dashboard_self_recovery.py",
        symbols=("probe_dashboard_health",),
        policy="infra_non_replay",
        notes="Localhost dashboard health probe; not replay-reachable.",
    ),
    ExternalIoExitSpec(
        exit_id="io.infra.public_tunnel_manager",
        category="infra_non_replay",
        module_path="synodx/interfaces/remote/public_tunnel_manager.py",
        symbols=("start_tunnel",),
        policy="infra_non_replay",
        notes="Optional external tunnel daemon launcher; not replay-reachable.",
    ),
)


THREAD_POOL_SITE_REGISTRY: tuple[ThreadPoolSiteSpec, ...] = (
    ThreadPoolSiteSpec("synodx/runtime/execution/context_propagation.py", "pool_implementation", "L1 ContextPropagatingPool owner"),
    ThreadPoolSiteSpec("synodx/interfaces/cli/dispatch_audit_wave.py", "propagated", "Parallel audit wave seats"),
    ThreadPoolSiteSpec("synodx/interfaces/cli/dispatch_wave_worker.py", "propagated", "Parallel wave WP workers"),
    ThreadPoolSiteSpec("synodx/interfaces/cli/dispatch_working_tree_runner.py", "propagated", "Parallel working-tree audit seats"),
    ThreadPoolSiteSpec("synodx/orchestration/dispatch/dispatch_probe.py", "propagated", "Parallel pool probes"),
    ThreadPoolSiteSpec("synodx/orchestration/dispatch/wave_worktree_integrator.py", "propagated", "Parallel worktree integration"),
    ThreadPoolSiteSpec("synodx/orchestration/pipeline/runner_review_control.py", "propagated", "Pipeline review dispatch"),
    ThreadPoolSiteSpec("synodx/orchestration/pipeline/stage_state.py", "propagated", "Pipeline stage execution"),
    ThreadPoolSiteSpec("synodx/orchestration/plan_review/automated_plan_review_runner.py", "propagated", "Plan review R1/R2 seats"),
    ThreadPoolSiteSpec("synodx/orchestration/plan_review/plan_review_recovery.py", "propagated", "Plan review recovery seats"),
    ThreadPoolSiteSpec("synodx/runtime/discovery/runtime_model_probe.py", "propagated", "Live model catalog probe"),
    ThreadPoolSiteSpec("synodx/telemetry/gc/coordination_exit_runner.py", "propagated", "Coordination exit tasks"),
    ThreadPoolSiteSpec("synodx/interfaces/governance/verify_shard_runner.py", "infra_whitelist", "Outer verify shard launcher; not replay-reachable"),
    ThreadPoolSiteSpec("synodx/interfaces/remote/mcp_gateway.py", "infra_whitelist", "Outer MCP stdio frame gateway; process boundary"),
)


def registered_external_io_paths() -> frozenset[str]:
    return frozenset(item.module_path for item in EXTERNAL_IO_EXIT_REGISTRY)


def allowed_bare_thread_pool_paths() -> frozenset[str]:
    return frozenset(
        item.module_path
        for item in THREAD_POOL_SITE_REGISTRY
        if item.classification in ("pool_implementation", "infra_whitelist")
    )
