"""Real durable receipts, fencing and completion-order coordinator writes."""
from dataclasses import replace
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from threading import Event

import pytest

from test_execution_control import plan
from manimind import shot_queue as queue
from manimind.execution_control import RequestBlocked, bounded_map
from manimind.models import TaskStatus
from manimind.worker_adapters import WorkerRunResult


@pytest.fixture
def queued(plan):
    tasks = [t for t in plan.execution_tasks if t.id.startswith('render.')][:2]
    plan.production_context = {'session_id':'one','revisions':{},
        'active_work':{'work_id':'frozen','targets':[t.id for t in tasks],
            'allowed':[{'task_id':t.id,'stage':'dispatch'} for t in tasks],'bindings':{}}}
    return plan,tasks,queue.freeze(plan,tasks)


@pytest.mark.parametrize('name, data', [('latest-cache-inputs.json', '{'), ('stale.json', '[]'),
                                       ('broken.json', '{"bindings":[1]}')])
def test_optional_cache_cannot_block_claim_or_grant_unverified_files(queued, name, data):
    plan, tasks, epoch = queued
    folder = Path(plan.runtime_layout.project_context_dir)/'tool-results'/tasks[0].id
    folder.mkdir(parents=True)
    (folder/name).write_text(data, encoding='utf-8')
    lease = queue.claim(plan, epoch, tasks[0].id)
    assert not lease['read_only_artifacts']


def result(lease,task,text='rendered'):
    path = Path(lease['output_dir'])/'media.mp4'
    path.write_text(text,encoding='utf-8')
    return WorkerRunResult(task.owner_role,task.id.removeprefix('render.').rsplit('.',1)[0],
                           'done',[str(path)],{'source_sha256':text})


def test_fast_shot_commits_before_slow_worker_finishes_and_refills(queued):
    plan,tasks,epoch = queued
    slow,fast = tasks
    third = replace(fast,id='render.third.'+fast.owner_role.removesuffix('_worker'))
    plan.execution_tasks.append(third)
    plan.production_context['active_work']['targets'].append(third.id)
    plan.production_context['active_work']['allowed'].append({'task_id':third.id,'stage':'dispatch'})
    epoch = queue.freeze(plan,[slow,fast,third])
    fast_committed, third_started = Event(),Event()
    rows = {}
    def prepare(index,task):
        rows[task.id] = queue.claim(plan,epoch,task.id)
    def run(task):
        if task.id==slow.id:
            assert third_started.wait(4), 'the completed slot was not replenished'
            assert fast_committed.is_set(), 'the fast result waited behind a batch barrier'
        if task.id==third.id:
            third_started.set()
        return queue.save_result(rows[task.id],result(rows[task.id],task))
    def consume(index,record):
        queue.commit(plan,record)
        queue.restore(plan,plan.production_context,persist=True)
        if record['lease']['task_id']==fast.id:
            fast_committed.set()
    records = bounded_map(run,[slow,fast,third],max_workers=2,before_submit=prepare,on_completed=consume)
    assert [r['lease']['task_id'] for r in records]==[slow.id,fast.id,third.id]
    assert all(t.status==TaskStatus.COMPLETED for t in [slow,fast,third])
    with sqlite3.connect(Path(plan.runtime_layout.project_context_dir)/'shot-queue.sqlite3') as db:
        order = [r[0] for r in db.execute('SELECT task_id FROM commits ORDER BY sequence')]
    assert order[0]==fast.id and third_started.is_set()


def test_completion_is_replayed_once_and_read_projection_never_writes(queued):
    plan,tasks,epoch = queued
    task = tasks[0]
    lease = queue.claim(plan,epoch,task.id)
    record = queue.save_result(lease,result(lease,task))
    sequence = queue.commit(plan,record)
    assert queue.commit(plan,record)==sequence
    view = {'revisions':{},'task_results':[]}
    queue.restore(plan,view)
    assert task.status==TaskStatus.COMPLETED and 'shot_commit_cursor' not in view
    assert not (Path(plan.runtime_layout.project_context_dir)/'artifacts'/f'{plan.project_id}.review.evidence.json').exists()
    queue.restore(plan,view,persist=True)
    assert view['shot_commit_cursor']==sequence
    before = view.copy()
    queue.restore(plan,view,persist=True)
    assert view==before
    with sqlite3.connect(Path(plan.runtime_layout.project_context_dir)/'shot-queue.sqlite3') as db:
        assert db.execute('SELECT count(*) FROM commits').fetchone()[0]==1


def test_late_old_worker_cannot_commit_or_overwrite_new_media(queued):
    plan,tasks,epoch = queued
    task = tasks[0]
    old = queue.claim(plan,epoch,task.id)
    previous = queue.save_result(old,result(old,task,'old'))
    plan.production_context['active_work']['targets'].append('new-approved-shot')
    fresh_epoch = queue.freeze(plan,tasks)
    fresh = queue.claim(plan,fresh_epoch,task.id)
    current = queue.save_result(fresh,result(fresh,task,'new'))
    queue.commit(plan,current)
    Path(old['output_dir'],'media.mp4').write_text('late-old-write',encoding='utf-8')
    with pytest.raises(RequestBlocked,match='artifact_changed|superseded'):
        queue.commit(plan,previous)
    assert fresh['generation']>old['generation']
    assert Path(fresh['output_dir'],'media.mp4').read_text()=='new'


def test_worker_clone_and_receipt_restrict_shared_state_and_paths(queued,tmp_path):
    plan,tasks,epoch = queued
    lease = queue.claim(plan,epoch,tasks[0].id)
    worker = queue.worker_plan(plan,lease)
    worker.execution_tasks[0].status = TaskStatus.COMPLETED
    worker.production_context['revisions']['new'] = 1
    assert plan.execution_tasks[0].status!=TaskStatus.COMPLETED
    assert 'new' not in plan.production_context['revisions']
    escaped = tmp_path/'outside.mp4'
    escaped.write_text('unowned')
    with pytest.raises(RequestBlocked,match='outside_generation'):
        queue.save_result(lease,WorkerRunResult(tasks[0].owner_role,'s1','bad',[str(escaped)],{}))
    with pytest.raises(RequestBlocked,match='owner_active'):
        queue.claim(plan,epoch,tasks[0].id)


def test_dead_worker_completion_survives_before_coordinator_commit(queued,tmp_path):
    plan,tasks,epoch = queued
    task = tasks[0]
    lease = queue.claim(plan,epoch,task.id)
    data = tmp_path/'lease.json'
    data.write_text(json.dumps(lease),encoding='utf-8')
    script = '''import json,os,sys
from pathlib import Path
from manimind.shot_queue import save_result
from manimind.worker_adapters import WorkerRunResult
lease=json.loads(Path(sys.argv[1]).read_text(encoding='utf-8'))
media=Path(lease['output_dir'])/'media.mp4'
media.write_text('finished once')
save_result(lease,WorkerRunResult(sys.argv[2],'s1','done',[str(media)],{}))
os._exit(73)
'''
    child = subprocess.run([sys.executable,'-c',script,str(data),task.owner_role],capture_output=True,text=True)
    assert child.returncode==73,child.stderr
    recovered = queue.pending_receipt(plan,epoch,task.id)
    assert recovered is not None
    queue.commit(plan,recovered)
    queue.restore(plan,plan.production_context,persist=True)
    assert task.status==TaskStatus.COMPLETED


def test_blocked_job_does_not_become_ready_on_process_restart(queued):
    plan,tasks,epoch = queued
    task = tasks[0]
    lease = queue.claim(plan,epoch,task.id)
    queue.commit(plan,{'lease':lease,'failure':'shot_budget_exceeded','outcome':'blocked','artifacts':{}})
    assert queue.freeze(plan,tasks)==epoch
    queue.restore(plan,plan.production_context,persist=True)
    assert task.blocked_reason=='shot_budget_exceeded'
    with pytest.raises(RequestBlocked,match='shot_not_ready:blocked'):
        queue.claim(plan,epoch,task.id)


def test_changed_receipt_cannot_redirect_a_generation_or_omit_file_bindings(queued):
    from copy import deepcopy
    plan,tasks,epoch = queued
    task = tasks[0]
    lease = queue.claim(plan,epoch,task.id)
    record = queue.save_result(lease,result(lease,task))
    changed = deepcopy(record)
    changed['lease']['owner_started'] += 1
    with pytest.raises(RequestBlocked,match='binding_changed'):
        queue.commit(plan,changed)
    changed = deepcopy(record)
    changed['artifacts'] = {}
    with pytest.raises(RequestBlocked,match='bindings_incomplete'):
        queue.commit(plan,changed)

from test_agent_work_references import work_state
from manimind import production_control as control
from manimind.worker_adapters import _controlled_worker
from manimind.execution_control import request_task

def setup_queue(plan, repair=False):
    task = next(t for t in plan.execution_tasks if t.id=='render.s2.manim')
    state = work_state(plan)
    state['action'] = 'repair' if repair else 'batch'
    state['active_work']['targets'] = ['s2']
    state['revisions'] = {'s2': 1} if repair else {}
    plan.production_context = state
    control.prepare_agent_work_refs(plan, state)
    return task, queue.freeze(plan, [task])

def test_first_rolling_repair_keeps_parent_source(plan, monkeypatch):
    task, epoch = setup_queue(plan, True)
    old = Path(plan.runtime_layout.output_dir)/'manim/s2/scene.py'
    old.parent.mkdir(parents=True)
    old.write_text('approved original source', encoding='utf-8')
    lease = queue.claim(plan, epoch, task.id)
    worker = queue.worker_plan(plan, lease)
    monkeypatch.setattr('manimind.production_quality.require_media_quality', lambda _: None)
    seen = []
    @_controlled_worker
    def render(**kwargs):
        seen.append(Path(kwargs['shared_context']['_source_context']['source_artifact']).read_text(encoding='utf-8'))
        return WorkerRunResult(task.owner_role, 's2', 'done', [], {})
    render(plan=worker, segment=plan.segments[1], task=task, session_id='origin',
           shared_context={'storyboard_outline':[{'segment_id':'s2'}]})
    assert seen == ['approved original source']

@pytest.mark.parametrize('damage', [None, 'invalid_json', 'broken_files'])
def test_crash_after_worker_cache_before_completion_checks_result(plan, monkeypatch, damage):
    task, epoch = setup_queue(plan)
    lease = queue.claim(plan, epoch, task.id)
    monkeypatch.setattr('manimind.production_quality.require_media_quality', lambda _: None)
    effects = []
    @_controlled_worker
    def render(**kwargs):
        media = Path(kwargs['plan'].runtime_layout.output_dir)/'manim/s2/scene.mp4'
        media.parent.mkdir(parents=True, exist_ok=True)
        media.write_bytes(b'completed once')
        effects.append(str(media))
        return WorkerRunResult(task.owner_role, 's2', 'done', [str(media)], {})
    render(plan=queue.worker_plan(plan, lease), segment=plan.segments[1], task=task,
           session_id='origin', shared_context={'storyboard_outline':[{'segment_id':'s2'}]})
    assert len(effects)==1
    # The project loses the coordinator before save_result.
    if damage:
        folder = Path(plan.runtime_layout.project_context_dir)/'tool-results'/task.id
        cache, = [path for path in folder.glob('*.json') if path.name != 'latest-cache-inputs.json']
        if damage == 'invalid_json':
            cache.write_text('{', encoding='utf-8')
        else:
            record = json.loads(cache.read_text(encoding='utf-8'))
            record['artifact_files'].append(None)
            cache.write_text(json.dumps(record), encoding='utf-8')
    dead = {**lease, 'owner_pid':99999999, 'owner_started':-1}
    with sqlite3.connect(Path(plan.runtime_layout.project_context_dir)/'shot-queue.sqlite3') as db:
        db.execute('UPDATE jobs SET lease=? WHERE task_id=?', (json.dumps(dead), task.id))
    fresh = queue.claim(plan, epoch, task.id)
    recovered = render(plan=queue.worker_plan(plan, fresh), segment=plan.segments[1], task=task,
                       session_id='reopened', shared_context={'storyboard_outline':[{'segment_id':'s2'}]})
    assert bool(recovered.metadata.get('tool_cache_hit')) == (damage is None)
    assert len(effects) == (2 if damage else 1)
    queue.save_result(fresh, recovered)

def test_repair_prefers_current_project_source_without_its_optional_tool_cache(plan):
    from manimind.artifact_store import write_project_output
    import hashlib
    task, epoch = setup_queue(plan, True)
    output = Path(plan.runtime_layout.output_dir)
    current = output/'prior-current/manim/s2/scene.py'
    current.parent.mkdir(parents=True)
    current.write_text('current accepted source', encoding='utf-8')
    historical = output/'prior-history/manim/s2/scene.py'
    historical.parent.mkdir(parents=True)
    historical.write_text('obsolete source from a different candidate', encoding='utf-8')
    write_project_output(plan, 'review.evidence', {'render_evidence':[
        {'task_id':task.id, 'artifact_files':[str(current)], 'metadata':{}}]})
    cache = Path(plan.runtime_layout.project_context_dir)/'tool-results'/task.id/'old-valid.json'
    cache.parent.mkdir(parents=True)
    cache.write_text(json.dumps({'summary':'old', 'metadata':{}, 'artifact_files':[str(historical)],
        'bindings':{str(historical):hashlib.sha256(historical.read_bytes()).hexdigest()}}), encoding='utf-8')
    lease = queue.claim(plan, epoch, task.id)
    assert str(historical) in lease['read_only_artifacts']
    worker = queue.worker_plan(plan, lease)
    selected = queue.parent_source(worker, Path(worker.runtime_layout.output_dir)/'manim/s2/scene.py')
    assert selected == current

def test_freeze_cannot_register_a_task_outside_the_frozen_allowance(plan):
    from manimind.execution_control import PROFILES
    task = next(t for t in plan.execution_tasks if t.id=='render.s2.manim')
    state = work_state(plan)
    state['active_work']['targets'] = ['s1']
    state['active_work']['allowed'][0].update(task_id='render.s1.html', targets=['s1'],
        profile='html', resources=dict(PROFILES['html']))
    plan.production_context = state
    with pytest.raises(RequestBlocked, match='unplanned|not_frozen|not_allowed'):
        epoch = queue.freeze(plan, [task])
        queue.claim(plan, epoch, task.id)

def test_wrong_worker_role_is_rejected_before_the_durable_commit(plan):
    task, epoch = setup_queue(plan)
    lease = queue.claim(plan, epoch, task.id)
    media = Path(lease['output_dir'])/'media.mp4'
    media.write_bytes(b'real fixture artifact')
    record = queue.save_result(lease, WorkerRunResult('html_worker','s2','wrong owner',[str(media)],{}))
    with pytest.raises(RequestBlocked, match='owner'):
        queue.commit(plan, record)

def test_rework_revision_prevents_old_journal_completion_from_reviving(plan):
    from manimind.models import TaskStatus
    task, epoch = setup_queue(plan)
    lease = queue.claim(plan, epoch, task.id)
    media = Path(lease['output_dir'])/'media.mp4'
    media.write_bytes(b'completed before user rework')
    record = queue.save_result(lease, WorkerRunResult(task.owner_role,'s2','done',[str(media)],{}))
    queue.commit(plan, record)
    plan.production_context['revisions']['s2'] = 1
    task.status = TaskStatus.PENDING
    queue.restore(plan, plan.production_context, persist=True)
    assert task.status == TaskStatus.PENDING
    assert plan.production_context.get('shot_commit_cursor', 0) == 0

def test_cursor_and_task_results_survive_the_same_real_graph_checkpoint(plan):
    from manimind import production_graph
    task, epoch = setup_queue(plan)
    lease = queue.claim(plan, epoch, task.id)
    media = Path(lease['output_dir'])/'media.mp4'
    media.write_bytes(b'committed together')
    record = queue.save_result(lease, WorkerRunResult(task.owner_role,'s2','done',[str(media)],{}))
    sequence = queue.commit(plan, record)
    queue.restore(plan, plan.production_context, persist=True)
    production_graph.update(plan, plan.production_context)
    saved = production_graph.read(plan)
    assert saved['shot_commit_cursor'] == sequence
    assert next(t for t in saved['task_results'] if t['id']==task.id)['status']=='completed'


def test_real_dispatcher_publishes_fast_result_and_refills_from_the_coordinator(plan, monkeypatch):
    from dataclasses import replace
    from threading import Event, get_ident
    from types import SimpleNamespace
    from manimind.workflow import build_project_plan
    from manimind.models import TaskStatus
    from manimind.execution_control import PROFILES
    from manimind.stages import dispatch
    from manimind.artifact_store import read_project_output
    base = plan.segments[1]
    actual = build_project_plan(plan.project_id, plan.title, plan.source_bundle,
        [replace(base,id=name,title=name,estimated_seconds=seconds) for name,seconds in
         [('slow',30),('fast',20),('third',10)]])
    actual.runtime_layout = plan.runtime_layout
    tasks = [t for t in actual.execution_tasks if t.id.startswith('render.')]
    for task in actual.execution_tasks:
        if not task.id.startswith('render.'):
            task.status = TaskStatus.COMPLETED
    actual.production_context = {'session_id':'origin','status':'running','action':'batch','revisions':{},
        'active_work':{'work_id':'approved-three','targets':['slow','fast','third'],'bindings':{},
            'allowed':[{'stage':'dispatch','task_id':t.id,'targets':[t.id.split('.')[1]],'profile':'manim',
                        'resources':dict(PROFILES['manim']),'route':{}} for t in tasks]}}
    outline = [{'segment_id':s.id,'narration':s.narration,'estimated_seconds':s.estimated_seconds} for s in actual.segments]
    brief = {'segment_priorities':[{'segment_id':s.id,'primary_worker_path':'manim'} for s in actual.segments]}
    monkeypatch.setattr('manimind.production_quality.require_preproduction',lambda *a:None)
    monkeypatch.setattr('manimind.production_quality.require_audio_timing',lambda *a:None)
    monkeypatch.setattr(dispatch,'require_output_payload',lambda p,s,k:{'narrative_contract':{}} if k.endswith('narration.script') else {})
    monkeypatch.setattr(dispatch,'load_summarize_context',lambda *a:{'research_summary':'facts','glossary_terms':[],
                                                                'formula_catalog':[],'style_guide':{}})
    monkeypatch.setattr(dispatch,'load_plan_context',lambda *a:{'planner_brief':brief,'storyboard_outline':outline,'handoff_notes':{}})
    third_started = Event()
    caller, writers, worker_threads, published = get_ident(), [], [], []
    original_commit, original_publish = queue.commit, queue.publish
    def commit(*args, **kwargs):
        writers.append(get_ident())
        return original_commit(*args, **kwargs)
    def publish(*args, **kwargs):
        writers.append(get_ident())
        published.append(args[2]['lease']['task_id'])
        return original_publish(*args, **kwargs)
    monkeypatch.setattr(queue,'commit',commit)
    monkeypatch.setattr(queue,'publish',publish)
    def render(**kwargs):
        worker_threads.append(get_ident())
        segment, worker_plan = kwargs['segment'], kwargs['plan']
        if segment.id=='slow':
            assert third_started.wait(8), 'third shot did not refill the finished fast slot'
        if segment.id=='third':
            fast = next(t for t in actual.execution_tasks if t.id=='render.fast.manim')
            assert fast.status == TaskStatus.COMPLETED
            assert any(e['task_id']==fast.id for e in read_project_output(actual,'review.evidence')['render_evidence'])
            third_started.set()
        media = Path(worker_plan.runtime_layout.output_dir)/'scene.mp4'
        media.write_bytes(segment.id.encode())
        return WorkerRunResult('manim_worker',segment.id,'done',[str(media)],{})
    monkeypatch.setattr(dispatch,'render_with_worker',render)
    dispatch.run_dispatch_stage(plan=actual,session_id='origin',segment_ids=['slow','fast','third'],
                                call_role=lambda **_:pytest.fail('no model calls'),performance=SimpleNamespace(agent_workers=2))
    assert sorted(published) == sorted(task.id for task in tasks)
    assert writers and set(writers)=={caller}
    assert caller not in worker_threads
    assert all(t.status == TaskStatus.COMPLETED for t in tasks)

def _real_dispatcher_fixture(plan, monkeypatch, names=('failed','ready')):
    from dataclasses import replace
    from manimind.workflow import build_project_plan
    from manimind.models import TaskStatus
    from manimind.execution_control import PROFILES
    from manimind.stages import dispatch
    actual=build_project_plan(plan.project_id,plan.title,plan.source_bundle,
        [replace(plan.segments[1],id=name,title=name,estimated_seconds=30-i) for i,name in enumerate(names)])
    actual.runtime_layout=plan.runtime_layout
    tasks=[t for t in actual.execution_tasks if t.id.startswith('render.')]
    for task in actual.execution_tasks:
        if task not in tasks:task.status=TaskStatus.COMPLETED
    actual.production_context={'session_id':'origin','status':'running','action':'batch','revisions':{},
        'active_work':{'work_id':'approved-fixture','targets':list(names),'bindings':{},
            'allowed':[{'stage':'dispatch','task_id':t.id,'targets':[t.id.split('.')[1]],'profile':'manim',
                        'resources':dict(PROFILES['manim']),'route':{}} for t in tasks]}}
    outline=[{'segment_id':s.id,'narration':s.narration,'estimated_seconds':s.estimated_seconds} for s in actual.segments]
    brief={'segment_priorities':[{'segment_id':s.id,'primary_worker_path':'manim'} for s in actual.segments]}
    monkeypatch.setattr('manimind.production_quality.require_preproduction',lambda *a:None)
    monkeypatch.setattr('manimind.production_quality.require_audio_timing',lambda *a:None)
    monkeypatch.setattr(dispatch,'require_output_payload',lambda p,s,k:{'narrative_contract':{}} if k.endswith('narration.script') else {})
    monkeypatch.setattr(dispatch,'load_summarize_context',lambda *a:{'research_summary':'facts','glossary_terms':[],
        'formula_catalog':[],'style_guide':{}})
    monkeypatch.setattr(dispatch,'load_plan_context',lambda *a:{'planner_brief':brief,'storyboard_outline':outline,'handoff_notes':{}})
    return actual,tasks,dispatch

@pytest.mark.parametrize('failure',['budget','candidate','worker'])
def test_real_dispatcher_shot_failure_does_not_stop_later_ready_shot(plan,monkeypatch,failure):
    from types import SimpleNamespace
    from manimind.models import TaskStatus
    from manimind.agent_harness import CandidateRejected
    from manimind.worker_adapters import WorkerExecutionError
    from manimind.artifact_store import read_project_output
    actual,tasks,dispatch=_real_dispatcher_fixture(plan,monkeypatch)
    called=[]
    def render(**kwargs):
        segment,worker=kwargs['segment'],kwargs['plan']
        called.append(segment.id)
        if segment.id=='failed':
            if failure=='budget':raise RequestBlocked('shot_budget_exceeded:outer_calls')
            if failure=='candidate':raise CandidateRejected('fixture candidate rejected')
            raise WorkerExecutionError('fixture invalid shot')
        media=Path(worker.runtime_layout.output_dir)/'scene.mp4'
        media.write_bytes(b'ready shot completed once')
        return WorkerRunResult('manim_worker',segment.id,'done',[str(media)],{})
    monkeypatch.setattr(dispatch,'render_with_worker',render)
    with pytest.raises(RuntimeError,match='render_failed:render.failed.manim'):
        dispatch.run_dispatch_stage(plan=actual,session_id='origin',segment_ids=['failed','ready'],
            call_role=lambda **_:pytest.fail('no model calls'),performance=SimpleNamespace(agent_workers=1))
    assert called==['failed','ready']
    ready=next(t for t in tasks if t.id=='render.ready.manim')
    assert ready.status==TaskStatus.COMPLETED
    assert any(e['task_id']==ready.id and e['artifact_files'] for e in read_project_output(actual,'review.evidence')['render_evidence'])

def test_real_dispatcher_resumes_ready_shot_after_blocked_queue_head(plan,monkeypatch):
    from types import SimpleNamespace
    from manimind.models import TaskStatus
    actual,tasks,dispatch=_real_dispatcher_fixture(plan,monkeypatch)
    epoch=queue.freeze(actual,tasks)
    lease=queue.claim(actual,epoch,'render.failed.manim')
    queue.commit(actual,{'lease':lease,'failure':'shot_budget_exceeded:outer_calls','outcome':'blocked','artifacts':{}})
    called=[]
    def render(**kwargs):
        segment,worker=kwargs['segment'],kwargs['plan']
        called.append(segment.id)
        assert segment.id=='ready','blocked queue head restarted without authorization'
        media=Path(worker.runtime_layout.output_dir)/'scene.mp4'
        media.write_bytes(b'only independent ready shot rendered')
        return WorkerRunResult('manim_worker',segment.id,'done',[str(media)],{})
    monkeypatch.setattr(dispatch,'render_with_worker',render)
    with pytest.raises(RuntimeError,match='render_failed:render.failed.manim:shot_not_ready:blocked'):
        dispatch.run_dispatch_stage(plan=actual,session_id='reopened',segment_ids=['failed','ready'],
            call_role=lambda **_:pytest.fail('no model calls'),performance=SimpleNamespace(agent_workers=1))
    assert called==['ready']
    assert next(t for t in tasks if t.id=='render.ready.manim').status==TaskStatus.COMPLETED
    with sqlite3.connect(Path(actual.runtime_layout.project_context_dir)/'shot-queue.sqlite3') as db:
        status,generation=db.execute('SELECT status,generation FROM jobs WHERE task_id=?',('render.failed.manim',)).fetchone()
    assert (status,generation)==('blocked',1)

def test_real_graph_recovers_journal_after_projection_crash_without_rendering_again(plan,monkeypatch):
    from copy import deepcopy
    from types import SimpleNamespace
    from manimind import production_graph
    from manimind.models import TaskStatus
    from manimind.artifact_store import read_project_output
    actual,tasks,dispatch=_real_dispatcher_fixture(plan,monkeypatch,names=('only',))
    state=actual.production_context
    state.update(status='ready',task_results=[t.to_dict() for t in actual.execution_tasks])
    work=deepcopy(state['active_work'])
    actual.production_context=None
    production_graph.update(actual,state)
    monkeypatch.setattr(control,'sync_routes',lambda _:None)
    monkeypatch.setattr(control,'work_list',lambda *a,**k:deepcopy(work))
    calls=[]
    def render(**kwargs):
        calls.append(kwargs['segment'].id)
        media=Path(kwargs['plan'].runtime_layout.output_dir)/'scene.mp4'
        media.write_bytes(b'finished once before projection crash')
        return WorkerRunResult('manim_worker','only','done',[str(media)],{})
    monkeypatch.setattr(dispatch,'render_with_worker',render)
    from manimind import artifact_store
    original_write=artifact_store.write_output_key
    crashes=[]
    def interrupted_write(*args,**kwargs):
        if not crashes:
            crashes.append('projection failed after durable journal commit')
            raise OSError('fixture_projection_crash_after_commit')
        return original_write(*args,**kwargs)
    monkeypatch.setattr(artifact_store,'write_output_key',interrupted_write)
    def minimal_batch_stage(_plan,current):
        if next(t for t in tasks if t.id=='render.only.manim').status!=TaskStatus.COMPLETED:
            dispatch.run_dispatch_stage(plan=_plan,session_id=current['session_id'],segment_ids=['only'],
                call_role=lambda **_:pytest.fail('no model calls'),performance=SimpleNamespace(agent_workers=1))
        current.update(status='waiting_for_human',checkpoint='batch',binding='fixture-real-journal',targets=['only'])
    monkeypatch.setattr(production_graph,'execute_stage',minimal_batch_stage)
    with pytest.raises(OSError,match='fixture_projection_crash_after_commit'):
        production_graph.advance(actual,'origin','offline fixture')
    failed=production_graph.read(actual)
    assert failed.get('shot_commit_cursor',0)==0
    assert next(t for t in failed['task_results'] if t['id']=='render.only.manim')['status']=='pending'
    assert not read_project_output(actual,'review.evidence').get('render_evidence')
    with sqlite3.connect(Path(actual.runtime_layout.project_context_dir)/'shot-queue.sqlite3') as db:
        sequence,count=db.execute('SELECT max(sequence),count(*) FROM commits').fetchone()
    assert sequence==count==1
    recovered=production_graph.advance(actual,'reopened','offline fixture')
    assert recovered['status']=='waiting_for_human'
    assert recovered['shot_commit_cursor']==sequence
    assert next(t for t in recovered['task_results'] if t['id']=='render.only.manim')['status']=='completed'
    assert calls==['only']
    entries=read_project_output(actual,'review.evidence')['render_evidence']
    assert len(entries)==1 and entries[0]['task_id']=='render.only.manim'
    persisted=production_graph.read(actual)
    assert persisted['shot_commit_cursor']==sequence and persisted['task_results']==recovered['task_results']
    with sqlite3.connect(Path(actual.runtime_layout.project_context_dir)/'shot-queue.sqlite3') as db:
        assert db.execute('SELECT count(*) FROM commits').fetchone()[0]==1

def test_journal_rejects_result_from_a_different_shot_before_commit(plan):
    from test_agent_work_references import work_state
    from manimind import production_control,shot_queue
    from manimind.worker_adapters import WorkerRunResult
    task=next(t for t in plan.execution_tasks if t.id=='render.s2.manim')
    state=work_state(plan)
    state['active_work']['targets']=['s2']
    plan.production_context=state
    production_control.prepare_agent_work_refs(plan,state)
    epoch=shot_queue.freeze(plan,[task])
    lease=shot_queue.claim(plan,epoch,task.id)
    media=Path(lease['output_dir'])/'scene.mp4'
    media.write_bytes(b'fixture returned for wrong target')
    record=shot_queue.save_result(lease,WorkerRunResult(task.owner_role,'s1','wrong shot',[str(media)],{}))
    with pytest.raises(RequestBlocked,match='segment|target|shot.*mismatch'):
        shot_queue.commit(plan,record)


@pytest.mark.parametrize('window',['submitted','validated'])
def test_agent_receipt_before_adapter_cache_survives_repeated_generation_recovery(plan, monkeypatch, window):
    from test_agent_harness import install, run, happy, call, sha
    from manimind import agent_harness
    import hashlib
    task, epoch = setup_queue(plan)
    lease = queue.claim(plan, epoch, task.id)
    def private_worker(lease):
        worker_plan = queue.worker_plan(plan, lease)
        folder = Path(worker_plan.runtime_layout.output_dir)/'manim/s2'
        folder.mkdir(parents=True, exist_ok=True)
        source, media, report, frame = [folder/name for name in ('scene.py','scene.mp4','qa.json','frame.png')]
        checked, renders = {}, []
        def validate(text):
            renders.append(text)
            source.write_text(text, encoding='utf-8')
            media.write_bytes(('video:'+text).encode())
            frame.write_bytes(('frame:'+text).encode())
            quality = {'status':'pass','report_path':str(report),'issues':[],
                       'samples':[{'path':str(frame),'time_seconds':0}],
                       'video_sha256':hashlib.sha256(media.read_bytes()).hexdigest()}
            report.write_text(json.dumps(quality), encoding='utf-8')
            checked.update(attempts=len(renders),quality=quality)
        return {'plan':worker_plan,'validate':validate,'checked':checked,'renders':renders,
                'artifacts':lambda:[str(source),str(media),str(report),str(frame)],
                'source':source,'media':media,'report':report,'frame':frame}
    first = private_worker(lease)
    install(monkeypatch, happy())
    if window=='validated':
        original_write = agent_harness._write_json
        def interrupted_write(path,value):
            original_write(path,value)
            if Path(path).name=='validation.json':
                raise SystemExit(73)
        monkeypatch.setattr(agent_harness,'_write_json',interrupted_write)
        with pytest.raises(SystemExit):
            run(first)
        monkeypatch.setattr(agent_harness,'_write_json',original_write)
    else:
        text, meta = run(first)
        assert text=='good'
    assert first['renders']==['good']
    dead = {**lease, 'owner_pid':99999999, 'owner_started':-1}
    with sqlite3.connect(Path(plan.runtime_layout.project_context_dir)/'shot-queue.sqlite3') as db:
        db.execute('UPDATE jobs SET lease=? WHERE task_id=?', (json.dumps(dead), task.id))
    fresh = queue.claim(plan, epoch, task.id)
    install(monkeypatch, [] if window=='submitted' else [call('submit_candidate',{'source_sha256':sha('good')})])
    text, meta = run(private_worker(fresh), session='reopened')
    assert text=='good'


    # A second coordinator death still refers to the original submitted media.
    dead = {**fresh, 'owner_pid':99999999, 'owner_started':-1}
    with sqlite3.connect(Path(plan.runtime_layout.project_context_dir)/'shot-queue.sqlite3') as db:
        db.execute('UPDATE jobs SET lease=? WHERE task_id=?',(json.dumps(dead),task.id))
    third=queue.claim(plan,epoch,task.id)
    current=private_worker(third)
    install(monkeypatch, [])
    text,meta=run(current,session='reopened-again')
    assert text=='good' and current['renders']==[]
    assert current['media'].read_bytes()==b'video:good'
    assert third['previous_output_dirs']==[fresh['output_dir'],lease['output_dir']]


@pytest.mark.parametrize('damage', ['missing', 'changed'])
def test_damaged_uningested_commit_keeps_status_and_explicit_repair_available(plan, damage):
    from copy import deepcopy
    from manimind import production_graph
    from manimind import production_control as control
    task = next(t for t in plan.execution_tasks if t.id.startswith('render.'))
    state = control._legacy_control(plan)
    state.update(session_id='review', status='blocked', action='batch', targets=['s1'], versions={},
        active_work={'targets':[task.id], 'allowed':[{'task_id':task.id, 'stage':'dispatch'}], 'bindings':{}},
        task_results=[t.to_dict() for t in plan.execution_tasks])
    plan.production_context = state
    epoch = queue.freeze(plan, [task])
    lease = queue.claim(plan, epoch, task.id)
    media = Path(lease['output_dir'])/'media.mp4'
    media.write_bytes(b'original')
    record = queue.save_result(lease, WorkerRunResult(task.owner_role, 's1', 'done', [str(media)], {}))
    queue.commit(plan, record)
    plan.production_context = None
    production_graph.update(plan, state)
    if damage == 'missing':
        media.unlink()
    else:
        media.write_bytes(b'changed')
    current = control.status(plan)
    assert task.id not in current['rendered_tasks']
    assert 'return' in current['available_actions']
    view = deepcopy(plan)
    production_graph.restore_tasks(view, state)
    bad = next(t for t in view.execution_tasks if t.id == task.id)
    assert bad.status == TaskStatus.PENDING
    assert bad.blocked_reason.startswith('shot_completion_artifact_changed:')
    with pytest.raises(RequestBlocked, match='shot_completion_artifact_changed'):
        queue.restore(plan, state, persist=True)
    repaired = control.command(plan, action='return', checkpoint_id=current['checkpoint_id'],
        target_version=current['target_version'], session_id='review', checkpoint='batch',
        segment_id='s1', reason='重新制作损坏媒体')
    assert repaired['action'] == 'repair' and repaired['revisions']['s1'] == 1
    plan.production_context = production_graph.read(plan)
    plan.production_context['active_work'] = {
        'targets':[task.id], 'allowed':[{'task_id':task.id, 'stage':'dispatch'}], 'bindings':{}}
    fresh_epoch = queue.freeze(plan, [task])
    fresh = queue.claim(plan, fresh_epoch, task.id)
    assert fresh_epoch != epoch and fresh['generation'] > lease['generation']


def test_journal_materialization_preserves_worker_output_ownership(plan):
    from manimind.artifact_store import output_path_for_key
    task, epoch = setup_queue(plan)
    lease = queue.claim(plan, epoch, task.id)
    media = Path(lease['output_dir'])/'scene.mp4'
    media.write_bytes(b'valid worker media')
    record = queue.save_result(lease, WorkerRunResult(task.owner_role, 's2', 'done', [str(media)], {}))
    queue.commit(plan, record)
    forbidden = plan.project_id+'.narration.script'
    task.required_outputs = [forbidden]
    with pytest.raises(PermissionError, match='ownership_violation'):
        queue.restore(plan, plan.production_context, persist=True)
    assert not output_path_for_key(plan, 'origin', forbidden).exists()
    assert plan.production_context.get('shot_commit_cursor', 0) == 0
