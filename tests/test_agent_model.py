"""Real controlled transport and LangChain message protocol round trips."""
from dataclasses import replace
from contextlib import closing
import hashlib
import json
from pathlib import Path
import socket
import sqlite3

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage, message_to_dict, messages_from_dict
from langsmith import tracing_context

from test_execution_control import plan, scope, config, Response
from test_agent_harness import worker, run
from manimind.execution_control import RequestBlocked, ledger_summary
from manimind.llm_client import ControlledChatModel, LLMRequestError, LLMRuntimeConfig


def model(wire='chat_completions', *, supports_images=True):
    route = replace(config().worker, wire_api=wire, model='deepseek-v4-flash' if wire=='chat_completions' else 'test',
                    supports_images=supports_images)
    return ControlledChatModel(cfg=LLMRuntimeConfig(route,route,route),role_id='manim_worker')


def inspect_candidate(name: str) -> str:
    """Read the named candidate's diagnostic."""
    return name


@pytest.mark.parametrize('value', [False, True])
def test_http_image_switches_apply_to_primary_and_worker(monkeypatch, value):
    from manimind.llm_client import load_llm_runtime_config
    monkeypatch.setenv('MANIMIND_MODEL_WIRE_API', 'chat_completions')
    monkeypatch.setenv('MANIMIND_WORKER_MODEL_WIRE_API', 'chat_completions')
    monkeypatch.setenv('MANIMIND_REVIEW_MODEL_WIRE_API', 'chat_completions')
    monkeypatch.setenv('MANIMIND_SUPPORTS_IMAGES', str(value).lower())
    monkeypatch.setenv('MANIMIND_WORKER_SUPPORTS_IMAGES', str(value).lower())
    cfg = load_llm_runtime_config(require_secrets=False)
    assert cfg.primary.supports_images is value and cfg.worker.supports_images is value


def test_feedback_frames_cover_end_and_explicit_events():
    from manimind.visual_quality import feedback_frames
    samples = [{'path':str(i), 'time_seconds':i, 'frame_sha256':str(i)} for i in range(20)]
    quality = {'samples':samples, 'duration_seconds':20, 'feedback_times':[.4, 10, 15, 19.2]}
    assert [s['time_seconds'] for s in feedback_frames(quality)]==[0,10,15,19]


@pytest.mark.parametrize('wire',['chat_completions','responses'])
def test_messages_and_tools_round_trip_through_real_ledger(plan,monkeypatch,wire):
    captured=[]
    reasoning={'id':'rs-1','type':'reasoning','summary':[],'encrypted_content':'opaque-fixture'}
    call={'type':'function_call','id':'fc-1','call_id':'call-1','name':'inspect_candidate','arguments':'{"name":"candidate"}'}
    first=({'id':'response-1','output':[reasoning,call],'usage':{'input_tokens':12,'output_tokens':5}}
           if wire=='responses' else {'id':'response-1','choices':[{'message':{'content':None,'reasoning_content':'provider-fixture',
               'tool_calls':[{'id':'call-1','type':'function','function':{'name':'inspect_candidate','arguments':'{"name":"candidate"}'}}]}}],
               'usage':{'prompt_tokens':12,'completion_tokens':5}})
    second=({'id':'response-2','output':[{'type':'message','role':'assistant','id':'msg-2','content':[{'type':'output_text','text':'ready'}]}]}
            if wire=='responses' else {'id':'response-2','choices':[{'message':{'content':'ready'}}]})
    def send(req,timeout):
        captured.append(json.loads(req.data))
        return Response(first if len(captured)==1 else second)
    monkeypatch.setattr('manimind.llm_client._open_model_http',send)
    history=[SystemMessage(content='rules'),HumanMessage(content='task')]
    with tracing_context(enabled=False),scope(plan):
        bound=model(wire).bind_tools([inspect_candidate])
        reply=bound.invoke(history)
        # Checkpoint serialization must retain provider continuation data.
        restored=messages_from_dict([message_to_dict(reply)])[0]
        history.extend([restored,ToolMessage(content='actual diagnostic',tool_call_id='call-1')])
        final=bound.invoke(history)
    assert final.content=='ready'
    assert reply.tool_calls==[{'id':'call-1','name':'inspect_candidate','args':{'name':'candidate'},'type':'tool_call'}]
    assert reply.response_metadata['request']['request_id']=='response-1'
    assert reply.usage_metadata=={'input_tokens':12,'output_tokens':5,'total_tokens':17}
    assert 'max_tokens' not in captured[0] and 'max_output_tokens' not in captured[0]
    if wire=='responses':
        assert captured[1]['input'][2:4]==[reasoning,call]
        assert captured[1]['input'][4]=={'type':'function_call_output','call_id':'call-1','output':'actual diagnostic'}
        assert captured[0]['tools'][0]['name']=='inspect_candidate'
        assert captured[0]['include']==['reasoning.encrypted_content'] and captured[0]['store'] is False
    else:
        assert captured[1]['messages'][2]['reasoning_content']=='provider-fixture'
        assert captured[1]['messages'][2]['tool_calls'][0]['id']=='call-1'
        assert captured[1]['messages'][3]['tool_call_id']=='call-1'
        assert captured[0]['thinking']=={'type':'enabled'}
    assert ledger_summary(Path(plan.runtime_layout.project_context_dir))['sends']==2


@pytest.mark.parametrize('arguments',['{"name":"first","name":"second"}','{"value":NaN}','{"value":1e999}','[1,2]','```json\n{}\n```','broken'])
def test_bad_tool_arguments_are_invalid_calls_with_original_ids(plan,monkeypatch,arguments):
    monkeypatch.setattr('manimind.llm_client._open_model_http',lambda *a,**k:Response({'choices':[{'message':{
        'content':'','tool_calls':[{'id':'bad-call','type':'function','function':{'name':'inspect_candidate','arguments':arguments}}]}}]}))
    with tracing_context(enabled=False),scope(plan):
        reply=model().bind_tools([inspect_candidate]).invoke([HumanMessage(content='task')])
    assert not reply.tool_calls
    assert reply.invalid_tool_calls[0]['id']=='bad-call' and reply.invalid_tool_calls[0]['args']==arguments


def test_repeated_tool_ids_fail_without_inventing_replacement_ids(plan,monkeypatch):
    call={'id':'same','type':'function','function':{'name':'inspect_candidate','arguments':'{}'}}
    monkeypatch.setattr('manimind.llm_client._open_model_http',lambda *a,**k:Response({'choices':[{'message':{'content':'','tool_calls':[call,call]}}]}))
    with tracing_context(enabled=False),scope(plan),pytest.raises(LLMRequestError,match='invalid_tool_call_identity') as error:
        model().bind_tools([inspect_candidate]).invoke([HumanMessage(content='task')])
    assert error.value.metadata['sends']==1


@pytest.mark.parametrize('wire,limit_key',[('chat_completions','max_tokens'),('responses','max_output_tokens')])
def test_only_explicit_profile_output_limits_are_sent(plan,monkeypatch,wire,limit_key):
    from manimind.runtime_store import _write_json
    _write_json(Path(plan.runtime_layout.project_context_dir)/'execution-policy.json',{'profiles':{'html':{'output_tokens':123}}})
    captured=[]
    def send(req,timeout):
        captured.append(json.loads(req.data))
        return Response({'output':[{'type':'message','content':[{'type':'output_text','text':'ready'}]}]} if wire=='responses'
                        else {'choices':[{'message':{'content':'ready'}}]})
    monkeypatch.setattr('manimind.llm_client._open_model_http',send)
    with tracing_context(enabled=False),scope(plan):
        model(wire).invoke([HumanMessage(content='task')])
    assert captured[0][limit_key]==123


def test_unknown_send_is_not_retried_and_blocks_a_later_invocation(plan,monkeypatch):
    sends=[]
    def send(*args,**kwargs):
        sends.append(1)
        raise socket.timeout('fixture timeout')
    monkeypatch.setattr('manimind.llm_client._open_model_http',send)
    with tracing_context(enabled=False),scope(plan):
        with pytest.raises(LLMRequestError,match='timeout_error'):
            model().invoke([HumanMessage(content='task')])
    with tracing_context(enabled=False),scope(plan,session='new-console'):
        with pytest.raises(RequestBlocked,match='unknown'):
            model().invoke([HumanMessage(content='changed task')])
    assert sends==[1]


def test_exact_response_reuses_original_request_across_sessions(plan,monkeypatch):
    sends=[]
    def send(*args,**kwargs):
        sends.append(1)
        return Response({'id':'same-response','choices':[{'message':{'content':'ready'}}]})
    monkeypatch.setattr('manimind.llm_client._open_model_http',send)
    with tracing_context(enabled=False),scope(plan):
        first=model().invoke([HumanMessage(content='task')])
    with tracing_context(enabled=False),scope(plan,session='another-console'):
        second=model().invoke([HumanMessage(content='task')])
    assert sends==[1] and first.content==second.content
    assert second.response_metadata['request']['cache_hit'] is True


def test_model_does_not_serialize_authentication_or_unsupported_images(plan,monkeypatch):
    candidate=model(supports_images=False)
    assert 'secret' not in repr(candidate) and 'secret' not in json.dumps(candidate.model_dump(),default=str)
    assert 'secret' not in json.dumps(candidate.to_json(),default=str)
    def unexpected(*args,**kwargs):
        raise AssertionError('unsupported images reached HTTP')
    monkeypatch.setattr('manimind.llm_client._open_model_http',unexpected)
    with tracing_context(enabled=False),scope(plan),pytest.raises(LLMRequestError,match='does_not_support_images'):
        candidate.invoke([HumanMessage(content=[{'type':'image_url','image_url':{'url':'data:image/png;base64,AA=='}}])])


@pytest.mark.parametrize('wire',['chat_completions','responses'])
def test_real_create_agent_executes_controlled_tool_calls(plan,monkeypatch,wire):
    from langchain.agents import create_agent
    captured=[]
    def send(req,timeout):
        captured.append(json.loads(req.data))
        if len(captured)==1:
            call={'id':'tool-1','type':'function','function':{'name':'inspect_candidate','arguments':'{"name":"specific diagnostic"}'}}
            return Response({'output':[{'type':'function_call','id':'fc-1','call_id':'tool-1',**call['function']}]}
                            if wire=='responses' else {'choices':[{'message':{'content':'','tool_calls':[call]}}]})
        return Response({'output':[{'type':'message','content':[{'type':'output_text','text':'candidate checked'}]}]}
                        if wire=='responses' else {'choices':[{'message':{'content':'candidate checked'}}]})
    monkeypatch.setattr('manimind.llm_client._open_model_http',send)
    with tracing_context(enabled=False),scope(plan):
        agent=create_agent(model(wire),[inspect_candidate])
        result=agent.invoke({'messages':[HumanMessage(content='check the current candidate')]})
    assert [message.type for message in result['messages']]==['human','ai','tool','ai']
    assert result['messages'][2].content=='specific diagnostic'
    assert len(captured)==2 and ledger_summary(Path(plan.runtime_layout.project_context_dir))['sends']==2


@pytest.mark.parametrize('wire',['chat_completions','responses'])
def test_developer_role_and_native_json_schema_are_preserved(plan,monkeypatch,wire):
    captured=[]
    def send(req,timeout):
        captured.append(json.loads(req.data))
        return Response({'output':[{'type':'message','content':[{'type':'output_text','text':'{}'}]}]}
                        if wire=='responses' else {'choices':[{'message':{'content':'{}'}}]})
    monkeypatch.setattr('manimind.llm_client._open_model_http',send)
    schema={'type':'json_schema','json_schema':{'name':'result','schema':{'type':'object'},'strict':True}}
    with tracing_context(enabled=False),scope(plan):
        model(wire).bind(response_format=schema).invoke([SystemMessage(content='developer rule',additional_kwargs={'__openai_role__':'developer'})])
    assert captured[0]['input' if wire=='responses' else 'messages'][0]['role']=='developer'
    if wire=='responses':
        assert captured[0]['text']['format']=={'type':'json_schema',**schema['json_schema']}
    else:
        assert captured[0]['response_format']==schema


@pytest.mark.parametrize('wire,response',[
    ('chat_completions',{'choices':[]}),
    ('chat_completions',{'choices':[{'message':{'content':'','tool_calls':['malformed']}}]}),
    ('chat_completions',{'choices':[{'message':None}]}),
    ('chat_completions',{'choices':[{'message':{'content':{'unexpected':'object'}}}]}),
    ('responses',{'output':[None]}),
])
def test_malformed_provider_shapes_keep_request_accounting(plan,monkeypatch,wire,response):
    monkeypatch.setattr('manimind.llm_client._open_model_http',lambda *a,**k:Response(response))
    with tracing_context(enabled=False),scope(plan),pytest.raises(LLMRequestError) as error:
        model(wire).invoke([HumanMessage(content='task')])
    assert error.value.metadata['sends']==1
    assert ledger_summary(Path(plan.runtime_layout.project_context_dir))['sends']==1


@pytest.mark.parametrize('wire', ['chat_completions', 'responses'])
def test_invalid_provider_response_is_not_replayed_as_a_successful_cache(plan, monkeypatch, wire):
    sent = []
    def send(req, timeout):
        sent.append(json.loads(req.data))
        if len(sent) == 1:
            return Response({'output':[None]} if wire == 'responses' else {'choices':[]})
        return Response({'output':[{'type':'message','content':[{'type':'output_text','text':'ready'}]}]}
                        if wire == 'responses' else {'choices':[{'message':{'content':'ready'}}]})
    monkeypatch.setattr('manimind.llm_client._open_model_http', send)
    with tracing_context(enabled=False), scope(plan), pytest.raises(LLMRequestError, match='invalid_response_shape'):
        model(wire).invoke([HumanMessage(content='task')])
    with tracing_context(enabled=False), scope(plan, session='reopened'):
        reply = model(wire).invoke([HumanMessage(content='task')])
    with tracing_context(enabled=False), scope(plan, session='cached'):
        cached = model(wire).invoke([HumanMessage(content='task')])
    assert reply.content == cached.content == 'ready' and len(sent) == 2
    assert cached.response_metadata['request']['cache_hit'] is True
    with closing(sqlite3.connect(Path(plan.runtime_layout.project_context_dir)/'request-ledger.sqlite3')) as db:
        assert db.execute('SELECT status FROM attempts ORDER BY id').fetchall() == [('invalid',), ('succeeded',)]


@pytest.mark.parametrize('wire', ['chat_completions', 'responses'])
@pytest.mark.parametrize('broken', ['shape', 'identity', 'empty', 'mixed'])
def test_worker_repairs_malformed_model_responses_without_executing_invalid_calls(worker, monkeypatch, wire, broken):
    candidate = model(wire)
    captured = []
    if wire == 'responses':
        malformed = {'shape':{'output':[None]}, 'identity':{'output':[{'type':'function_call','name':'write_source','arguments':'{}'}]},
                     'empty':{'output':[]}, 'mixed':{'output':[
                         {'type':'function_call','id':'unsafe-fc','call_id':'unsafe-write','name':'write_source','arguments':'{"content":"unsafe"}'},
                         {'type':'function_call','id':'bad-fc','call_id':'bad-args','name':'write_source','arguments':'not JSON'}]}}[broken]
    else:
        malformed = {'shape':{'choices':[]}, 'identity':{'choices':[{'message':{'tool_calls':[
            {'type':'function','function':{'name':'write_source','arguments':'{}'}}]}}]},
            'empty':{'choices':[{'message':{'content':''}}]}, 'mixed':{'choices':[{'message':{'tool_calls':[
                {'id':'unsafe-write','type':'function','function':{'name':'write_source','arguments':'{"content":"unsafe"}'}},
                {'id':'bad-args','type':'function','function':{'name':'write_source','arguments':'not JSON'}}]}}]}}[broken]
    def send(req, timeout):
        captured.append(json.loads(req.data))
        step = len(captured)
        if step == 1:
            return Response(malformed)
        name, args = [('write_source', {'content':'good'}),
                      ('render_candidate', {'source_sha256':hashlib.sha256(b'good').hexdigest()}),
                      ('submit_candidate', {'source_sha256':hashlib.sha256(b'good').hexdigest()})][step-2]
        function = {'name':name, 'arguments':json.dumps(args)}
        return Response({'output':[{'type':'function_call','id':f'fc-{step}','call_id':f'valid-{step}',**function}]}
                        if wire == 'responses' else {'choices':[{'message':{'tool_calls':[
                            {'id':f'valid-{step}','type':'function','function':function}]}}]})
    monkeypatch.setattr('manimind.llm_client._open_model_http', send)
    text, meta = run(worker, cfg=candidate._cfg)
    assert text == 'good' and worker['renders'] == ['good'] and len(captured) == 4
    detail = {'shape':'invalid_response_shape','identity':'invalid_tool_call_identity','empty':'empty_output_text',
              'mixed':'invalid_tool_call_arguments'}[broken]
    assert detail in json.dumps(captured[1], ensure_ascii=False)
    events = [json.loads(line) for line in (Path(meta['agent_work_dir'])/'events.jsonl').read_text(encoding='utf-8').splitlines()]
    assert [row['tool'] for row in events if row['kind']=='tool_started'] == ['write_source','render_candidate','submit_candidate']
    with closing(sqlite3.connect(Path(worker['plan'].runtime_layout.project_context_dir)/'request-ledger.sqlite3')) as db:
        assert db.execute('SELECT status FROM attempts ORDER BY id').fetchall() == [('invalid',), *[('succeeded',)]*3]


@pytest.mark.parametrize('wire', ['chat_completions', 'responses'])
def test_malformed_response_repair_is_bounded_and_keeps_all_original_usage(worker, monkeypatch, wire):
    from manimind.agent_harness import CandidateRejected
    captured = []
    def send(req, timeout):
        captured.append(json.loads(req.data))
        return Response({'output':[None], 'usage':{'input_tokens':7,'output_tokens':3}} if wire == 'responses'
                        else {'choices':[], 'usage':{'prompt_tokens':7,'completion_tokens':3}})
    monkeypatch.setattr('manimind.llm_client._open_model_http', send)
    with pytest.raises(CandidateRejected, match='invalid_response_shape'):
        run(worker, cfg=model(wire)._cfg, limit=1)
    assert len(captured) == 2 and worker['renders'] == []
    with closing(sqlite3.connect(Path(worker['plan'].runtime_layout.project_context_dir)/'request-ledger.sqlite3')) as db:
        rows = db.execute('SELECT status,usage FROM attempts ORDER BY id').fetchall()
    assert [status for status,_ in rows] == ['invalid','invalid']
    assert sum(json.loads(usage)['input_tokens'] for _,usage in rows) == 14
    assert sum(json.loads(usage)['output_tokens'] for _,usage in rows) == 6


def test_protocol_feedback_survives_resume_without_counting_the_same_reply_twice(worker, monkeypatch):
    from manimind.agent_harness import CandidateRejected
    captured = []
    def send(req, timeout):
        captured.append(json.loads(req.data))
        if len(captured) == 1:
            return Response({'id':'bad-response','choices':[]})
        name,args = [('write_source',{'content':'good'}),
                     ('render_candidate',{'source_sha256':hashlib.sha256(b'good').hexdigest()}),
                     ('submit_candidate',{'source_sha256':hashlib.sha256(b'good').hexdigest()})][len(captured)-2]
        return Response({'choices':[{'message':{'tool_calls':[{'id':name,'type':'function',
                         'function':{'name':name,'arguments':json.dumps(args)}}]}}]})
    monkeypatch.setattr('manimind.llm_client._open_model_http', send)
    with pytest.raises(CandidateRejected, match='invalid_response_shape'):
        run(worker, cfg=model()._cfg, limit=0)
    text,meta = run(worker, cfg=model()._cfg)
    assert text == 'good' and len(captured) == 4 and worker['renders'] == ['good']
    assert 'bad-response' in json.dumps(captured[1]) and 'invalid_response_shape' in json.dumps(captured[1])
    state = json.loads((Path(meta['agent_work_dir'])/'work-status.json').read_text(encoding='utf-8'))
    assert state['error_counts']['protocol'] == state['failures'] == 1


def test_timeout_during_protocol_correction_still_blocks_automatic_resend(worker, monkeypatch):
    captured = []
    def send(req, timeout):
        captured.append(json.loads(req.data))
        if len(captured) == 1:
            return Response({'choices':[]})
        raise socket.timeout('fixture result unknown')
    monkeypatch.setattr('manimind.llm_client._open_model_http', send)
    with pytest.raises(LLMRequestError, match='timeout_error'):
        run(worker, cfg=model()._cfg)
    with pytest.raises(RequestBlocked, match='unknown'):
        run(worker, cfg=model()._cfg)
    assert len(captured) == 2 and worker['renders'] == []
    with closing(sqlite3.connect(Path(worker['plan'].runtime_layout.project_context_dir)/'request-ledger.sqlite3')) as db:
        assert db.execute('SELECT status FROM attempts ORDER BY id').fetchall() == [('invalid',),('unknown',)]


@pytest.mark.parametrize('wire', ['chat_completions', 'responses'])
def test_tool_images_follow_all_outputs_in_the_same_batch(plan, monkeypatch, wire):
    from langchain.agents import create_agent

    image = {'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,AA=='}}

    def read_frame() -> list[dict]:
        """Read a known fixture frame."""
        return [{'type': 'text', 'text': 'source=known; frame=known'}, image]

    def read_source() -> str:
        """Read a known fixture source."""
        return 'known source'

    captured = []

    def send(req, timeout):
        captured.append(json.loads(req.data))
        if len(captured) == 1:
            functions = [{'name': 'read_frame', 'arguments': '{}'}, {'name': 'read_source', 'arguments': '{}'}]
            if wire == 'responses':
                return Response({'output': [{'type': 'function_call', 'id': f'fc-{i}', 'call_id': f'call-{i}', **fn}
                                            for i, fn in enumerate(functions)]})
            return Response({'choices': [{'message': {'content': '', 'tool_calls': [
                {'id': f'call-{i}', 'type': 'function', 'function': fn} for i, fn in enumerate(functions)]}}]})
        return Response({'output': [{'type': 'message', 'content': [{'type': 'output_text', 'text': 'seen'}]}]}
                        if wire == 'responses' else {'choices': [{'message': {'content': 'seen'}}]})

    monkeypatch.setattr('manimind.llm_client._open_model_http', send)
    with tracing_context(enabled=False), scope(plan):
        result = create_agent(model(wire), [read_frame, read_source]).invoke({'messages': [('user', 'inspect')]})
    assert result['messages'][-1].content == 'seen'
    rows = captured[1]['input' if wire == 'responses' else 'messages']
    outputs = [(i, row) for i, row in enumerate(rows)
               if row.get('type') == 'function_call_output' or row.get('role') == 'tool']
    images = [(i, block) for i, row in enumerate(rows) if row.get('role') == 'user'
              for block in row.get('content', []) if isinstance(block, dict)
              and block.get('type') in {'image_url', 'input_image'}]
    assert len(outputs) == 2 and len(images) == 1
    assert images[0][0] > max(i for i, _ in outputs)
    assert {row.get('call_id', row.get('tool_call_id')) for _, row in outputs} == {'call-0', 'call-1'}
    assert all(isinstance(row.get('output', row.get('content')), str) for _, row in outputs)
    assert ledger_summary(Path(plan.runtime_layout.project_context_dir))['sends'] == 2
