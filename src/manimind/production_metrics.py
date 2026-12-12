"""Read-only production measurements; missing observations stay unknown."""
from __future__ import annotations

from collections import Counter, defaultdict
from contextlib import closing
import hashlib
import json
import math
from pathlib import Path
import sqlite3
from statistics import mean


def distribution(values):
    values = sorted(v for v in values if type(v) in (int, float) and math.isfinite(v) and v >= 0)
    if not values:
        return {'samples': 0, 'total': None, 'mean': None, 'p50': None, 'p95': None, 'max': None}
    def quantile(p):
        index = (len(values)-1)*p
        low = int(index)
        return values[low] + (values[min(low+1,len(values)-1)]-values[low])*(index-low)
    return {'samples': len(values), 'total': sum(values), 'mean': mean(values),
            'p50': quantile(.5), 'p95': quantile(.95), 'max': values[-1]}


def usage_totals(rows):
    """Sum valid reported units for sends, including character-priced speech."""
    counts, unknown = Counter(), 0
    for row in rows:
        usage = json.loads(row['usage'] or '{}')
        if usage.get('valid') is False:
            unknown += 1
            continue
        values = {key: value for key, value in usage.items()
                  if key != 'raw' and type(value) is int and value >= 0}
        if 'input_characters' not in values and not {'input_tokens', 'output_tokens'} <= values.keys():
            unknown += 1
        counts.update(values)
    return dict(counts), unknown


def token_counts(counts):
    return {key: counts[key] for key in ('input_tokens', 'output_tokens', 'cached_tokens', 'reasoning_tokens')
            if key in counts}


def request_measurements(rows, *, usage=None):
    """Count ledger attempts once, including failed and unresolved operations."""
    levels, statuses, calls, components = Counter(), Counter(), set(), Counter()
    timing = defaultdict(list)
    native_tools, missing_calls, sends = 0, 0, []
    for row in rows:
        meta = json.loads(row['metadata'] or '{}')
        levels[meta.get('observation_level') or 'legacy_unlabelled'] += 1
        statuses[row['status']] += 1
        if meta.get('request_call_id'):
            calls.add(meta['request_call_id'])
        else:
            missing_calls += 1
        if usage is None and not meta.get('reservation_released'):
            sends.append(row)
        components.update({k:v for k,v in meta.get('context_bytes',{}).items() if type(v) is int})
        for key in ('elapsed_seconds', 'admission_wait_seconds', 'process_startup_seconds', 'process_seconds',
                    'headers_wait_seconds', 'first_byte_wait_seconds', 'first_effective_output_wait_seconds',
                    'response_parse_seconds', 'response_bytes_received', 'input_bytes', 'wire_bytes',
                    'image_count', 'transport_attempt_count', 'observed_turn_count'):
            timing[key].append(meta.get(key))
        native_tools += len(meta.get('native_tool_calls') or [])
    counts, unknown_usage = usage if usage is not None else usage_totals(sends)
    return {'attempts': len(rows), 'request_calls_observed': len(calls),
            'attempts_without_request_call_id': missing_calls,
            'observation_levels': dict(levels), 'statuses': dict(statuses),
            'token_usage': token_counts(counts), 'unknown_usage_attempts': unknown_usage,
            'native_cli_tools_observed': native_tools,
            'context_bytes':dict(components),
            'measurements': {key: distribution(values) for key, values in timing.items()}}


def production_report(project_dir, session_dirs=()):
    """Snapshot the ledger and invocation logs without creating runtime state."""
    project_dir = Path(project_dir).resolve()
    path = project_dir/'request-ledger.sqlite3'
    attempts, identities = [], {}
    if path.is_file():
        with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)) as db:
            db.row_factory = sqlite3.Row
            db.execute('BEGIN')
            attempts = [dict(r) for r in db.execute('SELECT * FROM attempts ORDER BY id')]
            identities = {r['id']:json.loads(r['identity']) for r in db.execute('SELECT id,identity FROM operations ORDER BY id')}
    snapshot = json.dumps({'attempts':attempts,'operations':identities},sort_keys=True,separators=(',',':')).encode()
    groups = defaultdict(list)
    for row in attempts:
        task = identities.get(row['operation_id'],{}).get('task_id','unknown')
        groups[task].append(row)
    invocations, tools, source_hashes = {}, {}, {}
    invalid_lines = 0
    # Explicit session paths prevent accidentally scanning another project.
    for session in sorted({Path(p).resolve() for p in session_dirs}):
        for event_path in sorted((session/'agent-work').glob('*/*/events.jsonl')):
            raw = event_path.read_bytes()
            source_hashes[str(event_path)] = hashlib.sha256(raw).hexdigest()
            for line in raw.decode('utf-8').splitlines():
                if not line.strip():
                    continue
                try:
                    event = json.loads(line)
                    if not isinstance(event,dict):
                        raise ValueError('event_not_object')
                except ValueError:
                    invalid_lines += 1
                    continue
                invocation = event.get('invocation_id')
                if not invocation:
                    continue
                item = invocations.setdefault(invocation, {'tools_started':set(),'tools_completed':set(),
                    'elapsed_seconds':None,'status':None,'start_observed':False})
                kind = event.get('kind')
                if kind in {'invocation_started','work_started','work_resumed'}:
                    item['start_observed'] = True
                if kind=='invocation_finished':
                    item.update(elapsed_seconds=event.get('elapsed_seconds'),status=event.get('status'))
                if kind in {'tool_started','tool_completed'}:
                    key = (invocation,event.get('tool_execution_id') or event.get('receipt_key') or
                           (event.get('parent_message_id'),event.get('call_id')))
                    item['tools_started' if kind=='tool_started' else 'tools_completed'].add(key)
                    tools.setdefault(key,{})[kind] = event
    operations, invalid_progress_lines = {}, 0
    progress_path = project_dir/'progress-events.jsonl'
    if progress_path.is_file():
        raw = progress_path.read_bytes()
        source_hashes[str(progress_path)] = hashlib.sha256(raw).hexdigest()
        for line in raw.decode('utf-8').splitlines():
            if not line.strip():
                continue
            try:
                event = json.loads(line)
                if not isinstance(event,dict):
                    raise ValueError('event_not_object')
            except ValueError:
                invalid_progress_lines += 1
                continue
            if event.get('kind')=='operation' and event.get('execution_id'):
                key = (event.get('run_id'),event['execution_id'],event.get('task'))
                item = operations.setdefault(key,{'task':event.get('task'),'terminal':None})
                if event.get('state') in {'completed','failed','cancelled','unknown'}:
                    item['terminal'] = event
    local = defaultdict(list)
    for operation in operations.values():
        local[operation['task']].append(operation['terminal'])
    errors = Counter()
    for pair in tools.values():
        end = pair.get('tool_completed',{})
        if end.get('status')=='error':
            errors[end.get('tool','unknown')] += 1
    return {'schema_version':1, 'units':{'attempts':'host_ledger_attempt',
                'request_call':'one execute_request invocation; may contain a retry',
                'exec':'outer CLI operation; provider HTTP count unknown',
                'transport':'observed transport invocation; exact socket-send time may be unknown',
                'turn':'observed model turn; not inferred from process count'},
            'baseline':{'project_dir':str(project_dir),'ledger_snapshot_sha256':hashlib.sha256(snapshot).hexdigest(),
                        'attempt_ids':[r['id'] for r in attempts], 'event_sha256':source_hashes},
            'requests':request_measurements(attempts),
            'by_task':{task:request_measurements(rows) for task,rows in sorted(groups.items())},
            'local_operations':{task:{'invocations':len(rows),
                'elapsed_seconds':distribution((row or {}).get('elapsed_seconds') for row in rows),
                'missing_terminal':sum(row is None for row in rows),
                'statuses':dict(Counter(row.get('state') for row in rows if row))}
                for task,rows in local.items()},
            'agents':{'invocations':len(invocations),
                'elapsed_seconds':distribution(v['elapsed_seconds'] for v in invocations.values()),
                'tools_per_invocation':distribution(len(v['tools_started']) for v in invocations.values()),
                'missing_terminal':sum(v['status'] is None for v in invocations.values()),
                'missing_start':sum(not v['start_observed'] for v in invocations.values())},
            'tools':{'started':sum('tool_started' in pair for pair in tools.values()),
                'completed':sum('tool_completed' in pair for pair in tools.values()),
                'unknown_results':sum(pair.get('tool_completed',{}).get('status')=='unknown' for pair in tools.values()),
                'missing_terminal':sum('tool_completed' not in pair for pair in tools.values()),
                'elapsed_seconds':distribution(pair.get('tool_completed',{}).get('elapsed_seconds') for pair in tools.values()),
                'errors_by_tool':dict(errors)},
            'coverage':{'invalid_event_lines':invalid_lines,
                'invalid_progress_lines':invalid_progress_lines,
                'usage_is_reported_not_a_provider_invoice':True,
                'historical_trace_totals_not_added':True,
                'wall_clock_not_inferred_from_summed_latency':True}}
