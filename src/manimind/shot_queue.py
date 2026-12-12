"""Durable shot leases and a coordinator-owned commit journal."""
from __future__ import annotations

from contextlib import closing
from copy import deepcopy
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import sqlite3

from .execution_control import RequestBlocked, digest, now, work_input_sha256
from .runtime_store import _write_json


def _connect(plan, *, readonly=False):
    path = Path(plan.runtime_layout.project_context_dir)/'shot-queue.sqlite3'
    if readonly:
        if not path.is_file():
            return None
        db = sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True)
    else:
        path.parent.mkdir(parents=True,exist_ok=True)
        db = sqlite3.connect(path,timeout=30,isolation_level=None)
        db.executescript('''
          CREATE TABLE IF NOT EXISTS jobs (
            task_id TEXT PRIMARY KEY, epoch TEXT NOT NULL, generation INTEGER NOT NULL,
            status TEXT NOT NULL, lease TEXT, updated_at TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS commits (
            sequence INTEGER PRIMARY KEY AUTOINCREMENT, operation_id TEXT UNIQUE NOT NULL,
            task_id TEXT NOT NULL, epoch TEXT NOT NULL, generation INTEGER NOT NULL,
            record TEXT NOT NULL);
        ''')
    db.row_factory = sqlite3.Row
    return db


def freeze(plan, tasks):
    """Register exactly the approved frozen set; never extend an active epoch."""
    state = plan.production_context or {}
    work = state.get('active_work') or {}
    allowed = {row['task_id'] for row in work.get('allowed',[]) if row.get('stage')=='dispatch'}
    if any(task.id not in allowed for task in tasks):
        raise RequestBlocked('shot_task_not_allowed')
    epoch = digest({'project':plan.project_id, 'action':state.get('action'),
        'targets':work.get('targets',[t.id for t in tasks]), 'bindings':work.get('bindings',{}),
        'revisions':state.get('revisions',{}),
        'allowances':[{k:row.get(k) for k in ('stage','task_id','targets','profile','resources','route')}
                      for row in work.get('allowed',[])]})
    with closing(_connect(plan)) as db:
        db.execute('BEGIN IMMEDIATE')
        for task in tasks:
            row = db.execute('SELECT * FROM jobs WHERE task_id=?',(task.id,)).fetchone()
            if row is None:
                db.execute('INSERT INTO jobs VALUES (?,?,?,?,?,?)',(task.id,epoch,0,'ready',None,now()))
            elif row['epoch']!=epoch:
                if row['lease']:
                    old = json.loads(row['lease'])
                    db.execute('INSERT OR IGNORE INTO commits(operation_id,task_id,epoch,generation,record) VALUES (?,?,?,?,?)',
                        (old['operation_id'],task.id,row['epoch'],row['generation'],
                         json.dumps({'lease':old,'failure':'superseded_by_epoch','outcome':'superseded','artifacts':{}})))
                db.execute('UPDATE jobs SET epoch=?,status=?,lease=NULL,updated_at=? WHERE task_id=?',
                           (epoch,'ready',now(),task.id))
            elif row['status'] in {'blocked','cancelled'} and state.get('shot_retry_authorization'):
                previous = json.loads(row['lease'] or '{}')
                if previous.get('retry_authorization')!=state['shot_retry_authorization']:
                    db.execute('UPDATE jobs SET status=?,updated_at=? WHERE task_id=?',('ready',now(),task.id))
        db.commit()
    return epoch


def read_tool_cache(path):
    """A missing or damaged tool cache grants no reuse. Completion receipts are checked separately."""
    if path.name == 'latest-cache-inputs.json':
        return None
    try:
        record = json.loads(path.read_text(encoding='utf-8'))
        bindings = record.get('bindings') if isinstance(record, dict) else None
        if not isinstance(bindings, dict) or not bindings:
            return None
        files = record.get('artifact_files')
        if (not isinstance(files, list) or not all(isinstance(name, str) for name in files)
                or set(files) != bindings.keys() or not isinstance(record.get('metadata'), dict)
                or not isinstance(record.get('summary'), str)):
            return None
        for name, sha in bindings.items():
            artifact = Path(name)
            if not artifact.is_file() or hashlib.sha256(artifact.read_bytes()).hexdigest() != sha:
                return None
    except (OSError, ValueError):
        return None
    return record


def claim(plan, epoch, task_id):
    """The coordinator fences old generations before starting any worker."""
    state = plan.production_context or {}
    with closing(_connect(plan)) as db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT * FROM jobs WHERE task_id=?',(task_id,)).fetchone()
        if row is None or row['epoch']!=epoch:
            raise RequestBlocked('shot_epoch_not_frozen')
        if row['status'] in {'committed','blocked','cancelled'}:
            error = RequestBlocked('shot_not_ready:'+row['status'])
            error.metadata = {'failure_scope':'shot','task_id':task_id,'sent':False}
            raise error
        previous = json.loads(row['lease'] or '{}')
        if row['status']=='running':
            import psutil
            try:
                owner = psutil.Process(previous['owner_pid'])
                alive = owner.is_running() and owner.create_time()==previous.get('owner_started')
            except psutil.Error:
                alive = False
            if alive:
                error = RequestBlocked('shot_lease_owner_active')
                error.metadata = {'failure_scope':'shot','task_id':task_id,'sent':False}
                raise error
        generation = row['generation']+1
        operation = digest([epoch,task_id,generation])
        import psutil
        root = Path(plan.runtime_layout.output_dir).resolve()
        # Generation is monotonically increasing per task, even across epochs.
        folder = root/'attempts'/task_id/epoch[:12]/f'{generation:04d}-{operation[:12]}'
        lease = {'task_id':task_id,'epoch':epoch,'generation':generation,'operation_id':operation,
                 'owner_pid':os.getpid(),'owner_started':psutil.Process().create_time(),
                 'output_dir':str(folder),'bindings':deepcopy((state.get('active_work') or {}).get('bindings',{})),
                 'revisions':deepcopy(state.get('revisions',{})), 'session_id':state.get('session_id'),
                 'retry_authorization':state.get('shot_retry_authorization')}
        from .artifact_store import read_project_output
        evidence = read_project_output(plan,'review.evidence').get('render_evidence',[])
        lease['read_only_artifacts'] = {str(Path(name).resolve()):sha for entry in evidence
            for record in entry.get('metadata',{}).get('swiss_production',{}).get('shots',[])
            for name,sha in record.get('bindings',{}).items()}
        current = [entry for entry in evidence if entry.get('task_id')==task_id]
        preferred = []
        for entry in current:
            for name in entry.get('artifact_files',[]):
                path = Path(name).resolve()
                if path.is_relative_to(root) and path.is_file():
                    lease['read_only_artifacts'][str(path)] = hashlib.sha256(path.read_bytes()).hexdigest()
                    preferred.append(str(path))
        if not current:
            # Legacy canonical sources have no optional tool-result cache. The
            # coordinator freezes their bytes before the worker gets a lease.
            task = next(t for t in plan.execution_tasks if t.id==task_id)
            kind = task.owner_role.removesuffix('_worker')
            segment = task_id.removeprefix('render.').rsplit('.',1)[0]
            folder_old = root/kind/segment
            sources = ([folder_old/'scene.py'] if kind=='manim' else
                       [folder_old/'scene.svg'] if kind=='svg' else list(folder_old.glob('*/slots.json')))
            for path in sources:
                if path.is_file():
                    name = str(path.resolve())
                    lease['read_only_artifacts'][name] = hashlib.sha256(path.read_bytes()).hexdigest()
                    preferred.append(name)
        caches = (Path(plan.runtime_layout.project_context_dir)/'tool-results'/task_id).glob('*.json')
        for cache in caches:
            cached = read_tool_cache(cache)
            if cached:
                lease['read_only_artifacts'].update(
                    {str(Path(name).resolve()):sha for name, sha in cached['bindings'].items()})
        if previous.get('epoch')==epoch:
            lease['previous_output_dir'] = previous['output_dir']
            lease['previous_output_dirs'] = list(dict.fromkeys([previous['output_dir'],
                *previous.get('previous_output_dirs',[])]))
            prior_root = Path(previous['output_dir']).resolve()
            sessions = Path(plan.runtime_layout.session_context_root).resolve()
            work = state.get('active_work') or {}
            for row in work.get('allowed',[]):
                if row.get('task_id')!=task_id:
                    continue
                for target in row.get('targets',[]):
                    reference = state.get('agent_work_refs',{}).get(digest(['dispatch',task_id,target]),{})
                    directory = Path(reference.get('path','')).resolve()
                    if not directory.is_relative_to(sessions):
                        continue
                    for receipt in [*directory.glob('*/submission.json'),*directory.glob('*/validation.json')]:
                        saved = json.loads(receipt.read_text(encoding='utf-8'))
                        hashes = saved.get('bindings',{})
                        if hashes and all((Path(p).resolve().is_relative_to(prior_root) or
                                previous.get('read_only_artifacts',{}).get(str(Path(p).resolve()))==sha)
                                and Path(p).is_file() and hashlib.sha256(Path(p).read_bytes()).hexdigest()==sha
                                for p,sha in hashes.items()):
                            lease['read_only_artifacts'].update({str(Path(p).resolve()):sha for p,sha in hashes.items()})
        lease['parent_sources'] = list(dict.fromkeys(preferred))
        db.execute('UPDATE jobs SET generation=?,status=?,lease=?,updated_at=? WHERE task_id=?',
                   (generation,'running',json.dumps(lease),now(),task_id))
        db.commit()
    folder.mkdir(parents=True,exist_ok=True)
    return lease


def worker_plan(plan, lease):
    """Workers read a private task/state view and write only their generation."""
    state = deepcopy(plan.production_context) if plan.production_context is not None else {}
    state['shot_execution'] = lease
    return replace(plan, runtime_layout=replace(plan.runtime_layout,output_dir=lease['output_dir']),
                   execution_tasks=deepcopy(plan.execution_tasks),production_context=state)


def parent_source(plan, source):
    """Read the authorized old source without writing into its old generation."""
    lease = (plan.production_context or {}).get('shot_execution')
    if not lease:
        return source
    suffix = source.relative_to(Path(plan.runtime_layout.output_dir)).parts
    for name in lease.get('parent_sources',[]):
        path = Path(name)
        if (path.parts[-len(suffix):]==suffix and path.is_file()
                and hashlib.sha256(path.read_bytes()).hexdigest()==lease['read_only_artifacts'].get(name)):
            return path
    return source


def save_result(lease, result):
    folder = Path(lease['output_dir']).resolve()
    bindings = {}
    for name in result.artifact_files:
        path = Path(name).resolve()
        if not path.is_file():
            raise RequestBlocked('shot_result_outside_generation:'+str(path))
        sha = hashlib.sha256(path.read_bytes()).hexdigest()
        if not path.is_relative_to(folder) and lease.get('read_only_artifacts',{}).get(str(path))!=sha:
            raise RequestBlocked('shot_result_outside_generation:'+str(path))
        bindings[str(path)] = sha
    record = {'lease':lease,'result':{'worker_role':result.worker_role,'segment_id':result.segment_id,
                                    'summary':result.summary,'artifact_files':result.artifact_files,
                                    'metadata':result.metadata},'artifacts':bindings}
    path = folder/'completion.json'
    if path.exists() and json.loads(path.read_text(encoding='utf-8'))!=record:
        raise RequestBlocked('shot_completion_changed')
    _write_json(path,record)
    return record


def _valid_inputs(record, state):
    lease = record['lease']
    return (lease['revisions']==state.get('revisions',{}) and
            all(work_input_sha256(name)==sha for name,sha in lease['bindings'].items()))


def verify_result(record):
    folder = Path(record['lease']['output_dir']).resolve()
    if 'result' in record and {str(Path(p).resolve()) for p in record['result']['artifact_files']}!=set(record['artifacts']):
        raise RequestBlocked('shot_completion_artifact_bindings_incomplete')
    for name, expected in record['artifacts'].items():
        path = Path(name).resolve()
        if ((not path.is_relative_to(folder) and record['lease'].get('read_only_artifacts',{}).get(name)!=expected) or not path.is_file()
                or hashlib.sha256(path.read_bytes()).hexdigest()!=expected):
            raise RequestBlocked('shot_completion_artifact_changed:'+name)


def commit(plan, record):
    """Commit one result once; compatibility views can be replayed after a crash."""
    lease = record['lease']
    if 'result' in record:
        task = next((t for t in plan.execution_tasks if t.id==lease['task_id']),None)
        if task is None or record['result']['worker_role']!=task.owner_role:
            raise RequestBlocked('shot_completion_owner_mismatch')
        target = task.id.removeprefix('render.').removesuffix('.'+task.owner_role.removesuffix('_worker'))
        if record['result']['segment_id']!=target:
            raise RequestBlocked('shot_completion_target_mismatch')
    if 'failure' not in record and not _valid_inputs(record,plan.production_context or {}):
        raise RequestBlocked('shot_completion_inputs_changed')
    verify_result(record)
    with closing(_connect(plan)) as db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT * FROM jobs WHERE task_id=?',(lease['task_id'],)).fetchone()
        if row is None or (row['epoch'],row['generation'])!=(lease['epoch'],lease['generation']):
            raise RequestBlocked('shot_completion_superseded')
        if json.loads(row['lease'] or '{}')!=lease:
            raise RequestBlocked('shot_completion_binding_changed')
        previous = db.execute('SELECT sequence,record FROM commits WHERE operation_id=?',(lease['operation_id'],)).fetchone()
        raw = json.dumps(record,ensure_ascii=False,sort_keys=True)
        if previous and previous['record']!=raw:
            raise RequestBlocked('shot_commit_changed')
        sequence = previous['sequence'] if previous else db.execute(
            'INSERT INTO commits(operation_id,task_id,epoch,generation,record) VALUES (?,?,?,?,?)',
            (lease['operation_id'],lease['task_id'],lease['epoch'],lease['generation'],raw)).lastrowid
        db.execute('UPDATE jobs SET status=?,updated_at=? WHERE task_id=?',
                   (record.get('outcome','committed'),now(),lease['task_id']))
        db.commit()
    return sequence


def pending_receipt(plan, epoch, task_id):
    db = _connect(plan,readonly=True)
    if db is None:
        return None
    with closing(db):
        row = db.execute('SELECT lease FROM jobs WHERE task_id=? AND epoch=?',(task_id,epoch)).fetchone()
    if not row or not row['lease']:
        return None
    lease = json.loads(row['lease'])
    path = Path(lease['output_dir'])/'completion.json'
    if not path.is_file():
        return None
    record = json.loads(path.read_text(encoding='utf-8'))
    if record.get('lease')!=lease:
        raise RequestBlocked('shot_completion_binding_changed')
    verify_result(record)
    return record


def restore(plan, state, *, persist=False, session_id=None):
    """Replay valid journal entries; task results and cursor share a checkpoint."""
    db = _connect(plan,readonly=True)
    if db is None:
        return
    with closing(db):
        rows = db.execute('''SELECT c.* FROM commits c JOIN jobs j ON j.task_id=c.task_id
            AND j.epoch=c.epoch AND j.generation=c.generation WHERE c.sequence>? ORDER BY c.sequence''',
            (state.get('shot_commit_cursor',0),)).fetchall()
    for row in rows:
        record = json.loads(row['record'])
        if not _valid_inputs(record,state):
            continue
        task = next((t for t in plan.execution_tasks if t.id==row['task_id']),None)
        if task is None:
            continue
        from .models import TaskStatus
        try:
            verify_result(record)
        except RequestBlocked as exc:
            if persist:
                raise
            task.status = TaskStatus.PENDING
            task.blocked_reason = str(exc)
            continue
        if 'failure' in record:
            task.blocked_reason = record['failure']
            task.status = TaskStatus.PENDING
            if persist:
                state.setdefault('shot_outcomes',{})[task.id] = record.get('outcome','blocked')
                state['shot_commit_cursor'] = row['sequence']
                state['task_results'] = [t.to_dict() for t in plan.execution_tasks]
            continue
        if persist:
            publish(plan,state,record,session_id=session_id)
        task.status = TaskStatus.COMPLETED
        task.blocked_reason = task.blocked_at = None
        if persist:
            state['shot_commit_cursor'] = row['sequence']
            state['task_results'] = [t.to_dict() for t in plan.execution_tasks]


def publish(plan, state, record, *, session_id=None):
    """Single-writer materialization; repeatable after journal commit."""
    from .artifact_store import write_output_key, read_project_output, write_project_output
    from .ownership import ensure_role_can_write_key
    task = next(t for t in plan.execution_tasks if t.id==record['lease']['task_id'])
    result = record['result']
    if result['worker_role']!=task.owner_role:
        raise RequestBlocked('shot_completion_owner_mismatch')
    session = session_id or state.get('session_id') or record['lease']['session_id'] or 'recovered'
    paths = []
    for key in task.required_outputs:
        ensure_role_can_write_key(plan, task.owner_role, key)
        paths.append(str(write_output_key(plan,session,key,{'project_id':plan.project_id,
            'task_id':task.id,'output_key':key,'render_summary':result['summary'],
            'artifact_files':result['artifact_files'],'artifact_metadata':result['metadata']})))
    previous = read_project_output(plan,'review.evidence')
    evidence = {'task_id':task.id,'worker_role':result['worker_role'],'segment_id':result['segment_id'],
                'summary':result['summary'],'artifact_files':result['artifact_files'],
                'output_records':paths,'metadata':result['metadata']}
    entries = [e for e in previous.get('render_evidence',[]) if e.get('task_id')!=task.id]+[evidence]
    write_project_output(plan,'review.evidence',{**previous,'project_id':plan.project_id,
        'session_id':session,'render_evidence':entries})
    return evidence
