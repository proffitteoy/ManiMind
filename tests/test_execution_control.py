from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import threading

import pytest

from manimind.bootstrap import build_runtime_layout
from manimind.execution_control import (request_task, execute_request, ledger_summary, RequestBlocked,
                                        normalize_usage, legacy_trace_index)
from manimind.llm_client import LLMRouteConfig, LLMRuntimeConfig, generate_json_for_role, LLMRequestError
from manimind.models import SourceBundle, SegmentSpec, SegmentModality
from manimind.workflow import build_project_plan


@pytest.fixture
def plan(tmp_path):
    source = tmp_path/'paper.md'; source.write_text('可信事实。',encoding='utf-8')
    result = build_project_plan('control-test','control',SourceBundle(paper_path=str(source)),[
        SegmentSpec(id='s1',title='one',goal='explain',narration='可信事实。',modality=SegmentModality.HTML),
        SegmentSpec(id='s2',title='two',goal='explain',narration='继续解释。',modality=SegmentModality.MANIM)])
    result.runtime_layout = build_runtime_layout('control-test',root=tmp_path)
    return result


def scope(plan,dep='stable',session='one'):
    return request_task(plan,session,task_id='render.s1.html',stage='dispatch',profile='html',
                        target='s1',dependencies=dep,recipe='render')


def request(send,payload=None):
    return execute_request(payload=payload or {'model':'test','prompt':'hello'},route='worker',
                           endpoint='https://channel.test/v1/chat/completions',send=send)


def test_exact_response_reused_across_session_and_restart(plan):
    calls = []
    def send():
        calls.append(1); return {'id':'r1','usage':{'prompt_tokens':10,'completion_tokens':4},'value':'ok'}
    with scope(plan):
        first = request(send)
    with scope(plan,session='reopened'):
        second = request(send)
    assert len(calls)==1 and first['value']==second['value']
    assert second['_control']['cache_hit'] is True
    assert ledger_summary(Path(plan.runtime_layout.project_context_dir))['sends']==1


def test_network_and_generation_repairs_share_two_sends(plan):
    calls = []
    def send():
        calls.append(1); return {'value':'generated'}
    with scope(plan):
        request(send,{'model':'test','prompt':'first'})
        request(send,{'model':'test','prompt':'repair'})
        with pytest.raises(RequestBlocked,match='send_limit'):
            request(send,{'model':'test','prompt':'third repair'})
    assert len(calls)==2


def test_unknown_send_keeps_reservation_and_never_retries(plan):
    calls=[]
    def interrupted():
        calls.append(1); raise TimeoutError('response lost')
    with scope(plan):
        with pytest.raises(TimeoutError): request(interrupted)
    with scope(plan,session='reopened'):
        with pytest.raises(RequestBlocked,match='unknown_or_in_flight'): request(interrupted)
    summary=ledger_summary(Path(plan.runtime_layout.project_context_dir))
    assert len(calls)==1 and summary['unknown_cost_attempts']==1 and summary['unresolved_sends']==1


def prices(plan,amount=None):
    root=Path(plan.runtime_layout.project_context_dir);root.mkdir(parents=True,exist_ok=True)
    policy={'prices':{'https://channel.test/v1/chat/completions|worker|test':{
        'input_per_million':1,'cached_input_per_million':.1,'output_per_million':2,'currency':'CNY'}}}
    if amount is not None: policy['budget']={'amount':amount,'currency':'CNY'}
    (root/'execution-policy.json').write_text(json.dumps(policy),encoding='utf-8')


def test_usage_subsets_are_not_double_billed(plan):
    prices(plan)
    with scope(plan):
        response=request(lambda:{'usage':{'prompt_tokens':100,'completion_tokens':20,
            'prompt_cache_hit_tokens':40,'completion_tokens_details':{'reasoning_tokens':15}}})
    assert response['_control']['cost']==pytest.approx((60+4+40)/1_000_000)
    usage=response['_control']['usage']
    assert usage['output_tokens']==20 and usage['reasoning_tokens']==15 and usage['cached_tokens']==40


def test_parallel_tasks_reserve_budget_before_sending(plan):
    prices(plan,.036)
    sent=threading.Event();release=threading.Event()
    def run(index):
        with scope(plan,str(index)):
            try:
                def send():
                    sent.set();release.wait(5)
                    return {'usage':{'prompt_tokens':100,'completion_tokens':10,'prompt_cache_hit_tokens':0}}
                request(send)
                return 'sent'
            except RequestBlocked: return 'blocked'
    with ThreadPoolExecutor(max_workers=3) as pool:
        first=pool.submit(run,0)
        assert sent.wait(3)
        rest=[pool.submit(run,i) for i in (1,2)]
        assert [r.result(timeout=3) for r in rest]==['blocked','blocked']
        release.set()
        assert first.result(timeout=3)=='sent'


def test_budget_requires_real_channel_price_and_no_unpriced_history(plan):
    prices(plan,.1)
    with scope(plan):
        with pytest.raises(RequestBlocked,match='price_and_resource_bound'):
            execute_request(payload={'model':'test'},route='worker',endpoint='https://another-channel',send=lambda:{})
    (Path(plan.runtime_layout.project_context_dir)/'execution-policy.json').write_text('{}',encoding='utf-8')
    with scope(plan): request(lambda:{})
    prices(plan,.1)
    with scope(plan,'new'):
        with pytest.raises(RequestBlocked,match='unpriced_history'):
            request(lambda:{})


def config():
    route=LLMRouteConfig('worker','test','https://channel.test/v1','chat_completions','test','medium',False,True,30,'secret',True)
    return LLMRuntimeConfig(route,route,route)


class Response:
    headers={}
    def __init__(self,payload):self.payload=payload
    def __enter__(self):return self
    def __exit__(self,*args):pass
    def read(self):return json.dumps(self.payload).encode()


def test_parse_failure_still_preserves_usage_and_request_payload_controls(plan,monkeypatch):
    captured=[]
    def send(req,timeout):
        captured.append(json.loads(req.data))
        return Response({'id':'provider-id','choices':[{'message':{'content':'not json'}}],
                         'usage':{'prompt_tokens':50,'completion_tokens':10}})
    monkeypatch.setattr('manimind.llm_client.request.urlopen',send)
    with scope(plan):
        with pytest.raises(LLMRequestError) as error:
            generate_json_for_role(cfg=config(),role_id='html_worker',instructions='rules',prompt='task')
    assert error.value.metadata['usage']['output_tokens']==10
    assert captured[0]['max_tokens']==16384 and captured[0]['reasoning_effort']=='low'
    assert 'secret' not in json.dumps(ledger_summary(Path(plan.runtime_layout.project_context_dir)))


def test_research_allows_reasoning_and_complete_answer_in_one_output_budget(plan,monkeypatch):
    captured=[]
    def send(req,timeout):
        captured.append(json.loads(req.data))
        return Response({'choices':[{'finish_reason':'stop','message':{'content':'{"complete":true}'}}],
            'usage':{'prompt_tokens':20954,'completion_tokens':14000,
                     'completion_tokens_details':{'reasoning_tokens':10000}}})
    monkeypatch.setattr('manimind.llm_client.request.urlopen',send)
    with request_task(plan,'one',task_id='explore.references',stage='summarize',profile='research',dependencies='paper'):
        result,meta=generate_json_for_role(cfg=config(),role_id='explorer',instructions='rules',prompt='extract')
    assert result=={'complete':True}
    assert captured[0]['max_tokens']==65536 and captured[0]['reasoning_effort']=='low'
    assert ledger_summary(Path(plan.runtime_layout.project_context_dir))['token_usage']['output_tokens']==14000


@pytest.mark.parametrize('legacy_status',[False,True])
def test_truncated_response_is_settled_but_never_rebought_on_resume(plan,monkeypatch,legacy_status):
    import sqlite3
    calls=[]
    def send(req,timeout):
        calls.append(1)
        return Response({'choices':[{'finish_reason':'length','message':{'content':'{"unfinished":'}}],
                         'usage':{'prompt_tokens':50,'completion_tokens':8192}})
    monkeypatch.setattr('manimind.llm_client.request.urlopen',send)
    with scope(plan):
        with pytest.raises(LLMRequestError,match='output_truncated'):
            generate_json_for_role(cfg=config(),role_id='html_worker',instructions='rules',prompt='task')
    db=sqlite3.connect(Path(plan.runtime_layout.project_context_dir)/'request-ledger.sqlite3')
    if legacy_status:
        db.execute("UPDATE attempts SET status='succeeded'");db.commit()
    with scope(plan,session='reopened'):
        with pytest.raises(RequestBlocked,match='truncated_requires_changed_contract') as error:
            generate_json_for_role(cfg=config(),role_id='html_worker',instructions='rules',prompt='task')
    assert calls==[1] and error.value.metadata['new_sends']==0
    assert error.value.metadata['usage']['output_tokens']==8192
    assert db.execute('SELECT status FROM attempts').fetchone()[0]=='truncated'
    db.close()
    assert ledger_summary(Path(plan.runtime_layout.project_context_dir))['sends']==1


def test_unrelated_audio_revision_cannot_repurchase_research(plan,monkeypatch):
    from types import SimpleNamespace
    from manimind.execution_control import controlled_role
    from manimind.models import PipelineStage
    revisions={};calls=[]
    monkeypatch.setattr('manimind.execution_control._revision',lambda _:revisions)
    @controlled_role
    def extract(**kwargs):
        return request(lambda:calls.append(1) or {'usage':{'prompt_tokens':1,'completion_tokens':1}})
    args=dict(plan=plan,session_id='one',role_id='explorer',stage=PipelineStage.SUMMARIZE,
              task_id='explore.references',recipe=SimpleNamespace(name='explorer-findings'),payload={})
    extract(**args)
    revisions['audio']=3
    result=extract(**{**args,'session_id':'reopened'})
    assert result['_control']['cache_hit'] and calls==[1]
    revisions['facts']=1
    extract(**args)
    assert calls==[1,1]


def test_actual_images_sent_and_unsupported_route_blocks_before_http(plan,monkeypatch):
    calls=[]
    def send(req,timeout):
        calls.append(json.loads(req.data));return Response({'choices':[{'message':{'content':'{}'}}]})
    monkeypatch.setattr('manimind.llm_client.request.urlopen',send)
    cfg=config()
    with request_task(plan,'one',task_id='review.outputs',stage='review',profile='audit',dependencies='frames'):
        generate_json_for_role(cfg=cfg,role_id='reviewer',instructions='rules',prompt='inspect',
                               images=[{'data_url':'data:image/png;base64,YQ=='}])
    assert calls[0]['messages'][1]['content'][1]['type']=='image_url'
    cfg.review.supports_images=False
    with request_task(plan,'one',task_id='review.outputs',stage='review',profile='audit',dependencies='new'):
        with pytest.raises(LLMRequestError,match='does_not_support_images'):
            generate_json_for_role(cfg=cfg,role_id='reviewer',instructions='rules',prompt='inspect',
                                   images=[{'data_url':'data:image/png;base64,YQ=='}])
    assert len(calls)==1


def test_frozen_work_list_cannot_expand_or_reset_task_allowance(plan):
    from manimind.production_control import work_list,state_path,load_control
    from manimind.runtime_store import _write_json
    work=work_list(plan,'facts')
    work['allowed'][0]['route']={'name':'worker','model':'test','endpoint':'https://channel.test/v1/chat/completions'}
    state=load_control(plan);state.update(status='running',active_work=work)
    _write_json(state_path(plan),state)
    with pytest.raises(RequestBlocked,match='unplanned_task'):
        with scope(plan):pass
    def research(dep):
        return request_task(plan,'one',task_id='explore.references',stage='summarize',profile='research',
                            dependencies=dep,recipe='explorer-findings')
    with research('first'):
        request(lambda:{'value':'done'})
    with research('unexpected extra operation'):
        with pytest.raises(RequestBlocked,match='work_operation_limit'):
            request(lambda:pytest.fail('unplanned send'))


def test_legacy_trace_snapshot_attributes_history_and_never_erases_it(plan):
    root=Path(plan.runtime_layout.project_context_dir)
    sessions=Path(plan.runtime_layout.session_context_root)
    def trace(session,name,payload,projects):
        folder=sessions/session
        (folder/'traces').mkdir(parents=True,exist_ok=True)
        (folder/'events.jsonl').write_text('\n'.join(json.dumps({'project_id':p}) for p in projects),encoding='utf-8')
        path=folder/'traces'/name
        path.write_text(json.dumps(payload),encoding='utf-8')
        return path
    owned=trace('old','old.json',{'token_usage':None},[plan.project_id])
    trace('old','modern.json',{'project_id':plan.project_id,'request_metrics':None},[plan.project_id])
    trace('old','foreign.json',{'project_id':'another'},[plan.project_id])
    trace('mixed','ambiguous.json',{},[plan.project_id,'another'])
    trace('mixed','explicit.json',{'project_id':plan.project_id},[plan.project_id,'another'])
    index=legacy_trace_index(root)
    assert len(index['unmetered_traces'])==2 and len(index['unattributed_traces'])==1
    owned.unlink()
    assert legacy_trace_index(root)==index
    summary=ledger_summary(root)
    assert summary['sends']==0 and summary['legacy_unmetered_traces']==2
    assert summary['legacy_unattributed_traces']==1
    prices(plan,.1)
    with scope(plan):
        with pytest.raises(RequestBlocked,match='unmetered_legacy_history'):
            request(lambda:pytest.fail('history must not be treated as zero'))


def test_budget_with_unmetered_history_still_allows_zero_send_response_reuse(plan):
    root=Path(plan.runtime_layout.project_context_dir)
    with scope(plan):request(lambda:{'value':'cached'})
    (root/'legacy-trace-index.json').write_text(json.dumps({'indexed_at':'fixture',
        'unmetered_traces':[{'path':'legacy'}],'unattributed_traces':[]}),encoding='utf-8')
    prices(plan,.1)
    with scope(plan,session='reopened'):
        assert request(lambda:pytest.fail('reuse cannot send'))['value']=='cached'


def test_process_death_keeps_committed_send_and_money_reservation(plan,tmp_path):
    import pickle
    import subprocess
    import sys
    prices(plan,.036)
    snapshot=tmp_path/'plan.pickle'
    snapshot.write_bytes(pickle.dumps(plan))
    child="""
import os, pickle, sys
from manimind.execution_control import request_task, execute_request
with open(sys.argv[1], 'rb') as handle:
    plan = pickle.load(handle)
with request_task(plan,'crashed',task_id='render.s1.html',stage='dispatch',profile='html',
                  target='s1',dependencies='stable',recipe='render'):
    execute_request(payload={'model':'test','prompt':'hello'},route='worker',
        endpoint='https://channel.test/v1/chat/completions',send=lambda:os._exit(23))
"""
    result=subprocess.run([sys.executable,'-c',child,str(snapshot)],capture_output=True,text=True,timeout=15)
    assert result.returncode==23,result.stderr
    summary=ledger_summary(Path(plan.runtime_layout.project_context_dir))
    assert summary['sends']==summary['unresolved_sends']==1
    assert summary['reserved_unknown']['CNY']>0
    with scope(plan,session='reopened'):
        with pytest.raises(RequestBlocked,match='unknown_or_in_flight'):
            request(lambda:pytest.fail('interrupted send cannot be repeated'))
    with scope(plan,'another task'):
        with pytest.raises(RequestBlocked,match='budget_exceeded'):
            request(lambda:pytest.fail('reservation cannot be released by process death'))


def test_transport_retries_and_json_repair_share_one_durable_send_limit(plan,monkeypatch):
    import io
    from urllib.error import HTTPError
    monkeypatch.setattr('manimind.execution_control.time.sleep',lambda _:None)
    calls=[]
    def send(req,timeout):
        calls.append(1)
        if len(calls)==1:
            raise HTTPError(req.full_url,429,'rate limited',{},io.BytesIO(b'try later'))
        return Response({'choices':[{'message':{'content':'not json'}}]})
    monkeypatch.setattr('manimind.llm_client.request.urlopen',send)
    with scope(plan):
        with pytest.raises(LLMRequestError,match='model_output_not_json_object'):
            generate_json_for_role(cfg=config(),role_id='html_worker',instructions='rules',prompt='first')
        with pytest.raises(RequestBlocked,match='send_limit'):
            generate_json_for_role(cfg=config(),role_id='html_worker',instructions='rules',prompt='repair')
    assert len(calls)==2


def test_malformed_json_repairs_once_and_reuses_both_responses_on_resume(plan,monkeypatch):
    calls=[]
    broken='{"research_summary":"事实", "nested":{"value":1}'
    def send(req,timeout):
        calls.append(json.loads(req.data))
        text=broken if len(calls)==1 else '{"research_summary":"事实","nested":{"value":1}}'
        return Response({'choices':[{'message':{'content':text}}]})
    monkeypatch.setattr('manimind.llm_client.request.urlopen',send)
    for session in ('first','resumed'):
        with scope(plan,session=session):
            result,meta=generate_json_for_role(cfg=config(),role_id='html_worker',instructions='rules',prompt='initial')
        assert result['research_summary']=='事实' and meta['format_repair']['attempts']==1
    assert len(calls)==2 and ledger_summary(Path(plan.runtime_layout.project_context_dir))['sends']==2
    assert broken in calls[1]['messages'][-1]['content']


def test_second_bad_json_stops_without_third_send(plan,monkeypatch):
    calls=[]
    def send(req,timeout):
        calls.append(1)
        return Response({'choices':[{'message':{'content':'{"incomplete":'}}]})
    monkeypatch.setattr('manimind.llm_client.request.urlopen',send)
    with scope(plan):
        with pytest.raises(LLMRequestError,match='model_output_not_json_object'):
            generate_json_for_role(cfg=config(),role_id='html_worker',instructions='rules',prompt='initial')
    assert len(calls)==2


def test_broken_outer_json_never_accepts_an_inner_object_as_the_result():
    from manimind.llm_client import _extract_json_from_text
    with pytest.raises(LLMRequestError,match='model_output_not_json_object'):
        _extract_json_from_text('{"broken": {"valid_inner": true},')


def test_work_list_estimates_known_and_unknown_cost_without_credentials(plan,monkeypatch):
    from manimind.production_control import work_list
    for name in ('OPENAI_API_KEY','MANIMIND_WORKER_API_KEY'):
        monkeypatch.delenv(name,raising=False)
    monkeypatch.setenv('MANIMIND_WORKER_MODEL','test')
    monkeypatch.setenv('MANIMIND_WORKER_MODEL_BASE_URL','https://channel.test/v1')
    monkeypatch.setenv('MANIMIND_WORKER_MODEL_WIRE_API','chat_completions')
    prices(plan)
    work=work_list(plan,'repair',['s1'])
    assert work['pricing']['known_cost_upper']['CNY']>0
    assert work['pricing']['unknown_cost_sends']==0
    assert work['allowed'][0]['route']['model']=='test'
    work=work_list(plan,'final')
    assert work['pricing']['unknown_cost_sends']==2  # final text audit has no channel price
    assert 'api_key' not in json.dumps(work)


def test_frozen_work_list_rejects_model_change_before_send(plan):
    from manimind.runtime_store import _write_json
    from manimind.production_control import work_list,state_path,load_control
    work=work_list(plan,'repair',['s1'])
    state=load_control(plan);state.update(status='running',active_work=work)
    _write_json(state_path(plan),state)
    with scope(plan):
        with pytest.raises(RequestBlocked,match='route_changed'):
            request(lambda:pytest.fail('route differs from the reviewed work list'))


def test_role_executor_cannot_purchase_work_outside_production_schedule(plan,monkeypatch):
    from manimind.role_executor import RoleExecutor
    from manimind.models import PipelineStage
    executor=RoleExecutor('coordinator',cfg='skip')
    monkeypatch.setattr('manimind.role_executor.generate_json_for_role',lambda **_:pytest.fail('unscheduled role call'))
    with pytest.raises(RequestBlocked,match='requires_frozen_production_work'):
        executor.execute(plan=plan,session_id='one',stage=PipelineStage.PLAN,payload={})


def test_local_compute_summary_keeps_interrupted_generation_unknown_and_excludes_api_cost(plan):
    from manimind.runtime_store import _append_jsonl
    root=Path(plan.runtime_layout.project_context_dir)
    _append_jsonl(root/'local-compute.jsonl',{'phase':'started','event_id':'interrupted'})
    _append_jsonl(root/'local-compute.jsonl',{'phase':'started','event_id':'done'})
    _append_jsonl(root/'local-compute.jsonl',{'phase':'completed','event_id':'done','worker_runs':1,
        'model_generations':3,'chunk_cache_hits':2,'counts_known':True,'elapsed_seconds':4.5})
    _append_jsonl(root/'local-compute.jsonl',{'phase':'cache_hit','elapsed_seconds':.1})
    summary=ledger_summary(root)
    local=summary['local_compute']
    assert summary['sends']==0 and summary['known_cost']=={}
    assert local['model_generations_recorded']==3 and local['unknown_generation_jobs']==1
    assert local['full_cache_hits']==1 and local['chunk_cache_hits']==2 and not local['api_cost_applicable']
