from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import threading
from types import SimpleNamespace

import pytest

from manimind import performance as perf
from test_execution_control import plan


@pytest.fixture
def host(tmp_path,monkeypatch):
    hardware={'cpu_count':8,'memory_total_bytes':16*1024**3,'memory_available_bytes':8*1024**3,
              'machine':'fixture','processor':'fixture'}
    monkeypatch.setattr(perf,'available_resources',lambda:dict(hardware))
    monkeypatch.setattr(perf,'renderer_identity',lambda:'renderer-fixture')
    monkeypatch.setenv('MANIMIND_PERFORMANCE_PROFILE',str(tmp_path/'performance.json'))
    for key in ('MANIMIND_RENDER_MAX_WORKERS','MANIMIND_DISPATCH_MAX_WORKERS','MANIMIND_RENDER_THREADS',
                'MANIMIND_RENDER_WORKER_MEMORY_MB','MANIMIND_TTS_CPU_THREADS','MANIMIND_ASR_CPU_THREADS'):
        monkeypatch.delenv(key,raising=False)
    return hardware


def test_allocation_uses_observed_memory_and_host_changes(host):
    assert perf.render_allocation(20)['workers']==1
    host['cpu_count']=64
    assert perf.render_allocation(20)['workers']==1
    data={'version':1,'hardware':perf._identity(host),'renderer_identity':'renderer-fixture',
          'render':{'capacity':12,'peak_memory_bytes':4*1024**3}}
    perf.profile_path().write_text(json.dumps(data),encoding='utf-8')
    assert perf.render_allocation(20)['workers']==1
    host['cpu_count']=2
    assert not perf.load_profile()
    assert perf.render_allocation(20)['workers']<=2


def test_model_agents_do_not_hold_render_slots_and_threads_fit_host(host,monkeypatch):
    monkeypatch.setenv('MANIMIND_RENDER_MAX_WORKERS','2')
    scheduler=perf.RenderScheduler(4)
    assert scheduler.agent_workers==4
    ready=threading.Barrier(4,timeout=3)
    entered=threading.Event();release=threading.Event()
    lock=threading.Lock();active=0;peak=0;thread_budget=0
    def job(index):
        nonlocal active,peak,thread_budget
        ready.wait()
        with scheduler.slot('html',str(index)) as threads:
            with lock:
                active+=1;thread_budget+=threads;peak=max(peak,active)
                assert thread_budget<=host['cpu_count']
                if active==2:entered.set()
            assert release.wait(3)
            with lock:active-=1;thread_budget-=threads
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures=[pool.submit(job,index) for index in range(4)]
        assert entered.wait(3)
        release.set()
        for future in futures:future.result()
    assert peak==2 and not scheduler.active and not scheduler.waiting


def test_ready_long_path_gets_priority_without_preempting_active_work(host,monkeypatch):
    monkeypatch.setenv('MANIMIND_RENDER_MAX_WORKERS','1')
    scheduler=perf.RenderScheduler(3)
    started=threading.Event();release=threading.Event();order=[]
    def first():
        with scheduler.slot('html','current'):
            started.set();assert release.wait(3)
            order.append('current')
    def queued(name,priority):
        with scheduler.slot('html',name,priority=priority):order.append(name)
    with ThreadPoolExecutor(max_workers=3) as pool:
        current=pool.submit(first);assert started.wait(3)
        short=pool.submit(queued,'short',1);long=pool.submit(queued,'long',10)
        for _ in range(100):
            with scheduler.condition:
                if len(scheduler.waiting)==2:break
                scheduler.condition.wait(.01)
        assert len(scheduler.waiting)==2
        release.set()
        for future in (current,short,long):future.result()
    assert order==['current','long','short']


def test_explicit_memory_budget_waits_for_actual_free_memory(host,monkeypatch):
    monkeypatch.setenv('MANIMIND_RENDER_WORKER_MEMORY_MB','1024')
    host['memory_available_bytes']=512*1024**2
    scheduler=perf.RenderScheduler(2)
    entered=threading.Event()
    def job():
        with scheduler.slot('html','heavy-scene'):
            entered.set()
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending=pool.submit(job)
        try:
            assert not entered.wait(.05)
            with scheduler.condition:
                assert len(scheduler.waiting)==1 and not scheduler.active
        finally:
            host['memory_available_bytes']=2*1024**3
            with scheduler.condition:scheduler.condition.notify_all()
        pending.result(timeout=3)
    assert entered.is_set() and not scheduler.waiting


def test_observed_renderer_metrics_are_separate_from_production_state(host,tmp_path):
    scheduler=perf.RenderScheduler(6,log_path=tmp_path/'session-performance.jsonl')
    result=SimpleNamespace(returncode=0,metrics={'elapsed_seconds':2,'peak_memory_bytes':512*1024**2})
    scheduler.observe(result,kind='html',frames=60)
    scheduler.observe(result,kind='html',frames=60)
    data=json.loads(perf.profile_path().read_text(encoding='utf-8'))
    assert data['render']['peak_memory_bytes']==512*1024**2
    assert len(data['render']['measurements'])==2 and 'capacity' not in data['render']
    # Measured hints cannot silently raise the default local concurrency.
    assert scheduler.allocation['workers']==1
    assert scheduler.allocation['memory_per_worker_bytes'] is None
    assert not list(tmp_path.rglob('production-state.sqlite3'))


@pytest.mark.parametrize('value',['0','-1','invalid'])
def test_invalid_thread_settings_stop_before_inference(host,monkeypatch,value):
    monkeypatch.setenv('MANIMIND_TTS_CPU_THREADS',value)
    with pytest.raises(ValueError,match='invalid_performance_setting'):
        perf.speech_threads('TTS')


def test_preparation_reuses_only_matching_hardware_model_and_torch(host,tmp_path,monkeypatch):
    model=tmp_path/'model';model.mkdir()
    (model/'config.json').write_text(json.dumps({'text_config':{'hidden_size':8}}),encoding='utf-8')
    calls=[]
    def benchmark(*args):
        calls.append(args)
        return [{'threads':2,'linear_seconds':1,'eager_seconds':2,'sdpa_seconds':1},
                {'threads':8,'linear_seconds':3,'eager_seconds':4,'sdpa_seconds':3}]
    monkeypatch.setattr(perf,'benchmark_cpu',benchmark)
    monkeypatch.setattr('importlib.metadata.version',lambda _:'fixture')
    output=perf.profile_path()
    first=perf.prepare_performance(model,output)
    assert first['tts_threads']==2 and first['text_attention']=='sdpa' and not first['inference_executed']
    assert perf.prepare_performance(model,output)==first and len(calls)==1
    host['cpu_count']=4
    perf.prepare_performance(model,output)
    assert len(calls)==2


@pytest.mark.parametrize('error',[RuntimeError('tool failed'),KeyboardInterrupt()])
def test_render_resources_are_returned_when_a_tool_fails_or_is_interrupted(host,error):
    scheduler=perf.RenderScheduler(2)
    with pytest.raises(type(error)):
        with scheduler.slot('html','failed-tool'):
            assert len(scheduler.active)==1
            raise error
    assert not scheduler.active and not scheduler.waiting
    with scheduler.slot('manim','next-tool') as threads:
        assert threads>0 and len(scheduler.active)==1
    assert not scheduler.active


def test_resource_discovery_failure_does_not_leave_a_ticket_blocking_the_queue(host,monkeypatch):
    scheduler=perf.RenderScheduler(2)
    available=perf.available_resources
    def fail():raise RuntimeError('resource probe failed')
    monkeypatch.setattr(perf,'available_resources',fail)
    with pytest.raises(RuntimeError,match='resource probe failed'):
        with scheduler.slot('html','failed-admission'):
            pytest.fail('resource admission must fail before running the tool')
    assert not scheduler.waiting and not scheduler.active
    monkeypatch.setattr(perf,'available_resources',available)
    with scheduler.slot('html','next-tool'):
        assert len(scheduler.active)==1


def test_process_measurements_bind_queue_process_and_work(host, plan):
    import sys
    from manimind.execution_control import current_task, request_task, run_logged_process
    scheduler = perf.RenderScheduler(1)
    with request_task(plan, 'measure', task_id='render.s2.html', stage='dispatch',
                      profile='html', target='s2', dependencies='frozen', recipe='render'):
        current_task().update(agent_work_id='work', invocation_id='invocation')
        with perf.render_measurement(tool_call_id='call', render_job_id='job', source_sha256='sha', render_key='key'):
            with scheduler.slot('html', 'render.s2.html', phase='preflight'):
                result = run_logged_process([sys.executable, '-c', 'print("measured")'])
    path = Path(plan.runtime_layout.session_context_root) / 'measure' / 'render-events.jsonl'
    rows = [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()]
    assert [row['event'] for row in rows] == ['render_enqueued', 'render_admitted',
                                             'process_started', 'process_finished', 'slot_finished']
    assert all(row['work_id']=='work' and row['invocation_id']=='invocation' and row['tool_call_id']=='call'
               and row['render_job_id']=='job' and row['source_sha256']=='sha' and row['render_key']=='key' for row in rows)
    assert [row['monotonic_ns'] for row in rows] == sorted(row['monotonic_ns'] for row in rows)
    assert rows[1]['queue_seconds'] >= 0 and result.metrics['process_seconds'] > 0
    assert rows[2]['phase']=='preflight' and rows[2]['threads']==2 and result.returncode==0


def test_configuration_is_frozen_after_observation_and_environment_change(host, monkeypatch):
    scheduler = perf.RenderScheduler(8)
    original = dict(scheduler.allocation)
    monkeypatch.setenv('MANIMIND_RENDER_MAX_WORKERS','3')
    monkeypatch.setenv('MANIMIND_RENDER_THREADS','1')
    with scheduler.slot('html','first') as threads:
        assert threads==8
        scheduler.observe(SimpleNamespace(returncode=0, metrics={'elapsed_seconds':1,'peak_memory_bytes':1024}), kind='html', frames=30)
    assert scheduler.allocation==original
    with scheduler.slot('html','second') as threads:
        assert threads==8
    assert perf.RenderScheduler(8).allocation['workers']==3


def test_preflight_priority_has_a_bounded_burst_and_smaller_budget(host):
    scheduler = perf.RenderScheduler(5)
    ready, release = threading.Event(), threading.Event()
    order = []
    def first():
        with scheduler.slot('html','current'):
            ready.set()
            assert release.wait(3)
    def queued(name, phase):
        with scheduler.slot('html', name, phase=phase, priority=99 if phase=='render' else 0) as threads:
            order.append(name)
            assert threads==(2 if phase=='preflight' else 8)
    with ThreadPoolExecutor(max_workers=5) as pool:
        current = pool.submit(first)
        assert ready.wait(3)
        futures = [pool.submit(queued, name, phase) for name,phase in
                   [('p1','preflight'),('p2','preflight'),('p3','preflight'),('long','render')]]
        for _ in range(100):
            with scheduler.condition:
                if len(scheduler.waiting)==4:
                    break
                scheduler.condition.wait(.01)
        assert len(scheduler.waiting)==4
        release.set()
        for future in [current,*futures]:
            future.result()
    assert order[2]=='long' and set(order[:2]+order[3:])=={'p1','p2','p3'}


@pytest.mark.parametrize('key,reason',[('source','source_changed'),('assets','assets_or_fonts_changed'),
    ('parameters','render_parameters_changed'),('implementation','render_implementation_changed'),('qa_rules','qa_rules_changed')])
def test_cache_diagnostics_explain_dependency_and_artifact_misses(tmp_path,key,reason):
    dependencies = {name:'old' for name in ('source','assets','parameters','implementation','qa_rules')}
    first = perf.cache_observation(tmp_path,dependencies,layer='render',hit=False)
    assert first['miss_reason']=='first_generation'
    hit = perf.cache_observation(tmp_path,dependencies,layer='render',hit=True,artifact_sha256='video-sha')
    assert hit['hit'] and hit['miss_reason'] is None and hit['reused_artifact_sha256']=='video-sha'
    missing = perf.cache_observation(tmp_path,dependencies,layer='render',hit=False)
    assert missing['miss_reason']=='cache_artifact_missing_or_changed'
    changed = perf.cache_observation(tmp_path,{**dependencies,key:'new'},layer='render',hit=False)
    assert changed['miss_reasons']==[reason] and not changed['hit']
