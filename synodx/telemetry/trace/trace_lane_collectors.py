"""Extracted submodule ``trace_lane_collectors`` from ``trace_lane_registry.py``."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from synodx.orchestration.projects.project_swimlane_topology import (
    ProjectSwimlaneError,
    build_project_swimlane_topology,
)
from synodx.policy.trace.trace_timeline_contract import TraceTimelineError
from synodx.telemetry.bootstrap.trellis_spec_plugin import (
    TRELLIS_PLUGIN_ID,
    index_trellis_workspace,
    resolve_trellis_plugin_state,
)
from synodx.policy.trace.trace_unified_helpers import (
    _duration_value,
    _optional_valid_ms,
    _text,
    _valid_ms,
)

from synodx.telemetry.trace.trace_lane_constants import (
    _PLUGIN_SOURCE_KIND,
    _PLUGIN_SOURCE_KINDS,
    _empty_diag,
    _flow,
    _marker,
    _plugin_diag_key,
    _track,
)
from synodx.telemetry.trace.trace_dispatch_collector import _collect_dispatch_telemetry
from synodx.telemetry.trace.trace_mobile_session_collector import (
    _collect_mobile_turns,
    _collect_session_ledger,
)
from synodx.telemetry.trace.trace_plan_cross_review import _collect_plan_cross_review, _stage_status


def _stage_span(node: Mapping, project_id: str) -> dict | None:
    node_id = _text(node.get("id"))
    if node_id is None:
        return None
    ts_missing = _optional_valid_ms(node.get("ts_ms")) is None
    span = {
        "span_id": node_id,
        "track_id": "project_stages",
        "source_kind": "project_stage",
        "source_record_id": node_id,
        "task_id": _text(node.get("task_id")),
        "stage_id": node_id,
        "topology_node_id": node_id,
        "project_id": project_id,
        "label": (
            _text(node.get("label"))
            or _text(node.get("title"))
            or node_id
        ),
        "status": _stage_status(node.get("status")),
        "ts_ms": _valid_ms(node.get("ts_ms")),
        "duration_ms": _duration_value(node.get("duration_ms")),
        "raw_detail": {
            "lane_id": node.get("lane_id"),
            "kind": node.get("kind"),
            "depends_on": list(node.get("depends_on") or []),
            "col": node.get("col"),
            "row": node.get("row"),
        },
    }
    if ts_missing:
        span["ts_missing"] = True
    return span


def _collect_project_stages(context: Mapping) -> dict:
    plugin_id = "builtin.project_stages"
    diag_key = _plugin_diag_key(plugin_id)
    diag = _empty_diag()
    topology = context.get("topology")
    if topology is None:
        try:
            topology = build_project_swimlane_topology(
                Path(context["project_root"]))
        except (ProjectSwimlaneError, OSError, ValueError):
            diag["unreadable"] += 1
            topology = None
    if not isinstance(topology, Mapping):
        return {
            "tracks": [], "spans": [], "flows": [], "markers": [],
            "diagnostics": {diag_key: diag},
        }
    project_id = _text(topology.get("project_id")) or context["project_id"]
    evidence = (
        _text(topology.get("topology_source"))
        or _text(topology.get("schema"))
        or "project-swimlane-topology/1"
    )
    spans = []
    nodes = topology.get("nodes")
    if isinstance(nodes, list):
        for node in nodes:
            if not isinstance(node, Mapping):
                continue
            span = _stage_span(node, project_id)
            if span is not None:
                spans.append(span)
    budget = context.get("flow_budget")
    if isinstance(budget, _PluginFlowBudget):
        budget.register_spans(spans)
    flows = []
    edges = topology.get("edges")
    if isinstance(edges, list):
        for index, edge in enumerate(edges):
            if not isinstance(edge, Mapping):
                continue
            source = _text(edge.get("from"))
            target = _text(edge.get("to"))
            if source is None or target is None:
                continue
            if budget is not None and not (
                    source in budget.span_ids and target in budget.span_ids):
                continue
            edge_id = _text(edge.get("id")) or f"{source}-{target}-{index}"
            key = (f"topology:{edge_id}", "depends_on", source, target, evidence)
            if budget is not None:
                if budget.offer(key):
                    budget.accept(_flow(*key))
            else:
                flows.append(_flow(*key))
    tracks = (
        [_track("project_stages", "Project Stages", plugin_id)]
        if spans else []
    )
    return {
        "tracks": tracks,
        "spans": spans,
        "flows": flows,
        "markers": [],
        "diagnostics": {diag_key: diag},
    }


def _collect_trellis_spec(context: Mapping) -> dict:
    plugin_id = "optional.trellis_spec"
    diag_key = _plugin_diag_key(plugin_id)
    diag = _empty_diag()
    state = resolve_trellis_plugin_state(
        context.get("effective_config"),
        in_flight_attempts=context.get("in_flight_attempts", 0),
    )
    if state != "enabled":
        return {
            "tracks": [], "spans": [], "flows": [], "markers": [],
            "diagnostics": {diag_key: diag},
        }
    index = index_trellis_workspace(
        Path(context["project_root"]), enabled=True)
    diag["unreadable"] = len(index.get("diagnostics") or [])
    spans: list[dict] = []
    markers: list[dict] = []
    for spec in index.get("specs") or []:
        path = _text(spec.get("path"))
        if path is None:
            continue
        spans.append({
            "span_id": f"trellis-spec:{path}",
            "track_id": "trellis_spec",
            "source_kind": "trellis_spec",
            "source_record_id": path,
            "project_id": context["project_id"],
            "label": f"Spec {path}",
            "status": "ok",
            "ts_ms": 0,
            "duration_ms": None,
            "raw_detail": {
                "size_bytes": spec.get("size_bytes"),
                "sha256": spec.get("sha256"),
            },
        })
        markers.append(_marker(
            f"trellis-spec:{path}", path, 0, "info", "trellis_spec"))
    for task in index.get("tasks") or []:
        name = _text(task.get("task_name"))
        if name is None:
            continue
        spans.append({
            "span_id": f"trellis-task:{name}",
            "track_id": "trellis_spec",
            "source_kind": "trellis_spec",
            "source_record_id": name,
            "task_id": name,
            "project_id": context["project_id"],
            "label": f"Task {name}",
            "status": "ok" if bool(task.get("has_prd")) else "not_started",
            "ts_ms": 0,
            "duration_ms": None,
            "raw_detail": {
                "has_prd": bool(task.get("has_prd")),
                "has_implement_jsonl": bool(task.get("has_implement_jsonl")),
            },
        })
        markers.append(_marker(
            f"trellis-task:{name}", f"Task {name}", 0, "info", "trellis_spec"))
    tracks = (
        [_track("trellis_spec", "Trellis Spec", plugin_id)]
        if spans or markers else []
    )
    return {
        "tracks": tracks,
        "spans": spans,
        "flows": [],
        "markers": markers,
        "diagnostics": {diag_key: diag},
    }


_DEFAULT_COLLECTORS = (
    ("builtin.dispatch_telemetry", _collect_dispatch_telemetry),
    ("builtin.mobile_turns", _collect_mobile_turns),
    ("builtin.session_ledger", _collect_session_ledger),
    ("builtin.plan_cross_review", _collect_plan_cross_review),
    ("builtin.project_stages", _collect_project_stages),
    ("optional.trellis_spec", _collect_trellis_spec),
)


class TraceLaneRegistry:
    """Mutable plugin registry for trace lane collectors."""

    def __init__(self) -> None:
        self._collectors: dict[str, object] = {}

    def register(self, plugin_id: str, collector_fn) -> None:
        if not isinstance(plugin_id, str) or not plugin_id.strip():
            raise TraceTimelineError("invalid_trace_plugin")
        if not callable(collector_fn):
            raise TraceTimelineError("invalid_trace_plugin")
        self._collectors[plugin_id.strip()] = collector_fn

    def list_plugins(self) -> list[str]:
        return sorted(self._collectors)

    def get(self, plugin_id: str):
        return self._collectors.get(plugin_id)


def default_trace_lane_registry() -> TraceLaneRegistry:
    registry = TraceLaneRegistry()
    for plugin_id, collector in _DEFAULT_COLLECTORS:
        registry.register(plugin_id, collector)
    return registry


def _normalize_source_filter(value: object) -> list[str] | None:
    if value is None:
        return None
    if isinstance(value, str):
        items = [value]
    else:
        try:
            items = list(value)
        except TypeError:
            items = []
    result = sorted({
        item.strip() for item in items
        if isinstance(item, str) and item.strip()
    })
    return result


def _active_plugins(plugin_ids: list[str], source_filter: list[str] | None) -> list[str]:
    if source_filter is None:
        return list(plugin_ids)
    allowed = set(source_filter)
    if TRELLIS_PLUGIN_ID in allowed:
        allowed.add("optional.trellis_spec")
    active = []
    for plugin_id in plugin_ids:
        source_kinds = _PLUGIN_SOURCE_KINDS.get(plugin_id)
        if source_kinds is None:
            single = _PLUGIN_SOURCE_KIND.get(plugin_id)
            source_kinds = (single,) if single else ()
        diag_key = _plugin_diag_key(plugin_id)
        if (
            plugin_id in allowed
            or diag_key in allowed
            or any(kind in allowed for kind in source_kinds)
        ):
            active.append(plugin_id)
    return active


class _PluginFlowBudget:
    """Bound visible unique plugin flow materialization during collection."""

    def __init__(self, max_flows: int, fail_on_flow_limit: bool) -> None:
        self.max_flows = max(0, int(max_flows))
        self.fail_on_flow_limit = fail_on_flow_limit
        self.span_ids: set[str] = set()
        self.seen_keys: set[tuple] = set()
        self.flows: list[dict] = []
        self.total_available = 0
        self.truncated = False

    def register_spans(self, raw_spans: object) -> None:
        if not isinstance(raw_spans, (list, tuple)):
            return
        for raw in raw_spans:
            span_id = _text(raw.get("span_id")) if isinstance(raw, Mapping) else None
            if span_id is not None:
                self.span_ids.add(span_id)

    def visible(self, flow: Mapping) -> bool:
        return (flow["from_endpoint_id"] in self.span_ids
                and flow["to_endpoint_id"] in self.span_ids)

    def offer(self, key: tuple) -> bool:
        if key in self.seen_keys:
            return False
        self.seen_keys.add(key)
        self.total_available += 1
        if len(self.flows) >= self.max_flows:
            self.truncated = True
            if self.fail_on_flow_limit:
                raise TraceTimelineError("trace_export_too_large")
            return False
        return True

    def accept(self, flow: dict) -> None:
        self.flows.append(flow)
