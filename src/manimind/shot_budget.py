"""Persistent shot allowances, independent of model, session and candidate versions."""
from __future__ import annotations

import json
import math
from contextlib import closing


COUNTERS = ('model_decisions', 'outer_calls', 'exec_calls', 'transport_attempts', 'candidate_evaluations')


def validate_policy(policy):
    from .execution_control import RequestBlocked
    if policy is None:
        return
    if not isinstance(policy, dict) or set(policy)-{'default', 'targets'}:
        raise RequestBlocked('invalid_shot_budget_policy')
    targets = policy.get('targets', {})
    if not isinstance(targets, dict):
        raise RequestBlocked('invalid_shot_budget_targets')
    for limits in [policy.get('default', {}), *targets.values()]:
        if not isinstance(limits, dict) or set(limits)-{
                *('max_'+key for key in COUNTERS), 'max_no_progress_decisions', 'soft_outer_calls', 'budget'}:
            raise RequestBlocked('invalid_shot_budget_limits')
        for key, value in limits.items():
            if key == 'budget':
                if (not isinstance(value, dict) or not isinstance(value.get('currency'), str)
                        or not value['currency'] or type(value.get('amount')) not in {int, float}
                        or not math.isfinite(value['amount']) or value['amount'] < 0):
                    raise RequestBlocked('invalid_shot_budget_amount')
            elif type(value) is not int or value < 1:
                raise RequestBlocked('invalid_shot_budget_limit:'+key)


def lineage(scope):
    """The owning project ID and shot ID remain stable across production epochs."""
    from .execution_control import digest
    target = scope.get('lineage_target')
    if not target and scope['identity']['stage'] == 'dispatch':
        target = scope['identity'].get('target')
    if not target and scope['identity']['stage'] == 'dispatch':
        task = scope['identity']['task_id']
        if task.startswith('render.'):
            target = task.removeprefix('render.').rsplit('.', 1)[0]
    return (digest([scope['plan'].project_id, target]), target) if target else (None, None)


def _same_target(raw_identity, target):
    old = json.loads(raw_identity)
    shot = old.get('target')
    if not shot and old.get('stage') == 'dispatch' and old.get('task_id', '').startswith('render.'):
        shot = old['task_id'].removeprefix('render.').rsplit('.', 1)[0]
    return shot == target


def _ensure(db, scope):
    from .execution_control import now
    identity, target = lineage(scope)
    if not identity:
        return None, None
    inserted = db.execute('INSERT OR IGNORE INTO shot_lineages VALUES (?,?,?,?)',
        (identity, target, json.dumps({'stage': 0, 'streak': 0, 'issues': {}}), now())).rowcount
    if inserted:
        # Old rows predate lineage metadata. Import their conservative send count
        # once; unknown outcomes retain their allowance and monetary reservation.
        rows = db.execute('SELECT a.id,a.status,a.metadata,o.identity FROM attempts a JOIN operations o ON o.id=a.operation_id').fetchall()
        legacy = False
        for row in rows:
            if _same_target(row['identity'], target):
                legacy = True
                metadata = json.loads(row['metadata'] or '{}')
                _bind_attempt(db, identity, row['id'], None if metadata.get('reservation_released') else
                              metadata.get('observation_level'), metadata.get('request_call_id'))
        if legacy:
            state = {'stage': 0, 'streak': 0, 'issues': {}, 'legacy_decisions_unmetered': True}
            db.execute('UPDATE shot_lineages SET state=? WHERE id=?', (json.dumps(state), identity))
    return identity, target


def _limits(scope, target):
    policy = scope['policy'].get('shot_budget') or {}
    return {**policy.get('default', {}), **policy.get('targets', {}).get(target, {})}


def _counts(db, identity):
    counts = dict.fromkeys(COUNTERS, 0)
    counts.update({r['metric']: r['total'] for r in db.execute(
        'SELECT metric,SUM(value) AS total FROM shot_events WHERE lineage_id=? GROUP BY metric', (identity,))
                   if r['metric'] in COUNTERS})
    return counts


def _blocked(identity, target, reason, counts, limits):
    from .execution_control import RequestBlocked
    error = RequestBlocked(reason)
    error.metadata = {'failure_scope': 'shot', 'work_lineage_id': identity, 'shot_id': target,
        'stop_reason': reason, 'counts': counts, 'limits': limits, 'sent': False,
        'next_step': '检查当前镜头的进展与已有证据；需要继续时明确调整镜头预算或修复流程，重启或换模型不会重置额度。'}
    return error


def _guard(identity, target, counts, limits, additions):
    for metric, amount in additions.items():
        maximum = limits.get('max_'+metric)
        if maximum is not None and counts[metric]+amount > maximum:
            raise _blocked(identity, target, 'shot_budget_exceeded:'+metric, counts, limits)


def admit_request(db, scope, *, observation_level=None,
                  reservation=None, currency=None, request_call_id=None):
    """Check in the same SQLite transaction as attempt admission; cache hits bypass it."""
    identity, target = _ensure(db, scope)
    if not identity:
        return {}
    limits, counts = _limits(scope, target), _counts(db, identity)
    repeated = request_call_id and db.execute("SELECT 1 FROM shot_events WHERE lineage_id=? AND event_key=? AND metric='outer_calls'",
                                            (identity,'call:'+request_call_id)).fetchone()
    additions = {'outer_calls': 0 if repeated else 1}
    if observation_level == 'exec':
        additions['exec_calls'] = 1
    elif observation_level == 'transport':
        additions['transport_attempts'] = 1
    _guard(identity, target, counts, limits, additions)
    if limits.get('max_transport_attempts') is not None:
        unobserved = db.execute("SELECT 1 FROM shot_attempts a JOIN attempts r ON r.id=a.attempt_id WHERE a.lineage_id=? AND COALESCE(json_extract(r.metadata,'$.reservation_released'),0)!=1 AND NOT EXISTS (SELECT 1 FROM shot_events e WHERE e.lineage_id=a.lineage_id AND e.event_key='attempt:'||a.attempt_id AND e.metric='transport_attempts') LIMIT 1", (identity,)).fetchone()
        if observation_level != 'transport' or unobserved:
            raise _blocked(identity, target, 'shot_budget_requires_transport_observation', counts, limits)
    budget = limits.get('budget')
    if budget:
        rows = db.execute("SELECT a.cost,a.reservation,a.currency FROM attempts a JOIN shot_attempts s ON s.attempt_id=a.id WHERE s.lineage_id=? AND COALESCE(json_extract(a.metadata,'$.reservation_released'),0)!=1", (identity,)).fetchall()
        if reservation is None:
            raise _blocked(identity, target, 'shot_budget_requires_price_and_resource_bound', counts, limits)
        if currency != budget['currency'] or any(row['currency'] != currency for row in rows):
            raise _blocked(identity, target, 'shot_budget_currency_mismatch', counts, limits)
        if any(row['cost'] is None and row['reservation'] is None for row in rows):
            raise _blocked(identity, target, 'shot_budget_has_unpriced_history', counts, limits)
        spent = sum(row['cost'] if row['cost'] is not None else row['reservation'] for row in rows)
        if spent+reservation > budget['amount']+1e-12:
            raise _blocked(identity, target, 'shot_budget_exceeded:cost', counts, limits)
    soft = limits.get('soft_outer_calls')
    return {'work_lineage_id': identity, 'shot_id': target,
            'shot_budget_warning': 'soft_outer_calls' if soft is not None and counts['outer_calls']+additions['outer_calls'] >= soft else None}


def _bind_attempt(db, identity, attempt_id, observation_level, request_call_id=None):
    db.execute('INSERT OR IGNORE INTO shot_attempts VALUES (?,?)', (attempt_id, identity))
    for metric in ['outer_calls', *(['exec_calls'] if observation_level == 'exec' else
                                   ['transport_attempts'] if observation_level == 'transport' else [])]:
        db.execute('INSERT OR IGNORE INTO shot_events VALUES (?,?,?,?)',
                   (identity, 'call:'+request_call_id if metric=='outer_calls' and request_call_id else
                    'attempt:'+str(attempt_id), metric, 1))


def bind_attempt(db, scope, attempt_id, *, observation_level=None, request_call_id=None):
    identity, _ = lineage(scope)
    if identity:
        _bind_attempt(db, identity, attempt_id, observation_level, request_call_id)


def cancel_send(db, attempt_id):
    """A proven pre-send cancellation returns only send reservations, not decisions."""
    db.execute("DELETE FROM shot_events WHERE event_key=? AND metric IN ('exec_calls','transport_attempts')",
               ('attempt:'+str(attempt_id),))


def record(scope, event_key, metric, *, stage=0, issues=None):
    """Count a durable decision/evaluation or observe verified constraint progress.

    Progress advances a proven stage or removes constraints from the best known
    issue set. Source hashes, successful reads and different error text alone do
    not reset the decision streak. Replayed events never spend allowance twice.
    """
    from .execution_control import _connect, now
    validate_policy(scope['policy'].get('shot_budget'))
    if not lineage(scope)[0]:
        return
    error = None
    with closing(_connect(scope['root'])) as db:
        db.execute('BEGIN IMMEDIATE')
        identity, target = _ensure(db, scope)
        state = json.loads(db.execute('SELECT state FROM shot_lineages WHERE id=?', (identity,)).fetchone()['state'])
        if db.execute('SELECT 1 FROM shot_events WHERE lineage_id=? AND event_key=? AND metric=?', (identity, event_key, metric)).fetchone():
            db.commit()
            return
        counts, limits = _counts(db, identity), _limits(scope, target)
        try:
            if state.get('legacy_decisions_unmetered') and limits.get('max_'+metric) is not None and metric in {'model_decisions', 'candidate_evaluations'}:
                raise _blocked(identity, target, 'shot_budget_has_unmetered_history:'+metric, counts, limits)
            if metric in COUNTERS:
                _guard(identity, target, counts, limits, {metric: 1})
            maximum = limits.get('max_no_progress_decisions')
            if metric == 'model_decisions' and maximum is not None and state['streak'] >= maximum:
                raise _blocked(identity, target, 'shot_no_progress_limit', counts, limits)
        except Exception as exc:
            error = exc
            state['last_stop_reason'] = str(exc)
        else:
            db.execute('INSERT INTO shot_events VALUES (?,?,?,?)', (identity, event_key, metric, 1 if metric in COUNTERS else 0))
            if metric == 'model_decisions':
                state['streak'] += 1
            advanced = stage > state['stage']
            if advanced:
                state['stage'] = stage
            if issues is not None:
                phase, current = issues
                previous = state['issues'].get(phase)
                current = sorted(set(current))
                if previous is not None and set(current) < set(previous):
                    advanced = True
                    state['issues'][phase] = current
                elif previous is None:
                    state['issues'][phase] = current
            if advanced:
                state.update(streak=0, last_stop_reason=None)
        db.execute('UPDATE shot_lineages SET state=?,updated_at=? WHERE id=?', (json.dumps(state), now(), identity))
        db.commit()
    if error:
        raise error


def persist_stop(scope, error):
    """Keep an admission stop after its reservation transaction has rolled back."""
    from .execution_control import _connect, now
    if getattr(error, 'metadata', {}).get('failure_scope') != 'shot':
        return
    with closing(_connect(scope['root'])) as db:
        db.execute('BEGIN IMMEDIATE')
        identity, _ = _ensure(db, scope)
        state = json.loads(db.execute('SELECT state FROM shot_lineages WHERE id=?', (identity,)).fetchone()['state'])
        state['last_stop_reason'] = str(error)
        db.execute('UPDATE shot_lineages SET state=?,updated_at=? WHERE id=?', (json.dumps(state), now(), identity))
        db.commit()


def summary(root, target):
    """Read existing counters without creating a ledger, lineage or approval."""
    import sqlite3
    path = root / 'request-ledger.sqlite3'
    if not path.is_file():
        return {'work_lineage_id': None, 'shot_id': target, 'counts': dict.fromkeys(COUNTERS, 0)}
    with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro', uri=True)) as db:
        db.row_factory = sqlite3.Row
        row = (db.execute('SELECT id,state FROM shot_lineages WHERE shot_id=?', (target,)).fetchone()
               if db.execute("SELECT 1 FROM sqlite_master WHERE name='shot_lineages'").fetchone() else None)
        if row is None:
            old = [r for r in db.execute('SELECT a.id,o.identity FROM attempts a JOIN operations o ON o.id=a.operation_id')
                   if _same_target(r['identity'], target)]
            counts = dict.fromkeys(COUNTERS, None if old else 0)
            counts['outer_calls'] = len(old)
            return {'work_lineage_id': None, 'shot_id': target, 'counts': counts,
                    'unmetered_history': bool(old), 'progress': None}
        identity = row['id'] if row else None
        counts = _counts(db, identity)
        attempts = db.execute('SELECT a.status,a.metadata,a.usage,a.cost,a.currency FROM attempts a JOIN shot_attempts s ON s.attempt_id=a.id WHERE s.lineage_id=?', (identity,)).fetchall()
        unobserved = db.execute("SELECT COUNT(*) FROM shot_attempts a JOIN attempts r ON r.id=a.attempt_id WHERE a.lineage_id=? AND COALESCE(json_extract(r.metadata,'$.reservation_released'),0)!=1 AND NOT EXISTS (SELECT 1 FROM shot_events e WHERE e.lineage_id=a.lineage_id AND e.event_key='attempt:'||a.attempt_id AND e.metric='transport_attempts')", (identity,)).fetchone()[0]
    tokens, costs, unknown_usage, unknown_cost = {}, {}, 0, 0
    for attempt in attempts:
        if json.loads(attempt['metadata'] or '{}').get('reservation_released'):
            continue
        usage = json.loads(attempt['usage'] or '{}')
        if usage.get('valid') is not False:
            for key in ('input_tokens', 'output_tokens', 'cached_tokens', 'reasoning_tokens'):
                if type(usage.get(key)) is int:
                    tokens[key] = tokens.get(key, 0)+usage[key]
        unknown_usage += not (usage.get('valid') is not False and type(usage.get('input_tokens')) is int
                              and type(usage.get('output_tokens')) is int)
        if attempt['cost'] is not None and attempt['currency']:
            costs[attempt['currency']] = costs.get(attempt['currency'], 0)+attempt['cost']
        else:
            unknown_cost += 1
    return {'work_lineage_id': identity, 'shot_id': target, 'counts': counts,
            'progress': json.loads(row['state']) if row else None,
            'token_usage': tokens, 'known_cost': costs, 'unknown_usage_attempts': unknown_usage,
            'unknown_cost_attempts': unknown_cost, 'unobserved_transport_calls': unobserved}


def snapshot(scope):
    """Current durable budget for a settled ShotState; absent limits stay absent."""
    _, target = lineage(scope)
    if not target:
        return None
    result = summary(scope['root'],target)
    limits = _limits(scope,target)
    result['limits'] = limits
    result['remaining'] = {metric:None if result['counts'][metric] is None else
        max(0,limits['max_'+metric]-result['counts'][metric]) for metric in COUNTERS if 'max_'+metric in limits}
    return result
