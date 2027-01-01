"""Review a verified rolling frontier once, retaining exact per-package provenance."""
from __future__ import annotations

from synodx.orchestration.dispatch.wave_outcome_barrier import FeatureWaveBarrier
from synodx.runtime.paths import resolve_project_runtime_dir
from synodx.storage.ledgers.store_locked_json import canonical_digest, locked_file


def _group_package(items):
    identities = [(wp["wp_id"], revision, canonical_digest(wp)) for wp, revision in items]
    return dict(wp_id="batch-" + canonical_digest(identities)[:28], stage_id=items[0][0]["stage_id"],
                members={key: [revision, digest] for key, revision, digest in identities},
                declared_write_set=sorted(p for wp, _ in items for p in wp["declared_write_set"]),
                task_markdown="逐项核查以下已验证成果。退回时注明受影响的包 ID 及文件。\n" +
                "\n".join(f"### {wp['wp_id']}\n{wp['task_markdown']}" for wp, _ in items))


def partition_reviews(items, policy, sizes, *, major=(), max_bytes=None):
    """Keep independent stages, risk boundaries and the existing packaged transport limit."""
    from synodx.orchestration.dispatch.working_tree_diff import DEFAULT_PACKAGED_CONTEXT_MAX_BYTES
    budget = DEFAULT_PACKAGED_CONTEXT_MAX_BYTES if max_bytes is None else max_bytes
    key = "milestone_max_write_set_files" if policy.get("milestone_enabled") else "max_write_set_files"
    limit = min(20, policy.get(key, 8))
    group, paths, used, boundary = [], set(), 0, None
    for wp, revision in items:
        ident = wp["wp_id"]
        current = (wp["stage_id"], ident in major)
        names = {path.casefold() for path in wp["declared_write_set"]}
        size = sizes[ident]
        if group and (boundary != current or paths & names or len(paths | names) > limit or used + size > budget):
            yield group
            group, paths, used = [], set(), 0
        group.append((wp, revision))
        boundary = current
        paths.update(names)
        used += size
    if group:
        yield group


def _plan_groups(owner, items):
    from synodx.orchestration.dispatch.working_tree_diff import (
        build_working_tree_packaged_context, DEFAULT_PACKAGED_CONTEXT_MAX_BYTES,
    )
    from synodx.policy.plan_review.routine_review_scope_policy import resolve_minimum_required_review_scope
    sizes, major = {}, set()
    for wp, _ in items:
        paths = wp["declared_write_set"]
        scope = resolve_minimum_required_review_scope(owner.cfg, paths, project_root=owner.root)
        if scope["effective_scope"] == "major":
            major.add(wp["wp_id"])
        bundle = build_working_tree_packaged_context(owner.root, write_set=paths)
        sizes[wp["wp_id"]] = (bundle.get("summary") or {}).get("total_bytes", DEFAULT_PACKAGED_CONTEXT_MAX_BYTES)
    return partition_reviews(items, owner.cfg["routine_package_review_policy"], sizes, major=major)


def _affected(text, wp):
    # Only exact identifiers and paths can select a package for re-execution.
    import re
    return any(re.search(r"(?<![\w./-])" + re.escape(token) + r"(?![\w./-])", text)
               for token in (wp["wp_id"], *wp["declared_write_set"]))


def _verify_locally(barrier, items):
    failed = {}
    for wp, revision in items:
        candidate = barrier._load(wp, "candidate")
        anchor = barrier._anchor(wp)
        if candidate["revision"] != revision or candidate["anchor"] != anchor:
            raise ValueError("feature_candidate_drift")
        failure = barrier.check(wp) if barrier.check else None
        if failure:
            barrier._save(wp, "feedback", dict(text=failure))
            barrier._save(wp, f"verification-{revision}", dict(anchor=anchor, failure=failure))
            failed[wp["wp_id"]] = dict(status="repair", code="feature_verifier_rejected")
    return failed


def _review_group(owner, items):
    barrier = owner.barrier
    group = _group_package(items)
    metadata = barrier._metadata(group, 0)
    if owner.cfg["routine_package_review_policy"].get("milestone_enabled") and len(items) > 1:
        metadata["kind"] = "milestone"
    from synodx.orchestration.plan_review.review_trigger import route_work
    decision = route_work(owner.root, owner.cfg, metadata, group["declared_write_set"])
    if not decision.get("ok") or decision["execution_head"] != barrier.head:
        raise ValueError("feature_group_not_authorized")
    candidates = [barrier._load(wp, "candidate") for wp, _ in items]
    if any(row["anchor"] != barrier._anchor(wp) for row, (wp, _) in zip(candidates, items)):
        raise ValueError("feature_candidate_drift")
    authors = sorted({family for row in candidates for family in row["authors"]})
    # Only the actual packages have verifiers. No synthetic work or synthetic vote is created.
    reviewer = FeatureWaveBarrier(owner.root, owner.directory, owner.plan, owner.anchor, None, barrier.audit)
    snapshot = reviewer._anchor(group)
    if reviewer.head != barrier.head or not owner._active():
        raise ValueError("feature_binding_changed")
    reviewer._save(group, "candidate", dict(anchor=snapshot, revision=0, authors=authors))
    outcome = reviewer._review(group, 0, metadata)
    if outcome["status"] == "accepted":
        digest = canonical_digest(reviewer._load(group, "accepted"))
        for wp, revision in items:
            candidate = barrier._load(wp, "candidate")
            if candidate["anchor"] != barrier._anchor(wp):
                raise ValueError("feature_candidate_drift")
            barrier._save(wp, "accepted", dict(package=wp, anchor=candidate["anchor"], revision=revision,
                          group_id=group["wp_id"], group_digest=digest))
        return {wp["wp_id"]: outcome for wp, _ in items}
    if outcome["status"] == "repair":
        feedback = reviewer._load(group, "feedback")
        named = [wp for wp, _ in items if _affected(feedback["text"], wp)]
        if named or len(items) == 1:
            affected = named or [items[0][0]]
            for wp in affected:
                barrier._save(wp, "feedback", feedback)
            return {wp["wp_id"]: outcome for wp in affected}
        outcome = dict(status="hold", code="feature_feedback_unscoped")
    return {wp["wp_id"]: outcome for wp, _ in items}


def review_frontier(owner, items):
    """Check all candidates before allocating seats. A local failure spends no review."""
    lock = resolve_project_runtime_dir(owner.root) / "ephemeral-worktree"
    from synodx.runtime.execution.process_env_policy import runtime_timeout
    with locked_file(lock, timeout_sec=runtime_timeout("WAVE_LOCK"),
                     lock_error_factory=lambda: TimeoutError("feature_audit_lock_failed")):
        from synodx.orchestration.dispatch.business_dag_helpers import verify_pending_inputs
        verify_pending_inputs(owner, [wp for wp, _ in items])
        failures = _verify_locally(owner.barrier, items)
        if failures:
            return failures
        results = {}
        for group in _plan_groups(owner, items):
            observed = _review_group(owner, group)
            results.update(observed)
            if any(item["status"] != "accepted" for item in observed.values()):
                break
        return results


def group_checkpoint(barrier, wp, approved):
    """Check membership in the actual aggregate receipt rather than minting a child PASS."""
    group = dict(wp_id=approved["group_id"])
    proof = barrier._load(group, "accepted")
    if canonical_digest(proof) != approved["group_digest"] or proof["package"]["wp_id"] != group["wp_id"]:
        raise ValueError("feature_group_evidence_changed")
    expected = [approved["revision"], canonical_digest(wp)]
    if proof["package"]["members"].get(wp["wp_id"]) != expected:
        raise ValueError("feature_group_membership_changed")
    subset = [entry for entry in proof["anchor"]["files"] if entry["path"] in wp["declared_write_set"]]
    if (subset != approved["anchor"]["files"]
            or proof["anchor"]["head_commit"] != approved["anchor"]["head_commit"]):
        raise ValueError("feature_group_scope_changed")
    return group, proof


def _review_ready(state, path, packages, review_batch, max_repairs):
    from synodx.orchestration.pipeline.stage_state import _apply_feature_outcome
    from synodx.storage.ledgers.store_locked_json import atomic_write_json
    steps = state['steps']
    ready = [(wp, steps[key]['revision']) for key, wp in packages.items()
             if steps[key]['status'] == 'review_pending']
    if not ready:
        return False
    for wp, _ in ready:
        steps[wp['wp_id']]['status'] = 'reviewing'
    atomic_write_json(path, state)
    try:
        results = review_batch(ready)
        if (not results or not set(results) <= {wp['wp_id'] for wp, _ in ready}
                or any(not isinstance(row, dict) for row in results.values())):
            raise ValueError('review_group_result_missing')
    except Exception as exc:
        results = {wp['wp_id']: dict(status='hold', code=str(exc)[:120]) for wp, _ in ready}
    for wp, _ in ready:
        key = wp['wp_id']
        if key not in results:
            steps[key]['status'] = 'review_pending'
        else:
            outcome = dict(ok=True, result=results[key])
            _apply_feature_outcome(state, key, 'review', outcome, max_repairs)
    atomic_write_json(path, state)
    return True
