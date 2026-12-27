"""同一 Store revision 的当前层与恢复投影。

范围：由一次纯函数产出当前层、恢复层和 STATUS 正文。历史层由 history_view 提供。
维护：Store.publish 单写这些投影文件。本模块不写盘。
状态：候选，未执行，未接收。来源：design §7.6、§7.8，验收 46 与 51 的义务层。
"""

from synodx.interfaces.views import roadmap_view
from synodx.orchestration.dispatch.dispatch_block import dispatch_blocks
from synodx.interfaces.views.history_view import (
    _invalid_tickets,
    build_history,
    unaccepted_findings,
    paginate_history,
)
from synodx.orchestration.dispatch.work_fact import collect_facts, reconcile_facts

from synodx.interfaces.views.current_view_helpers import (
    _layer,
    _public_item,
    build_current,
    build_recovery,
    status_text,
    successor_prompt,
    ADVISORY_KEYS,
    bounded_error,
)

from synodx.interfaces.views import (
    current_view_helpers as _current_view_helpers,
)
from synodx.runtime.facade_bridge import install_facade_bridge


def _goal_summary(state, head=None):
    """纯派生已提交 Goal 收据摘要；不 IO、不建第六文件；无 Goal 返回 None。

    经原 LC ``_load_rows`` 复算完整信封后取每 Goal 最新行；损坏无法复算且确有
    Goal 行时失败关闭为 ``status=unknown``，绝不伪装「无记录」回退。有 scope 的
    条目按传入 head 派生 binding_superseded；head 坏/项目不符时只标 unknown/False。
    """
    from synodx.policy.quorum import goal_scope
    raw = (state.get('data') or {}).get('lifecycle_receipts') or []
    present = isinstance(raw, list) and any(
        isinstance(row, dict) and isinstance(row.get('document'), dict)
        and row['document'].get('axis') == goal_scope.AXIS for row in raw)
    if not present:
        return None
    try:
        goal_ids = []
        for row in goal_scope.goal_rows(state):
            goal_id = row['document']['observation']['goal_id']
            if goal_id not in goal_ids:
                goal_ids.append(goal_id)
        goals = []
        for goal_id in goal_ids:
            row = goal_scope.latest_row(state, goal_id)
            observation = row['document']['observation']
            scope = observation.get('scope')
            entry = {
                'goal_id': goal_id,
                'operation': observation['operation'],
                'record_digest': row['record_digest'],
                'store_revision': row['store_revision'],
                'scope_digest': None if scope is None else scope['scope_digest'],
                'work_refs': [] if scope is None else [
                    work['work_ref'] for work in scope.get('work_scopes') or []]}
            if scope is not None:
                aligned = head is not None and head['project_id'] == scope['project_id']
                entry['binding_superseded'] = bool(
                    aligned and scope['binding_digest'] != head['binding_digest'])
                if not aligned:
                    entry['status'] = 'unknown'
            goals.append(entry)
    except (ValueError, KeyError, TypeError):
        return {'revision': state['revision'], 'goals': [], 'status': 'unknown'}
    if not goal_ids:
        return None
    return {'revision': state['revision'], 'goals': goals}


def _pin_only(state):
    """同 loaded revision 派生 pin-only held/pending 与最近退出依据（纯读）。"""
    from synodx.orchestration.pipeline import project_pin_reservation
    data = state.get('data') or {}
    receipts, claims = data.get('lifecycle_receipts') or [], data.get('claims') or []
    if not isinstance(receipts, list) or not isinstance(claims, list):
        return None
    axis = project_pin_reservation.AXIS
    relevant = [row for row in receipts if isinstance(row, dict)
                and isinstance(row.get('document'), dict)
                and row['document'].get('axis') == axis]
    if not relevant:
        return None
    held = [
        {'claim_id': claim.get('claim_id'), 'epoch': claim.get('epoch'),
         'work_ref': claim.get('work_ref')}
        for claim in claims if isinstance(claim, dict)
        and claim.get('occupancy') == 'held'
        and str(claim.get('idempotency_key') or '').startswith(
            project_pin_reservation.CLAIM_KEY_PREFIX)]
    released, pending, last_exit = set(), [], None
    for row in relevant:
        observation = row['document'].get('observation') or {}
        attempt = observation.get('attempt_id')
        if observation.get('operation') == 'release':
            released.add(attempt)
            last_exit = {'record_digest': row.get('record_digest'),
                         'reason': observation.get('reason'),
                         'store_revision': row.get('store_revision')}
        elif observation.get('operation') == 'reserve':
            pending.append({'record_digest': row.get('record_digest'),
                            'work_ref': row['document'].get('work_ref'),
                            'attempt_id': attempt})
    pending = [item for item in pending if item['attempt_id'] not in released]
    return {'held': held, 'pending': pending, 'last_exit': last_exit}


def _goal_holding(summary):
    """由已提交 Goal 摘要派生结构性扣留判定；无 Goal/机制未启用返回 None。

    只读摘要既有字段：顶层 status=unknown、任一条目 status=unknown 或
    binding_superseded=True 时返回 {unknown, blocked}；否则 None。blocked 为可辨认
    的受影响 WorkRef 集合，无法辨认时为空集（由调用方按全局未知扣留）。
    """
    if not isinstance(summary, dict):
        return None
    goals = [goal for goal in summary.get('goals') or []
             if isinstance(goal, dict)]
    unknown = summary.get('status') == 'unknown'
    blocked = set()
    for goal in goals:
        if goal.get('status') == 'unknown':
            unknown = True
        if goal.get('status') == 'unknown' or goal.get('binding_superseded') is True:
            blocked.update(goal.get('work_refs') or [])
    if not unknown and not blocked:
        return None
    return {'unknown': unknown, 'blocked': blocked}


def _withhold_goal_actions(current, recovery, summary):
    """纯扣留相依 Goal 的 WorkRef 新动作并清空后继提示；保留只读/对账/终态。

    可辨认受影响 scope 时只裁掉这些 WorkRef；无法辨认时扣留全部新动作。仅改已
    构建的投影正文，不写盘、不改 state、不另选 head。
    """
    holding = _goal_holding(summary)
    if holding is None:
        return
    blocked = holding['blocked']
    for body in (current, recovery):
        if holding['unknown'] and not blocked:
            body['next_actions'] = []
        elif blocked:
            body['next_actions'] = [
                action for action in body.get('next_actions') or []
                if action.get('work_ref') not in blocked]
    current['successor_prompt'] = None
    if 'successor_prompt' in recovery:
        recovery['successor_prompt'] = None


_SEMANTIC_DATA_KEYS = (
    'execution_anchors', 'semantic_checkpoints', 'rotation_intents')


def _semantic_items(data, key):
    raw = data.get(key)
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, dict)]
    if isinstance(raw, dict):
        return [item for item in raw.values() if isinstance(item, dict)]
    return []


def _semantic_projection(state):
    data = state.get('data') or {}
    if not isinstance(data, dict):
        return None
    if not any(key in data for key in _SEMANTIC_DATA_KEYS):
        return None
    anchors = _semantic_items(data, 'execution_anchors')
    checkpoints = _semantic_items(data, 'semantic_checkpoints')
    intents = _semantic_items(data, 'rotation_intents')
    latest_id = (checkpoints[-1].get('checkpoint_id')
                 if checkpoints else None)
    pending = sum(
        1 for item in intents
        if item.get('stage') not in ('completed', 'aborted_conflict'))
    return {
        'semantic_anchors_count': len(anchors),
        'latest_semantic_checkpoint_id': latest_id,
        'pending_rotation_intents_count': pending,
    }


def build_projection(state):
    """由同一快照产出三层视图。不写文件，不改 state。"""
    import copy
    from synodx.orchestration.projects import project_binding_successor
    state = copy.deepcopy(state)
    head = project_binding_successor.project_binding_head(state)
    reconcile_facts(state)
    facts, repeats = collect_facts(state)
    current_facts, advisory = _layer(facts)
    items = [_public_item(fact) for fact in current_facts]
    sources = list(current_facts) + list(advisory)
    sources.extend(state.get('history_index') or [])
    invalid = _invalid_tickets(sources)
    history = build_history(
        state, advisory, state.get('history_index') or [], items, invalid)
    close_blocked = bool(unaccepted_findings(history['items'], items))
    prompt = successor_prompt(
        state, items, len(history['items']), len(invalid), repeats)
    current = build_current(
        state, items, prompt, dispatch_blocks(state), close_blocked)
    summary = roadmap_view.build_summary(state)
    if summary is not None:
        current['next_actions'] = list(current['next_actions']) + roadmap_view.next_actions(summary)
    recovery = build_recovery(state, current)
    if summary is not None:
        recovery['roadmap_summary'] = summary
    if head is not None:
        current['project_bindings'] = head
        current['project_binding_head'] = head
        recovery['project_bindings'] = head
        recovery['project_binding_head'] = head
    goal_view = _goal_summary(state, head)
    if goal_view is not None:
        current['goal_summary'] = goal_view
        recovery['goal_summary'] = goal_view
        _withhold_goal_actions(current, recovery, goal_view)
    from synodx.orchestration.pipeline import pipeline_acceptance_lifecycle as pipeline_view
    pipeline_summary = pipeline_view.current_summary(state)
    if pipeline_summary is not None:
        current['pipeline_acceptance'] = pipeline_summary
        recovery['pipeline_acceptance'] = pipeline_summary
        pipeline_view.withhold_actions(current, recovery, pipeline_summary)
    pin_only = _pin_only(state)
    if pin_only is not None:
        current['pin_only'] = pin_only
        recovery['pin_only'] = dict(pin_only)
    semantic = _semantic_projection(state)
    if semantic is not None:
        current.update(semantic)
        recovery.update(semantic)
    return {
        'current': current,
        'history': paginate_history(state, history),
        'recovery': recovery,
        'status_text': status_text(current),
    }


from synodx.interfaces.views.history_view import bind_evidence, revisions_touching
from synodx.interfaces.views.publication import publication_of, response_for
from synodx.orchestration.dispatch.work_fact import apply_fact, dumps


install_facade_bridge(__name__, (_current_view_helpers,))
