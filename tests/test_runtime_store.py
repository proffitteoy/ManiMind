"""运行时落盘与快照恢复测试。"""

import json
from pathlib import Path

import pytest

from manimind.bootstrap import build_runtime_layout
from manimind.context_assembly import build_context_packet
from manimind.models import (
    EventType,
    PipelineStage,
    RuntimeLayout,
    SegmentModality,
    SegmentSpec,
    SourceBundle,
    TaskStatus,
)
from manimind.runtime import derive_current_stage, load_project_runtime
from manimind.runtime_store import (
    load_execution_task_snapshot,
    persist_agent_message,
    persist_context_packet,
    persist_plan_snapshot,
    persist_task_update,
)
from manimind.workflow import build_project_plan


@pytest.mark.parametrize('actor,scope', [('lead', 'project'), ('lead', 'session'), ('planner', 'denied'), ('missing', 'unknown')])
def test_role_output_writer_checks_ownership_before_writing_any_path(tmp_path, actor, scope):
    from copy import deepcopy
    from manimind.artifact_store import output_path_for_key, write_role_output

    plan = _demo_plan(tmp_path)
    key = plan.project_id + ('.session.research-handoff' if scope == 'session' else '.research.summary')
    path = output_path_for_key(plan, 'ownership', key)
    before = deepcopy(plan.to_dict())
    before_files = list(tmp_path.rglob('*'))
    payload = {'summary': '同一角色与产物身份。'}
    if scope in {'denied', 'unknown'}:
        with pytest.raises(PermissionError, match='ownership_violation' if scope == 'denied' else 'unknown_role'):
            write_role_output(plan=plan, session_id='ownership', role_id=actor, key=key, payload=payload)
        assert not path.exists() and list(tmp_path.rglob('*')) == before_files
    else:
        assert write_role_output(plan=plan, session_id='ownership', role_id=actor, key=key, payload=payload) == path
        assert json.loads(path.read_text(encoding='utf-8')) == payload
        assert not list(path.parent.glob('*.tmp'))
    assert plan.to_dict() == before


@pytest.mark.parametrize('content', [None, '{invalid', '[]'])
def test_optional_output_reader_keeps_missing_and_invalid_payloads_distinct_from_required(tmp_path, content):
    from manimind.artifact_store import output_path_for_key, read_output_payload, require_output_payload

    plan = _demo_plan(tmp_path)
    key = plan.project_id + '.research.summary'
    path = output_path_for_key(plan, 'read-contract', key)
    if content is not None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding='utf-8')
    assert read_output_payload(plan, 'read-contract', key) is None
    with pytest.raises(RuntimeError, match='missing_required_outputs:' + key):
        require_output_payload(plan, 'read-contract', key)


def test_empty_object_is_a_present_output_for_both_readers(tmp_path):
    from manimind.artifact_store import read_output_payload, require_output_payload, write_output_key

    plan = _demo_plan(tmp_path)
    key = plan.project_id + '.research.summary'
    write_output_key(plan, 'read-contract', key, {})
    assert read_output_payload(plan, 'read-contract', key) == {}
    assert require_output_payload(plan, 'read-contract', key) == {}


def test_artifact_and_runtime_json_use_the_same_serialized_bytes(tmp_path):
    from manimind.artifact_store import write_output_key
    from manimind.runtime_store import _write_json

    plan=_demo_plan(tmp_path)
    payload={'说明':'原稿与 $x^2$ 保持原文。','rows':[{'text':'第一句。\n第二句。','value':1.5}]}
    artifact=write_output_key(plan,'one','demo.research.summary',payload)
    snapshot=tmp_path/'snapshot.json'
    _write_json(snapshot,payload)
    assert artifact.read_bytes()==snapshot.read_bytes()
    assert json.loads(artifact.read_text(encoding='utf-8'))==payload


def test_atomic_json_replace_failure_keeps_the_last_complete_document(tmp_path,monkeypatch):
    from manimind.runtime_store import _write_json

    path=tmp_path/'state.json'
    _write_json(path,{'version':'confirmed','原稿':'保留这句话。'})
    before=path.read_bytes()
    def unavailable(*args):
        raise OSError('replacement temporarily unavailable')
    with monkeypatch.context() as patch:
        patch.setattr('os.replace',unavailable)
        with pytest.raises(OSError,match='temporarily unavailable'):
            _write_json(path,{'version':'candidate','原稿':'新的候选。'})
    assert path.read_bytes()==before
    assert json.loads(path.read_text(encoding='utf-8'))['version']=='confirmed'



def _demo_plan(root: Path):
    plan = build_project_plan(
        project_id="demo",
        title="demo",
        source_bundle=SourceBundle(paper_path="paper.pdf"),
        segments=[
            SegmentSpec(
                id="seg-1",
                title="hybrid",
                goal="goal",
                narration="narration",
                modality=SegmentModality.HYBRID,
                formulas=["x^2"],
                requires_svg_motion=True,
            )
        ],
    )
    layout = build_runtime_layout("demo", root=root)
    plan.runtime_layout = RuntimeLayout(
        project_context_dir=layout.project_context_dir,
        session_context_root=layout.session_context_root,
        output_dir=layout.output_dir,
        bootstrap_report=layout.bootstrap_report,
        doctor_report=layout.doctor_report,
    )
    return plan


@pytest.mark.parametrize('field,value', [
    ('key', ''), ('summary', ' '), ('writer_role', ''), ('invalidation_rule', None),
    ('consumer_roles', []), ('consumer_roles', 'lead'), ('consumer_roles', ['']),
    ('scope', 'unknown'), ('lifecycle', 'session'),
])
def test_context_contract_rejects_missing_governance_and_mixed_lifetimes(field, value):
    from manimind.models import ContextRecord, ContextScope
    fields = dict(key='demo.fact', scope=ContextScope.LONG_TERM, summary='事实',
        writer_role='lead', consumer_roles=['coordinator'], lifecycle='project',
        invalidation_rule='source_changed')
    fields[field] = value
    with pytest.raises(ValueError):
        ContextRecord(**fields)


def test_context_contract_accepts_json_scope_and_round_trips_both_lifetimes():
    from manimind.models import ContextRecord, ContextScope
    from manimind.workflow import build_context_blueprint
    for record in build_context_blueprint('demo'):
        payload = json.loads(json.dumps(record.to_dict()))
        restored = ContextRecord(**payload)
        assert restored.to_dict() == record.to_dict()
        assert isinstance(restored.scope, ContextScope)


@pytest.mark.parametrize('key,scope,folder', [
    ('demo.review.return.memo', 'short_term', 'session'),
    ('demo.review.return.prompt_patch', 'short_term', 'session'),
    ('demo.temporary.asset.manifest', 'short_term', 'session'),
    ('demo.temporary.approved', 'short_term', 'session'),
    ('demo.session.confirmed', 'long_term', 'project'),
    ('demo.asset.manifest', 'long_term', 'output'),
    ('demo.final.approved', 'long_term', 'output'),
    ('demo.research.summary', 'long_term', 'project'),
    ('legacy.session.trace', None, 'session'),
    ('legacy.final.approved', None, 'output'),
    ('legacy.fact', None, 'project'),
])
def test_declared_context_scope_owns_storage_before_key_spelling(tmp_path, key, scope, folder):
    from copy import deepcopy
    from manimind.artifact_store import output_path_for_key, write_output_key, read_output_payload
    from manimind.models import ContextRecord, ContextScope
    plan = _demo_plan(tmp_path)
    if scope and not any(record.key == key for record in plan.contexts):
        plan.contexts.append(ContextRecord(key=key, scope=scope, summary='已声明的上下文',
            writer_role='lead', consumer_roles=['lead'],
            lifecycle='session' if scope=='short_term' else 'project', invalidation_rule='source_changed'))
    before = deepcopy(plan.to_dict())
    parents = {'session': Path(plan.runtime_layout.session_context_root)/'first-session'/'artifacts',
               'project': Path(plan.runtime_layout.project_context_dir)/'artifacts',
               'output': Path(plan.runtime_layout.output_dir)/'artifacts'}
    path = output_path_for_key(plan, 'First Session', key)
    assert path.parent == parents[folder]
    assert not path.exists()
    write_output_key(plan, 'First Session', key, {'text': '第一轮'})
    if folder == 'session':
        other = write_output_key(plan, 'second', key, {'text': '第二轮'})
        assert other != path
        assert read_output_payload(plan, 'First Session', key) == {'text': '第一轮'}
        assert read_output_payload(plan, 'second', key) == {'text': '第二轮'}
    assert plan.to_dict() == before
    assert not list(path.parent.glob('*.tmp'))


def test_persist_plan_snapshot_writes_core_files(tmp_path) -> None:
    plan = _demo_plan(tmp_path)
    paths = persist_plan_snapshot(
        plan=plan,
        session_id="session-1",
        source_manifest="demo.json",
    )
    assert Path(paths["state"]).exists()
    assert Path(paths["context_records"]).exists()
    assert Path(paths["execution_tasks"]).exists()
    assert Path(paths["project_plan"]).exists()

    state_payload = json.loads(Path(paths["state"]).read_text(encoding="utf-8"))
    assert state_payload["project_id"] == "demo"
    assert state_payload["current_stage"] == "prestart"


def test_context_and_task_logs_are_persisted(tmp_path) -> None:
    plan = _demo_plan(tmp_path)
    persist_plan_snapshot(
        plan=plan,
        session_id="session-1",
        source_manifest="demo.json",
    )
    packet = build_context_packet(
        plan=plan,
        role_id="coordinator",
        stage=PipelineStage.PLAN,
    )
    context_paths = persist_context_packet(
        plan=plan,
        session_id="session-1",
        packet=packet,
        prompt_sections=["role", "context"],
    )
    assert Path(context_paths["context_packet"]).exists()

    plan.execution_tasks[0].status = TaskStatus.COMPLETED
    task_paths = persist_task_update(
        plan=plan,
        session_id="session-1",
        mutation={
            "success": True,
            "task_id": "ingest.sources",
            "from_status": "pending",
            "to_status": "completed",
            "reason": None,
            "verification_nudge_needed": False,
        },
    )
    assert Path(task_paths["task_update"]).exists()
    assert Path(task_paths["project_execution_tasks"]).exists()

    project_events = (
        Path(plan.runtime_layout.project_context_dir) / "events.jsonl"
    ).read_text(encoding="utf-8")
    assert f'"event": "{EventType.DISPATCH_CONTEXT_PACK.value}"' in project_events
    assert f'"event": "{EventType.LEADER_COMMIT.value}"' in project_events
    assert f'"event": "{EventType.STAGE_CHANGED.value}"' in project_events


def test_same_second_task_updates_preserve_each_event_snapshot(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from manimind import runtime_store

    stamp = datetime(2026, 11, 30, tzinfo=timezone.utc)
    monkeypatch.setattr(runtime_store, 'datetime', SimpleNamespace(now=lambda _: stamp))
    plan = _demo_plan(tmp_path)
    task = plan.execution_tasks[0]
    paths = []
    for old_status, new_status in [('pending', 'in_progress'), ('in_progress', 'completed')]:
        task.status = TaskStatus(new_status)
        paths.append(persist_task_update(plan, 'same-second', {
            'success': True, 'task_id': task.id,
            'from_status': old_status, 'to_status': new_status,
            'reason': None, 'verification_nudge_needed': False,
        }))

    events = [json.loads(line) for line in (
        Path(plan.runtime_layout.session_context_root) / 'same-second' / 'events.jsonl'
    ).read_text(encoding='utf-8').splitlines()]
    updates = [event for event in events if event.get('action') == 'task_update']
    assert len(updates) == 2
    assert len({event['path'] for event in updates}) == 2
    for event, result in zip(updates, paths):
        assert event['path'] == result['task_update']
        snapshot = json.loads(Path(event['path']).read_text(encoding='utf-8'))
        assert snapshot['mutation']['to_status'] == event['to_status']
        recorded_task = next(item for item in snapshot['execution_tasks'] if item['id'] == task.id)
        assert recorded_task['status'] == event['to_status']
    latest = json.loads(Path(paths[-1]['task_update_latest']).read_text(encoding='utf-8'))
    assert latest['mutation']['to_status'] == 'completed'


def test_load_execution_task_snapshot_restores_status(tmp_path) -> None:
    plan = _demo_plan(tmp_path)
    persist_plan_snapshot(
        plan=plan,
        session_id="session-1",
        source_manifest="demo.json",
    )
    plan.execution_tasks[0].status = TaskStatus.COMPLETED
    persist_task_update(
        plan=plan,
        session_id="session-1",
        mutation={
            "success": True,
            "task_id": "ingest.sources",
            "from_status": "pending",
            "to_status": "completed",
            "reason": None,
            "verification_nudge_needed": False,
        },
    )

    fresh_plan = _demo_plan(tmp_path)
    restored = load_execution_task_snapshot(fresh_plan)

    assert restored is True
    status_by_id = {task.id: task.status for task in fresh_plan.execution_tasks}
    assert status_by_id["ingest.sources"] == TaskStatus.COMPLETED


def test_persist_task_update_syncs_state_and_project_plan(tmp_path) -> None:
    plan = _demo_plan(tmp_path)
    persist_plan_snapshot(
        plan=plan,
        session_id="session-1",
        source_manifest="demo.json",
    )
    plan.execution_tasks[0].status = TaskStatus.COMPLETED
    persist_task_update(
        plan=plan,
        session_id="session-1",
        mutation={
            "success": True,
            "task_id": "ingest.sources",
            "from_status": "pending",
            "to_status": "completed",
            "reason": None,
            "verification_nudge_needed": False,
        },
    )
    runtime = load_project_runtime(plan)
    assert runtime.state["current_stage"] == "summarize"
    assert runtime.project_plan is not None
    assert runtime.project_plan["current_stage"] == "summarize"


def test_derive_current_stage_from_task_statuses(tmp_path) -> None:
    plan = _demo_plan(tmp_path)
    assert derive_current_stage(plan) == PipelineStage.PRESTART

    task_by_id = {task.id: task for task in plan.execution_tasks}
    task_by_id["ingest.sources"].status = TaskStatus.COMPLETED
    assert derive_current_stage(plan) == PipelineStage.SUMMARIZE

    task_by_id["explore.references"].status = TaskStatus.COMPLETED
    assert derive_current_stage(plan) == PipelineStage.SUMMARIZE

    task_by_id["summarize.research"].status = TaskStatus.COMPLETED
    assert derive_current_stage(plan) == PipelineStage.PLAN

    task_by_id["plan.research_brief"].status = TaskStatus.COMPLETED
    assert derive_current_stage(plan) == PipelineStage.PLAN

    task_by_id["plan.storyboard"].status = TaskStatus.COMPLETED
    assert derive_current_stage(plan) == PipelineStage.DISPATCH

    for task_id in ["render.seg-1.html", "render.seg-1.manim", "render.seg-1.svg"]:
        task_by_id[task_id].status = TaskStatus.COMPLETED
    assert derive_current_stage(plan) == PipelineStage.REVIEW

    task_by_id["review.outputs"].status = TaskStatus.COMPLETED
    assert derive_current_stage(plan) == PipelineStage.POST_PRODUCE

    task_by_id["post_produce.outputs"].status = TaskStatus.COMPLETED
    assert derive_current_stage(plan) == PipelineStage.PACKAGE

    task_by_id["package.delivery"].status = TaskStatus.COMPLETED
    assert derive_current_stage(plan) == PipelineStage.DONE


def test_persist_agent_message_uses_structured_event_types(tmp_path) -> None:
    plan = _demo_plan(tmp_path)
    persist_plan_snapshot(
        plan=plan,
        session_id="session-1",
        source_manifest="demo.json",
    )

    persist_agent_message(
        plan=plan,
        session_id="session-1",
        event_type=EventType.WORKER_BLOCKER,
        role_id="manim_worker",
        stage=PipelineStage.DISPATCH,
        task_id="render.seg-1.manim",
        payload={"blocked_reason": "missing_formula_input"},
    )

    project_events = (
        Path(plan.runtime_layout.project_context_dir) / "events.jsonl"
    ).read_text(encoding="utf-8")
    assert f'"event": "{EventType.WORKER_BLOCKER.value}"' in project_events
    assert f'"event": "{EventType.STAGE_CHANGED.value}"' in project_events
    assert '"task_id": "render.seg-1.manim"' in project_events
    assert '"blocked_reason": "missing_formula_input"' in project_events

    runtime = load_project_runtime(plan)
    blocked_task = next(
        item for item in runtime.execution_tasks if item["id"] == "render.seg-1.manim"
    )
    assert blocked_task["blocked_reason"] == "missing_formula_input"
    assert blocked_task["blocked_at"] is not None
    assert runtime.state["current_stage"] == "blocked"


def test_worker_progress_updates_runtime_query_fields(tmp_path) -> None:
    plan = _demo_plan(tmp_path)
    persist_plan_snapshot(
        plan=plan,
        session_id="session-1",
        source_manifest="demo.json",
    )

    persist_agent_message(
        plan=plan,
        session_id="session-1",
        event_type=EventType.WORKER_PROGRESS,
        role_id="html_worker",
        stage=PipelineStage.DISPATCH,
        task_id="render.seg-1.html",
        payload={"progress_label": "first_render_pass"},
    )

    runtime = load_project_runtime(plan)
    task = next(item for item in runtime.execution_tasks if item["id"] == "render.seg-1.html")
    assert task["last_progress"] == "first_render_pass"
    assert task["last_progress_at"] is not None


def test_parallel_context_packets_and_trace_summary_keep_every_record(tmp_path,monkeypatch):
    import threading,time
    from datetime import datetime,timezone
    from types import SimpleNamespace
    from manimind import runtime_store
    from manimind.execution_control import bounded_map
    from manimind.trace_store import LLMTrace,persist_llm_trace,query_traces
    plan=_demo_plan(tmp_path)
    stamp=datetime.now(timezone.utc)
    monkeypatch.setattr(runtime_store,'datetime',SimpleNamespace(now=lambda _:stamp))
    packet=build_context_packet(plan,role_id='explorer',stage=PipelineStage.SUMMARIZE)
    write=runtime_store._write_json
    guard=threading.Lock()
    active=peak=0
    def checked_write(path,payload):
        nonlocal active,peak
        if path.name!='context-pack-latest.json':
            return write(path,payload)
        with guard:
            active+=1;peak=max(peak,active)
        try:
            time.sleep(.005)
            return write(path,payload)
        finally:
            with guard:active-=1
    monkeypatch.setattr(runtime_store,'_write_json',checked_write)
    def record(index):
        paths=persist_context_packet(plan,'parallel',{**packet,'index':index})
        persist_llm_trace(plan,'parallel',LLMTrace(trace_id=str(index),role_id='explorer',stage='summarize',
            task_id='explore.references',timestamp=stamp.isoformat(),input_context_keys=[],prompt_sections=[],
            model_route='offline',model_output_excerpt='',parsed_output_keys=[],schema_validation='pass',
            artifact_files=[],render_command=None,render_exit_code=None,duration_ms=0,token_usage=None,
            retry_count=0,failure_reason=None))
        return paths['context_packet']
    paths=bounded_map(record,range(12),max_workers=3)
    assert peak==1
    assert len(set(paths))==12
    assert [json.loads(Path(p).read_text(encoding='utf-8'))['context_packet']['index'] for p in paths]==list(range(12))
    summary=json.loads((Path(plan.runtime_layout.project_context_dir)/'trace-summary.json').read_text(encoding='utf-8'))
    assert summary['total_traces']==12 and summary['by_role']=={'explorer':12}
    assert len(query_traces(plan,'parallel'))==12
    events=Path(plan.runtime_layout.session_context_root)/'parallel/events.jsonl'
    assert len([json.loads(line) for line in events.read_text(encoding='utf-8').splitlines()])==12


@pytest.mark.parametrize('winerror',[5,32,33])
def test_atomic_json_retries_windows_sharing_errors_without_rewriting_or_truncating(tmp_path,monkeypatch,winerror):
    from manimind import artifact_store as store
    target=tmp_path/'project-plan.json'
    store.write_json(target,{'old':'完整旧快照'})
    before=target.read_bytes()
    replacement=store.os.replace
    attempts,sleeps=[],[]
    def replace(source,destination):
        attempts.append(Path(source))
        assert target.read_bytes()==before
        assert json.loads(Path(source).read_text(encoding='utf-8'))=={'new':'完整新快照'}
        if len(attempts)<=2:
            error=PermissionError('temporary Windows file sharing violation')
            error.winerror=winerror
            raise error
        replacement(source,destination)
    monkeypatch.setattr(store.os,'replace',replace)
    monkeypatch.setattr(store.time,'sleep',sleeps.append)
    store.write_json(target,{'new':'完整新快照'})
    assert len(attempts)==3 and len(set(attempts))==1 and sleeps==[.01,.025]
    assert json.loads(target.read_text(encoding='utf-8'))=={'new':'完整新快照'}
    assert not list(tmp_path.glob('.*.tmp'))


@pytest.mark.parametrize('winerror,attempts_expected',[(5,7),(None,1)])
def test_atomic_json_failed_replace_keeps_old_file_and_reclaims_its_temporary_file(tmp_path,monkeypatch,winerror,attempts_expected):
    from manimind import artifact_store as store
    target=tmp_path/'snapshot.json'
    store.write_json(target,{'old':'must survive'})
    before=target.read_bytes()
    error=PermissionError('persistent access failure')
    if winerror is not None:error.winerror=winerror
    attempts=[]
    def fail(*args):
        attempts.append(1)
        raise error
    monkeypatch.setattr(store.os,'replace',fail)
    monkeypatch.setattr(store.time,'sleep',lambda _:None)
    with pytest.raises(PermissionError) as caught:
        store.write_json(target,{'new':'not committed'})
    assert caught.value is error and len(attempts)==attempts_expected
    assert target.read_bytes()==before and not list(tmp_path.glob('.*.tmp'))


@pytest.mark.skipif(__import__('os').name!='nt',reason='actual Windows sharing violation')
def test_atomic_json_recovers_after_actual_windows_reader_releases_file(tmp_path,monkeypatch):
    import ctypes
    from ctypes import wintypes
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from manimind import artifact_store as store
    target=tmp_path/'project-plan.json'
    store.write_json(target,{'old':'保留旧文件'})
    kernel=ctypes.WinDLL('kernel32',use_last_error=True)
    kernel.CreateFileW.argtypes=[wintypes.LPCWSTR,wintypes.DWORD,wintypes.DWORD,ctypes.c_void_p,
                                wintypes.DWORD,wintypes.DWORD,wintypes.HANDLE]
    kernel.CreateFileW.restype=wintypes.HANDLE
    kernel.CloseHandle.argtypes=[wintypes.HANDLE]
    handle=kernel.CreateFileW(str(target),0x80000000,3,None,3,0x80,None)
    assert handle!=wintypes.HANDLE(-1).value,ctypes.get_last_error()
    blocked=Event()
    replacement=store.os.replace
    observed=[]
    def replace(*args):
        try:return replacement(*args)
        except OSError as exc:
            observed.append(exc.winerror)
            blocked.set()
            raise
    monkeypatch.setattr(store.os,'replace',replace)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future=pool.submit(store.write_json,target,{'new':'更新完成','text':'字'*40000})
        try:
            assert blocked.wait(2)
            assert json.loads(target.read_text(encoding='utf-8'))=={'old':'保留旧文件'}
        finally:
            kernel.CloseHandle(handle)
        future.result(timeout=3)
    assert observed and set(observed)<={5,32,33}
    assert json.loads(target.read_text(encoding='utf-8'))['new']=='更新完成'
    assert not list(tmp_path.glob('.*.tmp'))
