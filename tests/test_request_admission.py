"""Actual SQLite/process contention, cancellation and provider rejection boundaries."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
import time

import pytest

from test_execution_control import plan, scope
from test_request_reconciliation import decision, reconcile, unknown
from manimind import execution_control as control
from manimind import request_admission as admission
from manimind.llm_client import LLMRequestError, _http_failure, _post_json


def policy(monkeypatch, tmp_path, **values):
    path = tmp_path/'capacity.sqlite3'
    monkeypatch.setenv('MANIMIND_REQUEST_ADMISSION_PATH',str(path))
    path.with_suffix('.json').write_text(json.dumps(values),encoding='utf-8')
    return path


def project(tmp_path, name='project'):
    root = tmp_path/name
    root.mkdir(parents=True)
    with sqlite3.connect(root/'request-ledger.sqlite3') as db:
        db.execute('CREATE TABLE attempts(id INTEGER PRIMARY KEY,status TEXT,metadata TEXT,usage TEXT)')
        db.execute('INSERT INTO attempts VALUES (1,?,?,?)',('sent','{}','{}'))
    return {'root':root}


def acquire(scope, attempt_id=1, *, unit='exec', endpoint='fixture://route/model', bound=100):
    return admission.acquire(scope,attempt_id,endpoint=endpoint,route='worker',model='fixture',
                             observation_level=unit,token_bound=bound)


@pytest.mark.parametrize('unit,metric',[('exec','exec_calls'),('transport','transport_attempts')])
def test_queue_timeout_returns_send_allowance_before_the_only_real_send(plan,tmp_path,monkeypatch,unit,metric):
    from manimind.shot_budget import summary
    shared = policy(monkeypatch,tmp_path,max_total_in_flight=1,max_wait_seconds=.01)
    held = acquire(project(tmp_path,'held'))
    root = Path(plan.runtime_layout.project_context_dir)
    root.mkdir(parents=True,exist_ok=True)
    (root/'execution-policy.json').write_text(json.dumps({'max_sends_per_operation':1,
        'shot_budget':{'default':{'max_'+metric:1,'max_outer_calls':2}}}),encoding='utf-8')
    def invoke(send):
        with scope(plan):
            control.current_task()['agent_work_id'] = 'queue-test'
            return control.execute_request(payload={'model':'one'},route='worker',endpoint='fixture://route',
                observation_level=unit,send=send)
    with pytest.raises(control.RequestBlocked,match='wait_timeout'):
        invoke(lambda:pytest.fail('queued operation must not send'))
    counts = summary(root,'s1')['counts']
    assert counts[metric]==0 and counts['outer_calls']==1
    ledger = control.ledger_summary(root)
    work = control.work_request_summary(root, 'queue-test')
    assert ledger['observations']['attempts'] == len(work['attempt_ids']) == 1
    assert ledger['sends'] == work['sends'] == ledger['pending_settlement_attempts'] == 0
    assert ledger['unknown_usage_attempts'] == work['unknown_usage_attempts'] == 0
    assert ledger['unknown_cost_attempts'] == work['unknown_cost_attempts'] == 0
    assert ledger['observations']['unknown_usage_attempts'] == 0
    assert ledger['reserved_unknown'] == {}
    assert work['missing_timing_attempts'] == 0
    with sqlite3.connect(root/'request-ledger.sqlite3') as db:
        assert db.execute('SELECT sends FROM operations').fetchone()[0]==0
    admission.finish(held,status='succeeded')
    assert invoke(lambda:{'usage':{'input_tokens':1,'output_tokens':1}})['_control']['new_sends']==1
    counts = summary(root,'s1')['counts']
    assert counts[metric]==1 and counts['outer_calls']==2


def test_character_usage_is_known_without_inventing_tokens(plan):
    from manimind.shot_budget import summary
    root = Path(plan.runtime_layout.project_context_dir)
    with scope(plan):
        control.execute_request(payload={'model':'speech'}, route='speech', endpoint='fixture://speech',
                                send=lambda:{'usage':{'input_characters':12}})
    ledger = control.ledger_summary(root)
    assert ledger['token_usage']['input_characters'] == 12
    for record in (ledger, ledger['observations'], summary(root, 's1')):
        assert record['unknown_usage_attempts'] == 0
        assert 'input_tokens' not in record['token_usage']


@pytest.mark.parametrize('usage', ['bad', {'prompt_tokens':10,'completion_tokens':2,'prompt_tokens_details':'bad'}])
def test_malformed_usage_keeps_response_and_releases_slot(plan, tmp_path, monkeypatch, usage):
    shared = policy(monkeypatch, tmp_path, max_total_in_flight=1)
    def invoke(send):
        with scope(plan):
            return control.execute_request(payload={'model':'one'}, route='worker', endpoint='fixture://route',
                                           observation_level='transport', send=send)
    result = invoke(lambda:{'content':'answer','usage':usage})
    assert result['content'] == 'answer' and result['_control']['usage']['valid'] is False
    assert not control.pending_requests(plan)
    assert admission.status(shared)['leases'][0]['state'] == 'released'
    assert invoke(lambda:pytest.fail('must reuse the answer'))['_control']['cache_hit']
    report = control.ledger_summary(Path(plan.runtime_layout.project_context_dir))
    assert report['sends'] == report['unknown_usage_attempts'] == 1
    assert report['token_usage'] == {}

def test_transport_retry_spends_two_network_attempts_but_one_outer_call(plan,tmp_path,monkeypatch):
    from manimind.shot_budget import summary
    policy(monkeypatch,tmp_path,retry_backoff_seconds=0)
    root = Path(plan.runtime_layout.project_context_dir)
    root.mkdir(parents=True,exist_ok=True)
    (root/'execution-policy.json').write_text(json.dumps({'shot_budget':{
        'default':{'max_outer_calls':1,'max_transport_attempts':2}}}),encoding='utf-8')
    calls=[]
    def send():
        calls.append(1)
        if len(calls)==1:
            raise LLMRequestError('rate limited',rejected=True,retryable=True)
        return {'usage':{'input_tokens':1,'output_tokens':1}}
    with scope(plan):
        control.execute_request(payload={'model':'one'},route='worker',endpoint='fixture://route',
                                observation_level='transport',send=send)
    counts=summary(root,'s1')['counts']
    assert len(calls)==counts['transport_attempts']==2
    assert counts['outer_calls']==1


def test_default_store_is_app_owned_and_read_only_status_does_not_create(tmp_path, monkeypatch):
    monkeypatch.delenv('MANIMIND_REQUEST_ADMISSION_PATH')
    monkeypatch.setenv('LOCALAPPDATA',str(tmp_path))
    result = admission.settings('https://fixture','worker','one','exec')
    assert result['path']==tmp_path/'ManiMind/request-admission.sqlite3'
    assert result['max_total_in_flight']==3
    assert admission.status(result['path'])=={'scopes':[],'leases':[]}
    assert not result['path'].exists()


def test_explicit_disable_keeps_legacy_execution_available(plan, tmp_path, monkeypatch):
    path = policy(monkeypatch,tmp_path,enabled=False)
    with scope(plan):
        response = control.execute_request(payload={'model':'one'},route='worker',endpoint='fixture://route',
            send=lambda:{'usage':{'input_tokens':2,'output_tokens':1}},observation_level='exec')
    assert response['_control']['shared_admission_state']=='disabled'
    assert not path.exists()


@pytest.mark.parametrize('token_limit,expected_peak',[(None,2),(500,1)])
def test_true_processes_and_projects_share_total_capacity_across_units(tmp_path, monkeypatch,token_limit,expected_peak):
    monkeypatch.setenv('MANIMIND_PROGRESS_LOG','0')
    shared = policy(monkeypatch,tmp_path,max_total_in_flight=2,max_in_flight=6,max_wait_seconds=5,
                    tokens_per_minute=token_limit,account_scope='shared-account',
                    gateway_scope='shared-gateway',model_group='shared-models')
    script = tmp_path/'contend.py'
    script.write_text('''
import json,pathlib,sys,time
from types import SimpleNamespace
from manimind.execution_control import request_task,execute_request
root=pathlib.Path(sys.argv[1]); root.mkdir()
(root/'execution-policy.json').write_text(json.dumps({'profiles':{'research':{'output_tokens':10}}}))
plan=SimpleNamespace(project_id=root.name,production_context=None,runtime_layout=SimpleNamespace(project_context_dir=str(root),session_context_root=str(root/'sessions')))
gate=pathlib.Path(sys.argv[2]); root.with_suffix('.ready').touch()
while not gate.exists(): time.sleep(.01)
record={}
def send():
 record['start']=time.monotonic(); time.sleep(.15); record['end']=time.monotonic()
 return {'usage':{'input_tokens':2,'output_tokens':1}}
with request_task(plan,'fixture',task_id='facts',stage='summarize',profile='research',dependencies='fixed'):
 response=execute_request(payload={'model':'fixture','max_tokens':10},route='worker',endpoint='fixture://route/'+sys.argv[3],observation_level=sys.argv[4],send=send)
record['unit']=response['_control']['shared_admission']['unit']
print(json.dumps(record))
''',encoding='utf-8')
    gate = tmp_path/'go'
    children = [subprocess.Popen([sys.executable,str(script),str(tmp_path/f'project-{i}'),str(gate),
                str(i%2),'exec' if i%2 else 'transport'],stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
                for i in range(6)]
    try:
        deadline = time.monotonic()+20
        while len(list(tmp_path.glob('*.ready')))<6 and time.monotonic()<deadline:
            time.sleep(.02)
        assert len(list(tmp_path.glob('*.ready')))==6
        gate.touch()
        records = []
        for child in children:
            out,err = child.communicate(timeout=15)
            assert child.returncode==0,err
            records.append(json.loads(out))
        changes = sorted([(r['start'],1) for r in records]+[(r['end'],-1) for r in records])
        active,peak = 0,0
        for _,delta in changes:
            active += delta
            peak = max(peak,active)
        assert peak==expected_peak
        state = admission.status(shared)
        assert len(state['leases'])==6
        assert {r['unit'] for r in state['leases']}=={'exec','transport'}
        assert all(r['state']=='released' for r in state['leases'])
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
            child.wait()


def test_wait_holds_no_project_transaction_and_stop_cancels_without_slot(plan,tmp_path,monkeypatch):
    shared = policy(monkeypatch,tmp_path,max_total_in_flight=1,max_in_flight=1,max_wait_seconds=3)
    first = acquire(project(tmp_path,'first'))
    admission.mark_started(first)
    waiting = threading.Event()
    original_acquire = admission.acquire
    def observe_queue(*args, **kwargs):
        original_queued = kwargs['on_queued']
        def queued(reference):
            original_queued(reference)
            waiting.set()
        return original_acquire(*args, **{**kwargs, 'on_queued':queued})
    monkeypatch.setattr(admission, 'acquire', observe_queue)
    calls = []
    def second():
        with scope(plan):
            return control.execute_request(payload={'model':'one'},route='worker',endpoint='fixture://second',
                    send=lambda:calls.append(1),observation_level='exec')
    root = Path(plan.runtime_layout.project_context_dir)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(second)
        assert waiting.wait(3), 'request did not reach the shared admission queue'
        with sqlite3.connect(root/'request-ledger.sqlite3',timeout=.1) as db:
            db.execute('BEGIN IMMEDIATE')
            db.rollback()
        (root/'stop-requested').touch()
        with pytest.raises(control.RequestBlocked,match='execution_stop_requested'):
            future.result(timeout=3)
    assert not calls
    with sqlite3.connect(root/'request-ledger.sqlite3') as db:
        status,metadata,reservation = db.execute('SELECT status,metadata,reservation FROM attempts').fetchone()
    assert status=='not_executed' and json.loads(metadata)['new_sends']==0
    assert reservation==0 and json.loads(metadata)['reservation_released'] is True
    assert json.loads(metadata)['shared_admission_candidate']['path']==str(shared)
    assert len(admission.status(shared)['leases'])==1
    admission.finish(first,status='succeeded')


def test_process_death_and_old_lease_never_free_unknown_capacity(tmp_path,monkeypatch):
    shared = policy(monkeypatch,tmp_path,max_total_in_flight=1,max_in_flight=1,max_wait_seconds=.2)
    script = tmp_path/'die.py'
    script.write_text('''
import json,os,pathlib,sqlite3,sys
from manimind import request_admission as a
root=pathlib.Path(sys.argv[1]); root.mkdir()
with sqlite3.connect(root/'request-ledger.sqlite3') as db:
 db.execute('CREATE TABLE attempts(id INTEGER PRIMARY KEY,status TEXT,metadata TEXT,usage TEXT)')
 db.execute("INSERT INTO attempts VALUES (1,'sent','{}','{}')")
lease=a.acquire({'root':root},1,endpoint='fixture://route/model',route='worker',model='fixture',observation_level='exec',token_bound=100)
a.mark_started(lease); os._exit(71)
''',encoding='utf-8')
    child = subprocess.run([sys.executable,str(script),str(tmp_path/'dead')],capture_output=True,text=True,timeout=15)
    assert child.returncode==71,child.stderr
    with sqlite3.connect(shared) as db:
        db.execute('UPDATE leases SET admitted_at=0,started_at=0')
    with pytest.raises(control.RequestBlocked,match='shared_capacity_unresolved') as caught:
        acquire(project(tmp_path,'next'))
    state = admission.status(shared)
    assert state['leases'][0]['state']=='unknown'
    assert caught.value.metadata['blocking_lease_ids']==[state['leases'][0]['id']]


def test_retry_authorization_retains_capacity_until_separate_operator_release(plan,tmp_path,monkeypatch):
    shared = policy(monkeypatch,tmp_path,max_total_in_flight=1,max_in_flight=1,max_wait_seconds=.2)
    pending = unknown(plan)
    reconcile(plan,decision(pending,'retry_authorized',accept_duplicate_cost=True))
    ledger = Path(plan.runtime_layout.project_context_dir)/'request-ledger.sqlite3'
    with sqlite3.connect(ledger) as db:
        original_ref = json.loads(db.execute('SELECT metadata FROM attempts').fetchone()[0])['reconciliation']
    assert admission.status(shared)['leases'][0]['state']=='unknown'
    with pytest.raises(control.RequestBlocked,match='shared_capacity_unresolved'):
        acquire(project(tmp_path,'other'))
    record = reconcile(plan,decision(pending,'release_capacity',accept_duplicate_cost=True))
    assert record['result_status']=='retry_authorized'
    assert record['result_cost'] is None
    assert admission.status(shared)['leases'][0]['state']=='released_unknown'
    with sqlite3.connect(ledger) as db:
        metadata = json.loads(db.execute('SELECT metadata FROM attempts WHERE id=1').fetchone()[0])
    assert metadata['reconciliation']==original_ref and metadata['capacity_reconciliation']
    lease = acquire(project(tmp_path,'after-release'))
    admission.finish(lease,status='cancelled',sent=False)


@contextmanager
def server(replies):
    calls = []
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get('Content-Length','0')))
            index = min(len(calls),len(replies)-1)
            calls.append(time.monotonic())
            status,body,headers = replies[index]
            encoded = json.dumps(body).encode()
            self.send_response(status)
            self.send_header('Content-Length',str(len(encoded)))
            for key,value in headers.items(): self.send_header(key,value)
            self.end_headers(); self.wfile.write(encoded)
        def log_message(self,*args): pass
    http = ThreadingHTTPServer(('127.0.0.1',0),Handler)
    thread = threading.Thread(target=http.serve_forever,kwargs={'poll_interval':.01},daemon=True)
    thread.start()
    try:
        yield f'http://127.0.0.1:{http.server_port}/model',calls
    finally:
        http.shutdown();thread.join();http.server_close()


def test_retry_after_is_enforced_by_shared_scope_with_real_http(plan,tmp_path,monkeypatch):
    shared = policy(monkeypatch,tmp_path,retry_backoff_seconds=0)
    with server([(429,{'error':{'code':'rate_limit_exceeded'}},{'Retry-After':'.2'}),
                 (200,{'usage':{'prompt_tokens':3,'completion_tokens':1}}, {})]) as (endpoint,calls):
        with scope(plan):
            response = _post_json(url=endpoint,api_key='fixture-only',payload={'model':'one'},timeout_seconds=2)
    assert len(calls)==2 and calls[1]-calls[0]>=.19
    assert response['_control']['admission_wait_seconds']>=.15
    assert [r['state'] for r in admission.status(shared)['leases']]==['released','released']


def test_hard_quota_429_blocks_route_without_retry_and_reset_is_explicit(plan,tmp_path,monkeypatch):
    shared = policy(monkeypatch,tmp_path)
    with server([(429,{'error':{'code':'insufficient_quota'}},{'Retry-After':'0'}),
                 (200,{'usage':{'prompt_tokens':3,'completion_tokens':1}}, {})]) as (endpoint,calls):
        with scope(plan):
            with pytest.raises(LLMRequestError) as caught:
                _post_json(url=endpoint,api_key='fixture-only',payload={'model':'one'},timeout_seconds=2)
        assert not caught.value.retryable and caught.value.metadata['provider_error_kind']=='quota'
        with scope(plan,dep='new-input'):
            with pytest.raises(control.RequestBlocked,match='shared_route_blocked:quota'):
                _post_json(url=endpoint,api_key='fixture-only',payload={'model':'one','prompt':'new'},timeout_seconds=2)
        assert len(calls)==1
        state = admission.status(shared)
        reset = subprocess.run([sys.executable,'-m','manimind.main','request-admission-reset',
                state['scopes'][0]['id'],'--store',str(shared),'--evidence','Provider balance replenished.'],
                capture_output=True,text=True,timeout=15)
        assert reset.returncode==0,reset.stderr
        assert json.loads(reset.stdout)['scopes'][0]['blocked_reason'] is None
        with scope(plan,dep='after-reset'):
            _post_json(url=endpoint,api_key='fixture-only',payload={'model':'one'},timeout_seconds=2)
        assert len(calls)==2


@pytest.mark.parametrize('code,kind,retryable',[(400,'protocol',False),(503,'overload',True),(401,'authentication',False)])
def test_provider_failure_kind_distinguishes_protocol_capacity_and_auth(code,kind,retryable):
    body = {'error':{'code':'model_overloaded' if code==503 else 'invalid_request'}}
    result = _http_failure(code,{},json.dumps(body))
    assert result['provider_error_kind']==kind
    assert (result['provider_error_kind'] in {'rate_limit','overload'})==retryable


def test_request_and_token_rates_are_enforced_without_unbounded_cli_claims(plan,tmp_path,monkeypatch):
    shared = policy(monkeypatch,tmp_path,requests_per_minute=1,max_wait_seconds=.1)
    with scope(plan):
        control.execute_request(payload={'model':'one'},route='worker',endpoint='fixture://rate',
            send=lambda:{'usage':{'input_tokens':3,'output_tokens':1}},observation_level='exec')
    with scope(plan,dep='next'):
        with pytest.raises(control.RequestBlocked,match='shared_admission_wait_timeout'):
            control.execute_request(payload={'model':'one'},route='worker',endpoint='fixture://rate',
                send=lambda:pytest.fail('rate cap must stop send'),observation_level='exec')
    assert len(admission.status(shared)['leases'])==1
    shared.with_suffix('.json').write_text(json.dumps({'tokens_per_minute':1000}),encoding='utf-8')
    with scope(plan,dep='unbounded'):
        with pytest.raises(control.RequestBlocked,match='shared_token_rate_requires_bounded_request'):
            control.execute_request(payload={'model':'one'},route='worker',endpoint='fixture://tokens',
                send=lambda:pytest.fail('unbounded CLI output cannot claim a token upper bound'),observation_level='exec')


def test_known_project_result_repairs_crash_before_shared_release(tmp_path,monkeypatch):
    shared = policy(monkeypatch,tmp_path,max_total_in_flight=1,max_in_flight=1)
    original = project(tmp_path,'original')
    old = acquire(original)
    admission.mark_started(old)
    with sqlite3.connect(original['root']/'request-ledger.sqlite3') as db:
        db.execute("UPDATE attempts SET status='succeeded',usage=?",(json.dumps({'input_tokens':5,'output_tokens':2}),))
    new = acquire(project(tmp_path,'next'))
    records = admission.status(shared)['leases']
    assert records[0]['state']=='released' and records[0]['actual_tokens']==7
    admission.finish(new,status='cancelled',sent=False)


def test_queued_reference_can_release_crash_between_grant_and_result_binding(tmp_path,monkeypatch):
    shared = policy(monkeypatch,tmp_path,max_total_in_flight=1,max_in_flight=1)
    owner = project(tmp_path,'owner')
    observed = []
    lease = admission.acquire(owner,1,endpoint='fixture://route/model',route='worker',model='fixture',
        observation_level='exec',token_bound=100,on_queued=observed.append)
    assert observed[0]['lease_id']==lease['lease_id']
    admission.reconcile_capacity({'shared_admission_candidate':observed[0]},'release_capacity',release=True)
    assert admission.status(shared)['leases'][0]['state']=='released_unknown'


def test_shared_sqlite_contention_respects_wait_deadline(tmp_path,monkeypatch):
    shared = policy(monkeypatch,tmp_path,max_wait_seconds=.12)
    owner = project(tmp_path,'owner')
    initial = acquire(owner)
    admission.finish(initial,status='cancelled',sent=False)
    with sqlite3.connect(shared,isolation_level=None) as holder:
        holder.execute('BEGIN IMMEDIATE')
        started = time.monotonic()
        with pytest.raises(control.RequestBlocked,match='shared_admission_wait_timeout'):
            acquire(project(tmp_path,'waiting'))
        elapsed = time.monotonic()-started
        holder.rollback()
    assert elapsed<.5


def test_status_cli_does_not_create_application_store(tmp_path):
    path = tmp_path/'missing.sqlite3'
    result = subprocess.run([sys.executable,'-m','manimind.main','request-admission-status','--store',str(path)],
                            capture_output=True,text=True,timeout=15)
    assert result.returncode==0,result.stderr
    assert json.loads(result.stdout)=={'scopes':[],'leases':[]}
    assert not path.exists()


def test_enabling_token_cap_does_not_treat_older_unknown_usage_as_zero(tmp_path,monkeypatch):
    shared = policy(monkeypatch,tmp_path,max_total_in_flight=2)
    original = acquire(project(tmp_path,'original'),bound=None)
    admission.mark_started(original)
    admission.finish(original,status='unknown')
    shared.with_suffix('.json').write_text(json.dumps({'tokens_per_minute':1000,'max_total_in_flight':2}),encoding='utf-8')
    with pytest.raises(control.RequestBlocked,match='shared_token_rate_has_unbounded_history'):
        acquire(project(tmp_path,'next'),bound=100)


def test_scope_aliases_and_url_credentials_are_not_persisted(tmp_path,monkeypatch):
    shared = policy(monkeypatch,tmp_path,account_scope='private-account-alias',gateway_scope='private-gateway-alias',model_group='shared-models')
    lease = acquire(project(tmp_path),endpoint='https://user:password@fixture.test/api?token=secret')
    dumped = json.dumps(admission.status(shared))
    for text in ('private-account-alias','private-gateway-alias','shared-models','password','secret'):
        assert text not in dumped
    admission.finish(lease,status='cancelled',sent=False)


def test_releasing_only_capacity_retains_unknown_token_reservation(tmp_path,monkeypatch):
    shared = policy(monkeypatch,tmp_path,max_total_in_flight=1,tokens_per_minute=150,max_wait_seconds=.1)
    original = acquire(project(tmp_path,'original'),bound=100)
    admission.mark_started(original)
    admission.finish(original,status='unknown')
    admission.reconcile_capacity({'shared_admission':original},'release_capacity',release=True)
    with sqlite3.connect(shared) as db:
        db.execute('UPDATE leases SET admitted_at=0,finished_at=0')
    with pytest.raises(control.RequestBlocked,match='shared_admission_wait_timeout'):
        acquire(project(tmp_path,'next'),bound=100)
    assert admission.status(shared)['leases'][0]['state']=='released_unknown'


def test_verifier_cli_uses_scratch_pool_and_closes_sqlite_handles(tmp_path):
    script = Path(__file__).resolve().parents[1]/'scripts/verify-request-admission.py'
    output = tmp_path/'verification'
    result = subprocess.run([sys.executable,str(script),'--behavior-only','--output-dir',str(output)],
                            capture_output=True,text=True,timeout=30)
    assert result.returncode==0,result.stderr
    assert json.loads(result.stdout)['blocked_reopened_requests']==32
    assert list(output.glob('behavior-*'))==[]

import pickle

@pytest.mark.parametrize('kind',['quota','authentication'])
def test_real_process_crash_after_rejection_keeps_persisted_route_block(plan,tmp_path,monkeypatch,kind):
    shared=policy(monkeypatch,tmp_path,max_total_in_flight=1,max_in_flight=1,max_wait_seconds=.1)
    snapshot=tmp_path/'plan.pickle'
    snapshot.write_bytes(pickle.dumps(plan))
    script=tmp_path/'rejected-then-crash.py'
    script.write_text("""import os,pickle,sys
from pathlib import Path
from manimind.execution_control import execute_request,request_task
from manimind import request_admission as admission
from manimind.llm_client import LLMRequestError
plan=pickle.loads(Path(sys.argv[1]).read_bytes())
def crash(*args,**kwargs):os._exit(73)
admission.finish=crash
def send():
 raise LLMRequestError('http_401:fixture' if sys.argv[2]=='authentication' else 'http_429:fixture',
                       rejected=True,metadata={'provider_error_kind':sys.argv[2]})
with request_task(plan,'crash',task_id='render.s1.html',stage='dispatch',profile='html',target='s1',dependencies='original'):
 execute_request(payload={'model':'fixture'},route='worker',endpoint='fixture://route/model',
                 observation_level='exec',send=send)
""",encoding='utf-8')
    child=subprocess.run([sys.executable,str(script),str(snapshot),kind],capture_output=True,text=True,timeout=20)
    assert child.returncode==73,child.stderr
    root=Path(plan.runtime_layout.project_context_dir)
    with sqlite3.connect(root/'request-ledger.sqlite3') as db:
        status,metadata=db.execute('SELECT status,metadata FROM attempts').fetchone()
    assert status=='rejected' and json.loads(metadata)['provider_error_kind']==kind
    assert admission.status(shared)['leases'][0]['state']=='active'
    with pytest.raises(control.RequestBlocked,match='shared_route_blocked:'+kind):
        acquire(project(tmp_path,'next-project'))

def test_result_recovery_checks_actual_tokens_against_the_frozen_reservation(tmp_path,monkeypatch):
    shared=policy(monkeypatch,tmp_path,tokens_per_minute=1000,max_wait_seconds=.1)
    original=project(tmp_path,'original')
    old=acquire(original,bound=100)
    admission.mark_started(old)
    # Exactly the durable boundary before normal admission.finish.
    with sqlite3.connect(original['root']/'request-ledger.sqlite3') as db:
        db.execute("UPDATE attempts SET status='succeeded',usage=?",
                   (json.dumps({'input_tokens':150,'output_tokens':1}),))
    with pytest.raises(control.RequestBlocked,match='shared_route_blocked:token_bound_exceeded'):
        acquire(project(tmp_path,'next-project'),bound=100)

def test_normal_finish_blocks_same_out_of_bound_usage(tmp_path,monkeypatch):
    shared=policy(monkeypatch,tmp_path,tokens_per_minute=1000,max_wait_seconds=.1)
    original=project(tmp_path,'original')
    old=acquire(original,bound=100)
    admission.mark_started(old)
    admission.finish(old,status='succeeded',usage={'input_tokens':150,'output_tokens':1})
    with pytest.raises(control.RequestBlocked,match='shared_route_blocked:token_bound_exceeded'):
        acquire(project(tmp_path,'next-project'),bound=100)
