"""Extracted submodule ``collaboration_doc_helpers`` from ``collaboration_doc_governance.py``."""

import hashlib
import json
import os
import re
from collections.abc import Mapping, Sequence
from pathlib import Path


ALLOWED_MATURITY_STAGES = ("design_draft", "design_accepted", "bounded_overlay_accepted", "dogfood_verified", "merged_to_main", "released")


ALLOWED_COVERAGES = ("bounded_component", "full_item")


class DocGovernanceError(ValueError):
    def __init__(self, code: str, message: str = ""):
        super().__init__(message or code)
        self.code = code


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _sequence(value):
    return isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray))


def normalize_identity_set(value) -> set[str] | None:
    if not _sequence(value):
        return None
    result = set()
    for item in value:
        if not isinstance(item, str):
            return None
        clean = item.strip().casefold()
        if not clean or clean == "unknown":
            return None
        result.add(clean)
    return result


def _sha(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def canonical_doc_key(path: str | os.PathLike) -> str:
    if not isinstance(path, (str, os.PathLike)):
        raise DocGovernanceError("invalid_file_ref")
    try:
        value = os.fspath(path)
        if not isinstance(value, str) or not value.strip() or "\x00" in value:
            raise ValueError
        return os.path.normcase(os.path.realpath(os.path.abspath(value))).replace("\\", "/")
    except (TypeError, ValueError, OSError):
        raise DocGovernanceError("invalid_file_ref") from None


def validate_file_ref(ref: Mapping) -> dict[str, str]:
    if not isinstance(ref, Mapping):
        raise DocGovernanceError("invalid_file_ref")
    path = ref.get("path")
    if not _text(path) or any(c in path for c in "\x00\n\r") or not _sha(ref.get("sha256")):
        raise DocGovernanceError("invalid_file_ref")
    if "owner_role" in ref and not isinstance(ref["owner_role"], str):
        raise DocGovernanceError("invalid_file_ref")
    result = {"path": path, "sha256": ref["sha256"]}
    if "owner_role" in ref:
        result["owner_role"] = ref["owner_role"]
    return result


def _validate_item(item):
    if not isinstance(item, Mapping):
        raise DocGovernanceError("invalid_roadmap_items")
    rid, work, deps = item.get("roadmap_item_id"), item.get("work_ref"), item.get("depends_on")
    if not _text(rid) or not _text(work) or not isinstance(item.get("requirement"), str):
        raise DocGovernanceError("invalid_roadmap_items")
    if item.get("coverage") not in ALLOWED_COVERAGES or not _sequence(deps):
        raise DocGovernanceError("invalid_roadmap_items")
    if any(not _text(dep) for dep in deps) or len(set(deps)) != len(deps) or rid in deps:
        raise DocGovernanceError("invalid_roadmap_items")
    result = dict(item)
    result["depends_on"] = list(deps)
    return result


def _check_cycles(items):
    graph = {item["roadmap_item_id"]: item["depends_on"] for item in items}
    states = {}
    for root in graph:
        if states.get(root) == 2:
            continue
        stack = [(root, False)]
        while stack:
            node, exiting = stack.pop()
            if exiting:
                states[node] = 2
                continue
            if states.get(node) == 1:
                raise DocGovernanceError("cyclic_roadmap_dependency")
            if states.get(node) == 2:
                continue
            states[node] = 1
            stack.append((node, True))
            stack.extend((dep, False) for dep in reversed(graph[node]))


def validate_roadmap_items(items: Sequence[Mapping]) -> list[dict]:
    if not _sequence(items):
        raise DocGovernanceError("invalid_roadmap_items")
    result = [_validate_item(item) for item in items]
    ids = [item["roadmap_item_id"] for item in result]
    works = [item["work_ref"] for item in result]
    if len(set(ids)) != len(ids) or len(set(works)) != len(works):
        raise DocGovernanceError("roadmap_identity_conflict")
    known = set(ids)
    if any(dep not in known for item in result for dep in item["depends_on"]):
        raise DocGovernanceError("unknown_roadmap_dependency")
    _check_cycles(result)
    return result


def validate_roadmap_prefix_migration(previous_items: Sequence[Mapping], proposed_items: Sequence[Mapping]) -> list[dict]:
    previous = validate_roadmap_items(previous_items)
    proposed = validate_roadmap_items(proposed_items)
    if len(proposed) < len(previous):
        raise DocGovernanceError("roadmap_item_removed")
    old_ids = {item["roadmap_item_id"] for item in previous}
    for old, new in zip(previous, proposed):
        if old["roadmap_item_id"] != new["roadmap_item_id"] and new["roadmap_item_id"] in old_ids:
            raise DocGovernanceError("roadmap_item_reordered")
    for old, new in zip(previous, proposed):
        if any(old[key] != new[key] for key in ("roadmap_item_id", "work_ref", "coverage", "depends_on")):
            raise DocGovernanceError("roadmap_item_replaced")
    return proposed


def _pin(pin):
    if not isinstance(pin, Mapping) or not all(_text(pin.get(k)) for k in ("pin_owner_id", "path", "exit_condition")):
        raise DocGovernanceError("invalid_active_pin")
    if not _sha(pin.get("sha256")) or any(c in pin["path"] for c in "\x00\n\r"):
        raise DocGovernanceError("invalid_active_pin")
    return dict(pin)


def _disk_sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest() if os.path.isfile(path) else None


def evaluate_doc_update_gate(doc_refs: Mapping[str, Mapping], *, active_pins: Sequence[Mapping] = (), disk_sha_fn=None) -> dict:
    if not isinstance(doc_refs, Mapping) or not doc_refs or any(not _text(k) for k in doc_refs):
        raise DocGovernanceError("invalid_file_ref")
    if not _sequence(active_pins):
        raise DocGovernanceError("invalid_active_pin")
    if disk_sha_fn is not None and not callable(disk_sha_fn):
        raise DocGovernanceError("invalid_sha_reader")
    pins = [_pin(pin) for pin in active_pins]
    indexed = [(canonical_doc_key(pin["path"]), pin) for pin in pins]
    reader = disk_sha_fn if disk_sha_fn is not None else _disk_sha
    slots, referenced_keys = {}, set()
    for slot, raw_ref in sorted(doc_refs.items()):
        ref = validate_file_ref(raw_ref)
        key = canonical_doc_key(ref["path"])
        referenced_keys.add(key)
        actual = reader(ref["path"])
        matched = [pin for pin_key, pin in indexed if pin_key == key]
        slots[slot] = {"ref": ref, "actual_sha256": actual, "ref_drift": actual != ref["sha256"],
                       "pin_drift": any(actual != p["sha256"] or ref["sha256"] != p["sha256"] for p in matched),
                       "blocking_pins": matched, "exit_conditions": [p["exit_condition"] for p in matched],
                       "decision": "in_place_blocked_stage_successor" if matched else "direct_fenced_update_allowed"}
    unreferenced_drifted = [pin["path"] for key, pin in indexed
                            if key not in referenced_keys and reader(pin["path"]) != pin["sha256"]]
    return {"slots": slots, "all_pins_intact": not any(s["pin_drift"] for s in slots.values()) and not unreferenced_drifted,
            "unreferenced_drifted_pins": tuple(unreferenced_drifted),
            "pinned_slots": tuple(k for k, v in slots.items() if v["blocking_pins"]),
            "updatable_slots": tuple(k for k, v in slots.items() if not v["blocking_pins"])}


def _gate_slot(gate_report, doc_slot, ref):
    if not isinstance(gate_report, Mapping) or not isinstance(gate_report.get("slots"), Mapping) or doc_slot not in gate_report["slots"]:
        raise DocGovernanceError("invalid_gate_report")
    slot = gate_report["slots"][doc_slot]
    if not isinstance(slot, Mapping) or any(k not in slot for k in ("ref", "decision", "blocking_pins", "exit_conditions")):
        raise DocGovernanceError("invalid_gate_report")
    if not _sequence(slot["blocking_pins"]) or not _sequence(slot["exit_conditions"]):
        raise DocGovernanceError("invalid_gate_report")
    if slot.get("pin_drift"):
        raise DocGovernanceError("active_pin_drift_detected")
    slot_ref = validate_file_ref(slot["ref"])
    if (canonical_doc_key(ref["path"]) != canonical_doc_key(slot_ref["path"])
            or ref["sha256"] != slot_ref["sha256"] or slot.get("ref_drift")):
        raise DocGovernanceError("gate_ref_mismatch")
    return slot


def stage_governed_doc_successor(*, doc_slot: str, current_ref: Mapping, proposed_sections: Sequence[Mapping], gate_report: Mapping, roadmap_migration: Mapping | None = None) -> dict:
    ref = validate_file_ref(current_ref)
    slot = _gate_slot(gate_report, doc_slot, ref)
    if not _sequence(proposed_sections) or not proposed_sections:
        raise DocGovernanceError("invalid_successor_sections")
    sections = []
    for section in proposed_sections:
        if not isinstance(section, Mapping) or not all(_text(section.get(k)) for k in ("section_id", "title", "summary")):
            raise DocGovernanceError("invalid_successor_sections")
        sections.append(dict(section))
    migrated = None
    if roadmap_migration is not None:
        if not isinstance(roadmap_migration, Mapping) or "previous_items" not in roadmap_migration or "proposed_items" not in roadmap_migration:
            raise DocGovernanceError("invalid_roadmap_items")
        migrated = validate_roadmap_prefix_migration(roadmap_migration["previous_items"], roadmap_migration["proposed_items"])
    body = {"schema": "governed-doc-successor-proposal/1", "doc_slot": doc_slot, "base_ref": ref,
            "gate_decision": slot["decision"], "blocking_pins": list(slot["blocking_pins"]),
            "exit_conditions": list(slot["exit_conditions"]), "proposed_sections": sections,
            "roadmap_migration_valid": roadmap_migration is not None, "roadmap_proposed_items": migrated}
    encoded = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return dict(body, proposal_digest=hashlib.sha256(encoded).hexdigest())


_CONFIG_VIEW_UNSET = object()


def _validate_root_arg(root):
    """Validate a caller-supplied trusted root and return its resolved path."""
    if root is None or not isinstance(root, (str, os.PathLike)):
        raise DocGovernanceError("invalid_config_view")
    try:
        text = os.fspath(root)
    except (TypeError, ValueError):
        raise DocGovernanceError("invalid_config_view") from None
    if not isinstance(text, str) or not text.strip():
        raise DocGovernanceError("invalid_config_view")
    try:
        resolved = Path(text).resolve()
    except (TypeError, ValueError, OSError):
        raise DocGovernanceError("invalid_config_view") from None
    if not resolved.is_dir():
        raise DocGovernanceError("invalid_config_view")
    return resolved
