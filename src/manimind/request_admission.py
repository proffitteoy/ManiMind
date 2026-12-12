"""Application-owned request capacity shared by projects and processes.

An unresolved operation keeps its slot. Process death and elapsed leases are
not evidence that a provider stopped executing it.
"""
from __future__ import annotations

import hashlib
from contextlib import closing, contextmanager
from datetime import datetime
import json
import math
import os
from pathlib import Path
import sqlite3
import time
from urllib.parse import urlsplit


def http_failure(status, headers, content):
    """A 429 can be a hard billing failure; classify before allowing retry."""
    try:
        parsed = json.loads(content)
    except ValueError:
        parsed = {}
    detail = parsed.get('error',{}) if isinstance(parsed,dict) else {}
    if not isinstance(detail,dict):
        detail = {}
    code = str(detail.get('code') or detail.get('type') or '').lower()
    message = str(detail.get('message') or content).lower()
    if status==402 or code in {'insufficient_quota','billing_hard_limit_reached','insufficient_balance',
            'quota_exceeded','billing_not_active','account_balance_insufficient'} or any(
            word in message for word in ('insufficient quota','insufficient balance','余额不足')):
        kind = 'quota'
    elif status in {401,403}:
        kind = 'authentication'
    elif status==429:
        kind = 'rate_limit'
    elif code in {'server_overloaded','model_overloaded','capacity_exceeded','model_at_capacity','engine_overloaded'}:
        kind = 'overload'
    else:
        kind = 'server_error' if status>=500 else 'protocol'
    retry_after = None
    raw = headers.get('Retry-After') or headers.get('retry-after')
    if raw is not None:
        try:
            seconds = float(raw)
        except (TypeError,ValueError):
            from email.utils import parsedate_to_datetime
            try:
                seconds = parsedate_to_datetime(raw).timestamp()-time.time()
            except (TypeError,ValueError,OverflowError):
                seconds = None
        if seconds is not None and math.isfinite(seconds):
            retry_after = max(0.0,seconds)
    return {'provider_error_kind':kind,'provider_error_code':code[:100],
            'retry_after_seconds':retry_after, 'http_status':status,
            'rejected':status in {400,401,402,403,404,413,422,429} or kind=='overload',
            'retryable':kind in {'rate_limit','overload'}}


def _blocked(reason):
    from .execution_control import RequestBlocked
    error = RequestBlocked(reason)
    error.metadata = {'sent':False}
    return error


def store_path():
    base = Path(os.environ.get('LOCALAPPDATA') or Path.home()/'.local/share')/'ManiMind'
    return Path(os.environ.get('MANIMIND_REQUEST_ADMISSION_PATH') or base/'request-admission.sqlite3').resolve()


def settings(endpoint, route, model, observation_level):
    path = store_path()
    policy_path = Path(os.environ.get('MANIMIND_REQUEST_ADMISSION_POLICY') or path.with_suffix('.json'))
    policy = json.loads(policy_path.read_text(encoding='utf-8')) if policy_path.is_file() else {}
    if not isinstance(policy,dict):
        raise _blocked('invalid_shared_admission_policy')
    if policy.get('enabled',True) is False:
        return None
    group_id = policy.get('routes',{}).get(f'{endpoint}|{route}|{model}',policy.get('default_group','default'))
    group = {**policy, **policy.get('groups',{}).get(group_id,{})}
    unit = observation_level or 'outer_operation'
    if group.get('unit',unit) != unit:
        raise _blocked('shared_admission_unit_mismatch')
    limits = {'max_in_flight':3, 'requests_per_minute':None, 'tokens_per_minute':None,
              'max_wait_seconds':600.0, 'retry_backoff_seconds':1.0}
    limits.update({key:group[key] for key in limits if key in group})
    limits['max_total_in_flight'] = policy.get('max_total_in_flight',3)
    for key in ('max_total_in_flight','max_in_flight','requests_per_minute','tokens_per_minute'):
        value = limits[key]
        if value is None and key not in {'max_in_flight','max_total_in_flight'}:
            continue
        if type(value) is not int or value < 1:
            raise _blocked('invalid_shared_admission_limit:'+key)
    for key in ('max_wait_seconds','retry_backoff_seconds'):
        value = limits[key]
        if type(value) not in (int,float) or not math.isfinite(value) or value < 0:
            raise _blocked('invalid_shared_admission_limit:'+key)
    address = urlsplit(endpoint)
    gateway = f'{address.scheme}://{address.hostname or ""}:{address.port or ""}{address.path}'
    identity = [group.get('account_scope','application'),group.get('gateway_scope',gateway),
                group.get('model_group',model if group_id=='default' else group_id)]
    if any(not isinstance(value,str) or not value for value in identity):
        raise _blocked('invalid_shared_admission_scope')
    # Account aliases and route configuration are never persisted as credentials.
    key = hashlib.sha256(json.dumps(identity,separators=(',',':')).encode()).hexdigest()
    return {'path':path,'scope':key,'unit':unit,**limits}


@contextmanager
def _connect(path, *, timeout=30):
    path = Path(path)
    path.parent.mkdir(parents=True,exist_ok=True)
    db = sqlite3.connect(path,timeout=timeout,isolation_level=None)
    db.row_factory = sqlite3.Row
    try:
        db.executescript('''
          CREATE TABLE IF NOT EXISTS scopes (
            id TEXT PRIMARY KEY, unit TEXT NOT NULL, cooldown_until REAL NOT NULL DEFAULT 0,
            blocked_reason TEXT, limits_json TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS leases (
            id TEXT PRIMARY KEY, scope_id TEXT NOT NULL, project_ledger TEXT NOT NULL,
            attempt_id INTEGER NOT NULL, unit TEXT NOT NULL, state TEXT NOT NULL,
            reserved_tokens INTEGER, actual_tokens INTEGER, admitted_at REAL NOT NULL,
            started_at REAL, finished_at REAL, error_kind TEXT, owner_pid INTEGER NOT NULL,
            UNIQUE(project_ledger,attempt_id));
          CREATE INDEX IF NOT EXISTS admission_scope ON leases(scope_id,state);
          CREATE TABLE IF NOT EXISTS route_resets (
            id INTEGER PRIMARY KEY, scope_id TEXT NOT NULL, evidence TEXT NOT NULL, at REAL NOT NULL);
        ''')
        yield db
    finally:
        if db.in_transaction:
            db.rollback()
        db.close()


def _settled(db):
    """Repair a crash after a durable project result but before slot release."""
    import psutil
    for lease in db.execute("SELECT * FROM leases WHERE state IN ('reserved','active','unknown','released_unknown')").fetchall():
        if lease['state'] not in {'unknown','released_unknown'} and not psutil.pid_exists(lease['owner_pid']):
            db.execute("UPDATE leases SET state='unknown' WHERE id=?",(lease['id'],))
        path = Path(lease['project_ledger'])
        if not path.is_file():
            continue
        try:
            with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True,timeout=.1)) as project:
                project.row_factory = sqlite3.Row
                row = project.execute('SELECT status,metadata,usage FROM attempts WHERE id=?',(lease['attempt_id'],)).fetchone()
        except sqlite3.Error:
            continue
        if row is None:
            continue
        metadata = json.loads(row['metadata'] or '{}')
        if row['status'] in {'succeeded','invalid','truncated','rejected','not_executed'}:
            usage = json.loads(row['usage'] or '{}')
            try:
                ended = datetime.fromisoformat(metadata['send_finished_at']).timestamp()
            except (KeyError,TypeError,ValueError):
                ended = time.time()
            _finish_in_db(db,lease['id'],lease['scope_id'],
                state='cancelled' if row['status']=='not_executed' else 'released',
                usage=usage,kind=metadata.get('provider_error_kind'),metadata=metadata,ended=ended)
        elif metadata.get('shared_capacity_released') and lease['state']!='released_unknown':
            db.execute("UPDATE leases SET state='released_unknown',finished_at=? WHERE id=?",(time.time(),lease['id']))


def _token_total(usage):
    if usage.get('valid') is not False and all(type(usage.get(k)) is int for k in ('input_tokens','output_tokens')):
        return usage['input_tokens']+usage['output_tokens']
    return None


def acquire(scope, attempt_id, *, endpoint, route, model, observation_level, token_bound, on_queued=None):
    config = settings(endpoint,route,model,observation_level)
    if config is None:
        return None
    if config['tokens_per_minute'] is not None:
        if token_bound is None:
            raise _blocked('shared_token_rate_requires_bounded_request')
        if token_bound > config['tokens_per_minute']:
            raise _blocked('shared_request_exceeds_token_window')
    project_ledger = str((scope['root']/'request-ledger.sqlite3').resolve())
    lease_id = hashlib.sha256(f'{project_ledger}\n{attempt_id}'.encode()).hexdigest()
    if on_queued:
        on_queued({'path':str(config['path']),'lease_id':lease_id,
                   'scope_id':config['scope'],'unit':config['unit']})
    started = time.monotonic()
    first_poll = True
    while True:
        if (scope['root']/'stop-requested').exists():
            raise _blocked('execution_stop_requested')
        if not first_poll and time.monotonic()-started > config['max_wait_seconds']:
            raise _blocked('shared_admission_wait_timeout')
        first_poll = False
        try:
            with _connect(config['path'],timeout=.05) as db:
                db.execute('BEGIN IMMEDIATE')
                current = settings(endpoint,route,model,observation_level)
                if current is None or current['path']!=config['path'] or current['scope']!=config['scope']:
                    raise _blocked('shared_admission_policy_changed_while_waiting')
                config = current
                if config['tokens_per_minute'] is not None and token_bound is None:
                    raise _blocked('shared_token_rate_requires_bounded_request')
                if config['tokens_per_minute'] is not None and token_bound > config['tokens_per_minute']:
                    raise _blocked('shared_request_exceeds_token_window')
                _settled(db)
                limits = {k:config[k] for k in ('max_total_in_flight','max_in_flight','requests_per_minute','tokens_per_minute','retry_backoff_seconds')}
                db.execute('INSERT OR IGNORE INTO scopes(id,unit,limits_json) VALUES (?,?,?)',
                           (config['scope'],'outer_operations',json.dumps(limits)))
                db.execute('UPDATE scopes SET limits_json=? WHERE id=?',(json.dumps(limits),config['scope']))
                route_state = db.execute('SELECT * FROM scopes WHERE id=?',(config['scope'],)).fetchone()
                if route_state['blocked_reason']:
                    db.commit()
                    raise _blocked('shared_route_blocked:'+route_state['blocked_reason'])
                existing = db.execute('SELECT * FROM leases WHERE id=?',(lease_id,)).fetchone()
                if existing:
                    db.commit()
                    raise _blocked('shared_attempt_already_admitted')
                clock = time.time()
                active = db.execute("SELECT COUNT(*) FROM leases WHERE scope_id=? AND state IN ('reserved','active','unknown')",(config['scope'],)).fetchone()[0]
                total_active = db.execute("SELECT COUNT(*) FROM leases WHERE state IN ('reserved','active','unknown')").fetchone()[0]
                unresolved = db.execute("SELECT id,scope_id FROM leases WHERE state='unknown'").fetchall()
                if ((total_active >= config['max_total_in_flight'] and len(unresolved)>=config['max_total_in_flight'])
                        or (active >= config['max_in_flight'] and sum(r['scope_id']==config['scope'] for r in unresolved)>=config['max_in_flight'])):
                    error = _blocked('shared_capacity_unresolved:reconcile_pending_requests_before_retry')
                    error.metadata.update(shared_admission_path=str(config['path']),
                                          blocking_lease_ids=[r['id'] for r in unresolved])
                    db.commit()
                    raise error
                rate = db.execute("SELECT COUNT(*) FROM leases WHERE scope_id=? AND state!='cancelled' AND admitted_at>?",(config['scope'],clock-60)).fetchone()[0]
                tokens = db.execute("SELECT COALESCE(SUM(COALESCE(actual_tokens,reserved_tokens,0)),0) FROM leases WHERE scope_id=? AND (state IN ('reserved','active','unknown','released_unknown') OR (state='released' AND finished_at>?))",(config['scope'],clock-60)).fetchone()[0]
                if config['tokens_per_minute'] is not None and db.execute("SELECT 1 FROM leases WHERE scope_id=? AND reserved_tokens IS NULL AND actual_tokens IS NULL AND (state IN ('reserved','active','unknown','released_unknown') OR (state='released' AND finished_at>?))",(config['scope'],clock-60)).fetchone():
                    db.commit()
                    raise _blocked('shared_token_rate_has_unbounded_history')
                allowed = (total_active < config['max_total_in_flight'] and active < config['max_in_flight'] and clock >= route_state['cooldown_until']
                           and (config['requests_per_minute'] is None or rate < config['requests_per_minute'])
                           and (config['tokens_per_minute'] is None or tokens+token_bound <= config['tokens_per_minute']))
                if allowed:
                    db.execute('INSERT INTO leases(id,scope_id,project_ledger,attempt_id,unit,state,reserved_tokens,admitted_at,owner_pid) VALUES (?,?,?,?,?,?,?,?,?)',
                        (lease_id,config['scope'],project_ledger,attempt_id,config['unit'],'reserved',token_bound,clock,os.getpid()))
                    db.commit()
                    return {'path':str(config['path']),'lease_id':lease_id,'scope_id':config['scope'],
                            'unit':config['unit'],'wait_seconds':time.monotonic()-started}
                db.commit()
        except sqlite3.OperationalError as exc:
            if 'locked' not in str(exc).lower():
                raise
        # No project or application transaction is held during this wait.
        time.sleep(.05)


def mark_started(lease):
    if lease is None:
        return
    with _connect(lease['path']) as db:
        changed = db.execute("UPDATE leases SET state='active',started_at=? WHERE id=? AND state='reserved'",(time.time(),lease['lease_id'])).rowcount
        if changed!=1:
            raise _blocked('shared_admission_lease_not_reserved')


def finish(lease, *, status, usage=None, error=None, sent=True):
    if lease is None:
        return
    metadata = getattr(error,'metadata',{}) if error is not None else {}
    kind = metadata.get('provider_error_kind')
    if kind is None and error is not None and getattr(error,'retryable',False):
        kind = 'overload' if 'capacity' in str(error) else 'rate_limit'
    state = 'released_unknown' if status=='released_unknown' else 'unknown' if status=='unknown' else 'cancelled' if not sent else 'released'
    with _connect(lease['path']) as db:
        db.execute('BEGIN IMMEDIATE')
        _finish_in_db(db,lease['lease_id'],lease['scope_id'],state=state,usage=usage or {},
                      kind=kind,metadata=metadata,ended=time.time())
        db.commit()


def _finish_in_db(db,lease_id,scope_id,*,state,usage,kind,metadata,ended):
    """Normal completion and crash recovery apply identical route/accounting effects."""
    total = _token_total(usage)
    db.execute('UPDATE leases SET state=?,finished_at=?,actual_tokens=?,error_kind=? WHERE id=?',
               (state,ended,total,kind,lease_id))
    row = db.execute('SELECT limits_json FROM scopes WHERE id=?',(scope_id,)).fetchone()
    if row is None:
        return
    limits = json.loads(row['limits_json'])
    reservation = db.execute('SELECT reserved_tokens FROM leases WHERE id=?',(lease_id,)).fetchone()
    if (limits['tokens_per_minute'] is not None and total is not None and
            reservation and reservation['reserved_tokens'] is not None and total>reservation['reserved_tokens']):
        db.execute("UPDATE scopes SET blocked_reason='token_bound_exceeded' WHERE id=?",(scope_id,))
    if kind in {'rate_limit','overload'}:
        delay = metadata.get('retry_after_seconds')
        delay = limits['retry_backoff_seconds'] if delay is None else delay
        db.execute('UPDATE scopes SET cooldown_until=MAX(cooldown_until,?) WHERE id=?',(ended+delay,scope_id))
    if kind in {'quota','authentication'}:
        db.execute('UPDATE scopes SET blocked_reason=? WHERE id=?',(kind,scope_id))


def reconcile_capacity(metadata, resolution, *, release=False, usage=None):
    lease = metadata.get('shared_admission') or metadata.get('shared_admission_candidate')
    if lease and Path(lease['path']).is_file() and (resolution in {'response_received','not_executed'} or release):
        finish(lease,status='settled' if resolution in {'response_received','not_executed'} else 'released_unknown',
               usage=usage,sent=resolution!='not_executed')


def status(path):
    """Inspect shared state without creating a store or releasing reservations."""
    path = Path(path).resolve()
    if not path.is_file():
        return {'scopes':[],'leases':[]}
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)) as db:
        db.row_factory = sqlite3.Row
        return {'scopes':[dict(r) for r in db.execute('SELECT * FROM scopes ORDER BY id')],
                'leases':[dict(r) for r in db.execute('SELECT * FROM leases ORDER BY admitted_at,id')]}


def clear_route_block(path, scope_id, *, evidence):
    if not isinstance(evidence,str) or not evidence.strip():
        raise ValueError('shared_route_reset_evidence_required')
    if not Path(path).is_file():
        raise ValueError('shared_route_scope_not_found')
    from .execution_control import redact_log
    with _connect(path) as db:
        db.execute('BEGIN IMMEDIATE')
        if not db.execute('SELECT 1 FROM scopes WHERE id=?',(scope_id,)).fetchone():
            raise ValueError('shared_route_scope_not_found')
        db.execute('UPDATE scopes SET blocked_reason=NULL,cooldown_until=0 WHERE id=?',(scope_id,))
        db.execute('INSERT INTO route_resets(scope_id,evidence,at) VALUES (?,?,?)',
                   (scope_id,redact_log(evidence.strip()),time.time()))
        db.commit()
