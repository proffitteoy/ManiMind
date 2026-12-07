"""Observable units, immutable baseline reads and absent timing coverage."""
import json
from pathlib import Path
import sqlite3

from test_execution_control import plan, scope
from manimind.execution_control import execute_request
from manimind.llm_client import LLMRequestError, _post_json
from manimind.production_metrics import production_report


def test_local_phase_measurements_keep_failed_and_interrupted_work(tmp_path,monkeypatch):
    import pytest
    from manimind.execution_control import progress_operation
    path = tmp_path/'progress-events.jsonl'
    monkeypatch.setenv('MANIMIND_PROGRESS_PATH',str(path))
    with progress_operation('audio.tts.load','加载模型'):
        pass
    with pytest.raises(ValueError):
        with progress_operation('audio.asr.inference','独立识别'):
            raise ValueError('fixture ASR failure')
    with path.open('a',encoding='utf-8') as handle:
        handle.write(json.dumps({'kind':'operation','execution_id':'interrupted',
            'task':'audio.tts.inference','state':'started'})+'\n')
    before=path.read_bytes()
    result=production_report(tmp_path)['local_operations']
    assert result['audio.tts.load']['elapsed_seconds']['samples']==1
    assert result['audio.asr.inference']['statuses']=={'failed':1}
    assert result['audio.tts.inference']['elapsed_seconds']['mean'] is None
    assert result['audio.tts.inference']['missing_terminal']==1
    assert path.read_bytes()==before


def test_empty_metrics_read_does_not_create_runtime(tmp_path):
    root = tmp_path/'not-created'
    result = production_report(root,[tmp_path/'absent-session'])
    assert not root.exists()
    assert result['requests']['attempts']==0
    assert result['agents']['elapsed_seconds']['mean'] is None
    assert result['requests']['measurements']=={}


def test_retry_attempts_share_one_call_without_invented_network_counts(plan, monkeypatch):
    monkeypatch.setattr('manimind.execution_control.time.sleep',lambda _:None)
    sends = []
    def send():
        sends.append(1)
        if len(sends)==1:
            raise LLMRequestError('busy',rejected=True,retryable=True)
        return {'usage':{'input_tokens':10,'output_tokens':3}}
    with scope(plan):
        execute_request(payload={'model':'fixture'},route='worker',endpoint='codex-cli://fixture/exec',
                        send=send,observation_level='exec')
    root = Path(plan.runtime_layout.project_context_dir)
    before = (root/'request-ledger.sqlite3').read_bytes()
    first = production_report(root)
    second = production_report(root)
    assert (root/'request-ledger.sqlite3').read_bytes()==before
    assert first==second
    result = first['requests']
    assert result['attempts']==2 and result['request_calls_observed']==1
    assert result['token_usage']=={'input_tokens':10,'output_tokens':3}
    assert result['unknown_usage_attempts']==1
    assert result['observation_levels']=={'exec':2}
    assert result['measurements']['transport_attempt_count']['samples']==0


def test_http_keepalive_byte_is_not_a_token_or_queue_measurement(plan, monkeypatch):
    class Response:
        headers = {'x-request-id':'fixture'}
        status = 200
        length = 0
        def __enter__(self): return self
        def __exit__(self,*args): pass
        def read1(self,size): return next(self.chunks,b'')
    response = Response()
    response.chunks = iter([b' \n\n',b'{"choices":[{"message":{"content":"answer"}}],',
                            b'"usage":{"input_tokens":5,"output_tokens":2}}'])
    monkeypatch.setattr('manimind.llm_client._open_model_http',lambda *a,**k:response)
    with scope(plan):
        result = _post_json(url='https://fixture.test/v1/chat/completions',api_key='fixture-key',
                            payload={'model':'fixture'},timeout_seconds=2)
    meta = result['_control']
    assert meta['observation_level']=='transport'
    assert meta['headers_received_at'] <= meta['first_byte_received_at'] <= meta['response_parsed_at']
    assert meta['transport_attempt_count']==1
    assert meta['first_token_at'] is None and meta['first_effective_output_at'] is None
    assert meta['network_send_started_at'] is None


def test_invocation_terminal_and_tool_events_are_deduplicated(tmp_path):
    path = tmp_path/'session/agent-work/reference/work/events.jsonl'
    path.parent.mkdir(parents=True)
    rows = [
        {'kind':'invocation_started','invocation_id':'one'},
        {'kind':'work_started','invocation_id':'one'},
        {'kind':'tool_started','invocation_id':'one','tool_execution_id':'read','tool':'read_source'},
        {'kind':'tool_completed','invocation_id':'one','tool_execution_id':'read','tool':'read_source',
         'status':'completed','elapsed_seconds':.5},
        {'kind':'invocation_finished','invocation_id':'one','status':'completed','elapsed_seconds':2},
        {'kind':'invocation_started','invocation_id':'interrupted'},
        {'kind':'tool_started','invocation_id':'interrupted','tool_execution_id':'render','tool':'render_candidate'},
    ]
    path.write_text('\n'.join(json.dumps(r) for r in rows+[rows[2],rows[3]]),encoding='utf-8')
    result = production_report(tmp_path/'missing-project',[tmp_path/'session',tmp_path/'session'])
    assert result['agents']['invocations']==2
    assert result['agents']['missing_terminal']==1
    assert result['agents']['elapsed_seconds']['samples']==1
    assert result['agents']['elapsed_seconds']['mean']==2
    assert result['tools']['started']==2 and result['tools']['completed']==1
    assert result['tools']['missing_terminal']==1


def test_cli_usage_deduplicates_completed_turns_and_keeps_units(plan, tmp_path):
    from dataclasses import replace
    import sys
    from test_execution_control import config
    from manimind.llm_client import _codex_request
    cli = tmp_path/'fixture.py'
    events = [
        {'type':'thread.started','thread_id':'thread'},
        {'type':'turn.started','turn_id':'turn'},
        {'type':'item.completed','item':{'id':'native','type':'mcp_tool_call','server':'fixture','tool':'list','status':'completed'}},
        {'type':'item.completed','item':{'id':'answer','type':'agent_message','text':'{"content":"ok","tool_calls":[]}'}},
        {'type':'turn.completed','turn_id':'turn','usage':{'input_tokens':11,'output_tokens':4}},
    ]
    cli.write_text('import pathlib,sys,json\nargs=sys.argv\n'
        'out=pathlib.Path(args[args.index("--output-last-message")+1])\n'
        'out.write_text(json.dumps({"content":"ok","tool_calls":[]}))\n'
        f'events={events+[events[-1]]!r}\n'
        'for event in events: print(json.dumps(event),flush=True)\n',encoding='utf-8')
    route = replace(config().worker,wire_api='codex_cli',base_url='codex-cli://fixture',
                    codex_command=(sys.executable,str(cli)))
    with scope(plan):
        result = _codex_request(route=route,payload={'model':'fixture','messages':[{'role':'user','content':'one'}]})
    meta = result['_control']
    assert result['usage']['input_tokens']==11
    assert result['usage']['output_tokens']==4
    assert meta['observation_level']=='exec' and meta['wire_api']=='codex_cli'
    assert meta['observed_turn_count']==1 and meta['usage_event_count']==1
    assert len(meta['native_tool_calls'])==1
    assert meta['process_started_at'] <= meta['first_effective_output_at'] <= meta['send_finished_at']
    assert meta['first_token_at'] is None and meta['transport_attempt_count'] is None
    report = production_report(Path(plan.runtime_layout.project_context_dir))
    assert report['requests']['native_cli_tools_observed']==1
