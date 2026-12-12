"""Codex exec transport with real subprocesses, the request ledger and LangChain tools."""
from dataclasses import replace
import base64
import hashlib
import json
import sqlite3
from pathlib import Path
import subprocess
import sys

import pytest
from langchain.agents import create_agent
from langchain_core.messages import HumanMessage
from langsmith import tracing_context

from manimind.execution_control import RequestBlocked
from manimind.llm_client import (ControlledChatModel, LLMRequestError, LLMRuntimeConfig,
                                generate_json_for_role, load_llm_runtime_config)
from test_execution_control import config, plan, scope


@pytest.fixture
def cli_config(tmp_path):
    script = tmp_path / 'fake codex.py'
    script.write_text('''
import json, pathlib, sys
args = sys.argv[1:]
folder = pathlib.Path(args[args.index('--cd') + 1])
prompt = sys.stdin.read()
task = json.loads(prompt.split('\\n', 1)[1])
(folder / 'observed.json').write_text(json.dumps({'argv':args, 'task':task}, ensure_ascii=False), encoding='utf-8')
if task.get('tools') and task['messages'][-1]['role'] != 'tool':
    envelope = {'content':'', 'tool_calls':[{'id':'call-one', 'name':'inspect_candidate', 'arguments':{'name':'中文候选'}}]}
elif task.get('tools'):
    envelope = {'content':task['messages'][-1]['content'], 'tool_calls':[]}
else:
    envelope = {'content':json.dumps({'ok':True, 'images':args.count('--image')}), 'tool_calls':[]}
out = pathlib.Path(args[args.index('--output-last-message') + 1])
out.write_text(json.dumps(envelope, ensure_ascii=False), encoding='utf-8')
print(json.dumps({'type':'thread.started', 'thread_id':'fixture-thread'}))
print(json.dumps({'type':'turn.completed', 'usage':{'input_tokens':120, 'cached_input_tokens':20, 'output_tokens':30}}))
''', encoding='utf-8')
    route = replace(config().worker, wire_api='codex_cli', base_url='codex-cli://fixture',
                    model='codex-default', api_key='', codex_command=(sys.executable, str(script)))
    return LLMRuntimeConfig(route, route, route)


def test_all_cli_routes_need_no_api_keys_and_bind_local_configuration(monkeypatch, tmp_path):
    home = tmp_path / 'codex-home'
    home.mkdir()
    cfg_path = home / 'config.toml'
    cfg_path.write_text('model="configured-cli-model"\n[mcp_servers.external]\ncommand="fixture"\n', encoding='utf-8')
    monkeypatch.setenv('CODEX_HOME', str(home))
    monkeypatch.setenv('MANIMIND_MODEL_WIRE_API', 'codex_cli')
    monkeypatch.setenv('MANIMIND_WORKER_MODEL', 'deepseek-old-api-model')
    for name in ('OPENAI_API_KEY', 'MANIMIND_WORKER_API_KEY', 'MANIMIND_REVIEW_API_KEY',
                 'MANIMIND_WORKER_MODEL_WIRE_API', 'MANIMIND_REVIEW_MODEL_WIRE_API'):
        monkeypatch.delenv(name, raising=False)
    cfg = load_llm_runtime_config()
    for route in (cfg.primary, cfg.review, cfg.worker):
        assert route.api_key == '' and route.model == 'codex-default'
        assert route.wire_api == 'codex_cli' and route.supports_images
        assert route.endpoint.endswith('/exec')
        assert 'mcp_servers.external.enabled=false' in route.codex_overrides
    cfg_path.write_text('model="changed-cli-model"\n', encoding='utf-8')
    assert load_llm_runtime_config().worker.endpoint != cfg.worker.endpoint
    monkeypatch.setenv('MANIMIND_WORKER_CODEX_MODEL', 'selected-cli-model')
    assert load_llm_runtime_config().worker.model == 'selected-cli-model'


def test_cli_primary_can_mix_with_api_review_and_worker(monkeypatch, tmp_path):
    monkeypatch.setenv('CODEX_HOME', str(tmp_path))
    monkeypatch.setenv('MANIMIND_MODEL_WIRE_API', 'codex_cli')
    monkeypatch.setenv('MANIMIND_REVIEW_MODEL_WIRE_API', 'responses')
    monkeypatch.setenv('MANIMIND_WORKER_MODEL_WIRE_API', 'chat_completions')
    monkeypatch.setenv('OPENAI_API_KEY', 'primary-api-key')
    monkeypatch.setenv('MANIMIND_WORKER_API_KEY', 'worker-api-key')
    monkeypatch.delenv('MANIMIND_REVIEW_API_KEY', raising=False)
    cfg = load_llm_runtime_config()
    assert cfg.primary.api_key == ''
    assert cfg.review.api_key == 'primary-api-key'
    assert cfg.worker.api_key == 'worker-api-key'


def test_worker_only_cli_keeps_api_credential_requirements(monkeypatch, tmp_path):
    monkeypatch.setenv('CODEX_HOME', str(tmp_path))
    monkeypatch.setenv('MANIMIND_MODEL_WIRE_API', 'responses')
    monkeypatch.setenv('MANIMIND_WORKER_MODEL_WIRE_API', 'codex_cli')
    monkeypatch.delenv('OPENAI_API_KEY', raising=False)
    with pytest.raises(LLMRequestError, match='missing_OPENAI_API_KEY'):
        load_llm_runtime_config()
    monkeypatch.setenv('OPENAI_API_KEY', 'api-secret')
    monkeypatch.delenv('MANIMIND_WORKER_API_KEY', raising=False)
    assert load_llm_runtime_config().worker.api_key == ''


def test_real_stdin_unicode_output_usage_and_cross_session_cache(plan, cli_config):
    def generate():
        return generate_json_for_role(cfg=cli_config, role_id='planner',
                                      instructions='输出 JSON。', prompt='解释中文与公式。')
    with scope(plan):
        first, first_meta = generate()
    with scope(plan, session='another-console'):
        second, second_meta = generate()
    assert first == second == {'ok': True, 'images': 0}
    assert first_meta['request']['usage']['cached_tokens'] == 20
    assert second_meta['request']['cache_hit'] and second_meta['request']['new_sends'] == 0
    observed = list(Path(plan.runtime_layout.session_context_root).glob('*/codex-requests/*/*/observed.json'))
    assert len(observed) == 1
    captured = json.loads(observed[0].read_text(encoding='utf-8'))
    assert captured['task']['messages'][1]['content'] == '解释中文与公式。'
    assert captured['argv'][captured['argv'].index('--sandbox') + 1] == 'read-only'
    assert '--model' not in captured['argv']
    assert '--dangerously-bypass-approvals-and-sandbox' not in captured['argv']


@pytest.mark.parametrize('explicit_proxy',[False,True])
def test_cli_inherits_system_proxy_without_overriding_explicit_environment(plan,cli_config,monkeypatch,explicit_proxy):
    import os
    from manimind.execution_control import run_logged_process
    for name in ('HTTP_PROXY','HTTPS_PROXY','http_proxy','https_proxy'):
        monkeypatch.delenv(name,raising=False)
    monkeypatch.setenv('NO_PROXY','localhost,127.0.0.1')
    if explicit_proxy:monkeypatch.setenv('HTTPS_PROXY','http://explicit.invalid:1080')
    monkeypatch.setattr('manimind.llm_client.request.getproxies',lambda: {
        'http':'http://system.invalid:7890','https':'http://system.invalid:7890','ftp':'http://unused.invalid:21'})
    observed=[]
    def execute(command,**kwargs):
        observed.append(kwargs.get('env') or {})
        return run_logged_process(command,**kwargs)
    monkeypatch.setattr('manimind.execution_control.run_logged_process',execute)
    with scope(plan):
        result,_=generate_json_for_role(cfg=cli_config,role_id='planner',instructions='JSON',prompt='one')
    assert result['ok'] and len(observed)==1
    assert observed[0]['HTTP_PROXY']=='http://system.invalid:7890'
    assert observed[0]['HTTPS_PROXY']==('http://explicit.invalid:1080' if explicit_proxy else 'http://system.invalid:7890')
    assert observed[0]['NO_PROXY']=='localhost,127.0.0.1'
    assert 'HTTP_PROXY' not in os.environ


def test_cli_reports_terminal_connection_failure_without_unrelated_startup_warnings(plan,cli_config,monkeypatch):
    message='Connection failed: error sending request'
    def fail(command,**kwargs):
        events='unrelated startup skill warning\n'+json.dumps({'type':'turn.failed','error':{'message':message}})
        Path(kwargs['log_path']).write_text(events,encoding='utf-8')
        return subprocess.CompletedProcess(command,1,events,'')
    monkeypatch.setattr('manimind.execution_control.run_logged_process',fail)
    with scope(plan),pytest.raises(LLMRequestError,match='codex_cli_exit_1') as caught:
        generate_json_for_role(cfg=cli_config,role_id='planner',instructions='JSON',prompt='one')
    assert str(caught.value)=='codex_cli_exit_1:'+message
    assert not caught.value.rejected
    assert Path(caught.value.metadata['codex_evidence']['events']).is_file()


def test_real_create_agent_executes_host_tool_and_supplies_its_result(plan, cli_config):
    calls = []

    def inspect_candidate(name: str) -> str:
        """Read a candidate diagnostic."""
        calls.append(name)
        return '真实工具诊断'

    model = ControlledChatModel(cfg=cli_config, role_id='manim_worker')
    with tracing_context(enabled=False), scope(plan):
        result = create_agent(model=model, tools=[inspect_candidate]).invoke(
            {'messages': [HumanMessage(content='检查候选')]})
    assert calls == ['中文候选']
    assert result['messages'][-1].content == '真实工具诊断'
    assert result['messages'][-2].tool_call_id == 'call-one'


@pytest.mark.parametrize('harness_turn',[False,True])
@pytest.mark.parametrize('with_readers',[False,True])
def test_cli_schema_constrains_tool_arguments_as_objects_and_host_encodes_strings(plan, cli_config, monkeypatch, harness_turn, with_readers):
    content = '<div id="head">中文</div>\nconst x="quoted";\\omega'
    def save_source(content: str, field: str = 'markup') -> str:
        """Save a source field."""
        return content
    def read_frame(frame_index: int) -> str:
        """Read a registered frame."""
        return str(frame_index)
    def completed(command, **kwargs):
        schema = json.loads(Path(command[command.index('--output-schema')+1]).read_text(encoding='utf-8'))
        calls = schema['properties']['tool_calls']
        if harness_turn and with_readers:
            calls, readers = calls['anyOf']
            assert readers.get('maxItems') is None and readers['minItems']==1
            assert [item['properties']['name']['enum'][0] for item in readers['items']['anyOf']]==['read_frame']
        choice = calls['items']['anyOf'][0]
        assert calls.get('minItems')==(1 if harness_turn else None)
        assert calls.get('maxItems')==(1 if harness_turn else None)
        assert choice['properties']['name']['enum']==['save_source']
        args = choice['properties']['arguments']
        assert args['type']=='object' and args['additionalProperties'] is False
        assert set(args['required'])=={'content','field'}
        assert {'type':'null'} in args['properties']['field']['anyOf']
        output=Path(command[command.index('--output-last-message')+1])
        output.write_text(json.dumps({'content':'','tool_calls':[{'id':'save','name':'save_source',
            'arguments':{'content':content,'field':None}}]},ensure_ascii=False),encoding='utf-8')
        Path(kwargs['log_path']).write_text(json.dumps({'type':'turn.completed','usage':{'input_tokens':10,'output_tokens':10}}),encoding='utf-8')
        return subprocess.CompletedProcess(command,0,'','')
    monkeypatch.setattr('manimind.execution_control.run_logged_process',completed)
    model=ControlledChatModel(cfg=cli_config,role_id='manim_worker').bind_tools([save_source,read_frame] if with_readers else [save_source])
    with scope(plan):
        if harness_turn:
            from manimind.execution_control import current_task
            folder=Path(plan.runtime_layout.session_context_root)/'fixture-agent-work'
            folder.mkdir(parents=True,exist_ok=True)
            current_task()['agent_work_dir']=str(folder)
        result=model.invoke([HumanMessage(content='save')])
    assert result.tool_calls[0]['args']=={'content':content}


def test_html_slot_contract_reaches_the_assembled_worker_prompt(plan):
    from manimind.context_assembly import PromptSectionCache
    from manimind.models import PipelineStage
    from manimind.prompt_system import build_prompt_bundle, html_worker_recipe
    from manimind.swiss_production import skill_context
    bundle=build_prompt_bundle(plan=plan,session_id='slot-contract',role_id='html_worker',stage=PipelineStage.DISPATCH,
        recipe=html_worker_recipe(),payload={'visual_references':skill_context('builtin:flow')},cache=PromptSectionCache())
    combined=bundle.system_prompt+'\n'+bundle.user_prompt
    assert 'slot_contract' in combined and 'write_slots' in combined
    assert 'id=\\"head\\"' in combined and 'id=\\"chart\\"' in combined
    assert 'tws.push' in combined and 'time_ms' in combined


@pytest.mark.parametrize('tool_name,parameter,bound,required',[
    ('inspect_candidate','source_sha256',True,True),('patch_source','expected_sha256',True,True),
    ('read_frame','expected_sha256',False,True),('write_slots','expected_sha256',True,False)])
def test_cli_schema_binds_candidate_hash_and_refreshes_it_on_each_turn(plan,cli_config,monkeypatch,tool_name,parameter,bound,required):
    from manimind.execution_control import current_task
    folder=Path(plan.runtime_layout.session_context_root)/'hash-bound-agent'
    folder.mkdir(parents=True)
    candidate=folder/'candidate.txt'
    observed=[]
    def completed(command,**kwargs):
        schema=json.loads(Path(command[command.index('--output-schema')+1]).read_text(encoding='utf-8'))
        calls=schema['properties']['tool_calls']
        if 'anyOf' in calls:calls=calls['anyOf'][0]
        arguments=calls['items']['anyOf'][0]['properties']['arguments']
        expected=hashlib.sha256(candidate.read_bytes()).hexdigest()
        if bound:assert arguments['properties'][parameter]['enum']==[expected]
        else:assert 'enum' not in arguments['properties'][parameter]
        observed.append(expected)
        Path(command[command.index('--output-last-message')+1]).write_text(json.dumps({'content':'','tool_calls':[
            {'id':f'bound-{len(observed)}','name':tool_name,'arguments':{parameter:expected if bound else 'f'*64}}]}),encoding='utf-8')
        Path(kwargs['log_path']).write_text(json.dumps({'type':'turn.completed','usage':{'input_tokens':5,'output_tokens':2}}),encoding='utf-8')
        return subprocess.CompletedProcess(command,0,'','')
    monkeypatch.setattr('manimind.execution_control.run_logged_process',completed)
    definition={'type':'function','function':{'name':tool_name,'description':'Inspect the candidate',
        'parameters':{'type':'object','properties':{parameter:{'type':'string'}},'required':[parameter] if required else []}}}
    model=ControlledChatModel(cfg=cli_config,role_id='manim_worker').bind_tools([definition])
    with scope(plan):
        current_task()['agent_work_dir']=str(folder)
        for text in ('first candidate','next candidate'):
            candidate.write_text(text,encoding='utf-8')
            result=model.invoke([HumanMessage(content='inspect current candidate')])
            assert result.tool_calls[0]['args'][parameter]==(hashlib.sha256(candidate.read_bytes()).hexdigest() if bound else 'f'*64)
    assert len(observed)==2 and observed[0]!=observed[1]


@pytest.mark.parametrize('copies', [1, 3])
def test_actual_image_bytes_are_attached_and_kept_out_of_prompt(plan, cli_config, copies):
    raw = b'fixture-image-bytes'
    images = [{'data_url': 'data:image/png;base64,' + base64.b64encode(raw).decode()}]
    with scope(plan):
        result, meta = generate_json_for_role(cfg=cli_config, role_id='reviewer',
                                             instructions='审核图片', prompt='图中是否合格？', images=images*copies)
    assert result['images'] == 1 and meta['request']['image_count'] == copies
    image = next(Path(plan.runtime_layout.session_context_root).glob('*/codex-requests/*/*/image-1.png'))
    assert image.read_bytes() == raw
    assert 'data:image/' not in (image.parent / 'prompt.txt').read_text(encoding='utf-8')
    captured = json.loads((image.parent / 'observed.json').read_text(encoding='utf-8'))
    assert json.dumps(captured['task']['messages']).count('[Attached image 1: image-1.png]') == copies
    assert len(list(image.parent.glob('image-*'))) == 1


@pytest.mark.parametrize('failure', ['timeout', 'exit', 'incomplete', 'capacity_text',
                                     'capacity_partial', 'capacity_item', 'capacity_completed', 'capacity_no_failure'])
def test_unknown_cli_result_is_never_resent(plan, cli_config, monkeypatch, failure):
    sends = []

    def fail(command, **kwargs):
        sends.append(command)
        if failure == 'timeout':
            raise subprocess.TimeoutExpired(command, 1)
        events=[]
        capacity='Selected model is at capacity. Please try a different model.'
        if failure in {'capacity_partial','capacity_item','capacity_completed','capacity_no_failure'}:
            events.append({'type':'error','message':capacity})
        if failure in {'capacity_partial','capacity_item','capacity_completed'}:
            events.append({'type':'turn.failed','error':{'message':capacity}})
        if failure=='capacity_partial':
            Path(command[command.index('--output-last-message')+1]).write_text('partial output',encoding='utf-8')
        if failure=='capacity_item':
            events.append({'type':'item.completed','item':{'type':'agent_message','text':'partial answer'}})
        if failure=='capacity_completed':
            events.append({'type':'turn.completed','usage':{'input_tokens':5,'output_tokens':2}})
        Path(kwargs['log_path']).write_text('\n'.join(json.dumps(event) for event in events), encoding='utf-8')
        return subprocess.CompletedProcess(command, 1 if failure=='exit' or failure.startswith('capacity_') else 0,
                                           capacity if failure.startswith('capacity_') else 'fixture error', '')

    monkeypatch.setattr('manimind.execution_control.run_logged_process', fail)
    with scope(plan), pytest.raises(LLMRequestError):
        generate_json_for_role(cfg=cli_config, role_id='planner', instructions='JSON', prompt='one')
    with scope(plan, session='new'), pytest.raises(RequestBlocked, match='unknown'):
        generate_json_for_role(cfg=cli_config, role_id='planner', instructions='JSON', prompt='changed')
    assert len(sends) == 1


@pytest.mark.parametrize('recovers',[True,False])
def test_explicit_cli_capacity_rejection_is_retryable_without_unknown_results(plan,cli_config,monkeypatch,recovers):
    from manimind.execution_control import run_logged_process
    from manimind.failure import failure_summary
    sends=[]
    def capacity(command,**kwargs):
        sends.append(command)
        if recovers and len(sends)>1:
            return run_logged_process(command,**kwargs)
        message='Selected model is at capacity. Please try a different model.'
        events=[{'type':'item.completed','item':{'type':'error','message':'Unstable feature warning'}},
                {'type':'turn.started'}, {'type':'error','message':message},
                {'type':'turn.failed','error':{'message':message}}]
        log='warning: unrelated startup diagnostic\n'+'\n'.join(json.dumps(event) for event in events)
        Path(kwargs['log_path']).write_text(log,encoding='utf-8')
        return subprocess.CompletedProcess(command,1,log,'')
    monkeypatch.setattr('manimind.execution_control.run_logged_process',capacity)
    with scope(plan):
        if recovers:
            result,_=generate_json_for_role(cfg=cli_config,role_id='planner',instructions='JSON',prompt='one')
            assert result['ok']
        else:
            with pytest.raises(LLMRequestError,match='codex_cli_model_at_capacity') as error:
                generate_json_for_role(cfg=cli_config,role_id='planner',instructions='JSON',prompt='one')
            assert error.value.rejected and error.value.retryable
            assert failure_summary(error.value)['category']=='rate_limited'
    assert len(sends)==2
    with sqlite3.connect(Path(plan.runtime_layout.project_context_dir)/'request-ledger.sqlite3') as db:
        statuses=[row[0] for row in db.execute('SELECT status FROM attempts ORDER BY id')]
        first = db.execute('SELECT metadata FROM attempts ORDER BY id LIMIT 1').fetchone()[0]
    assert json.loads(first)['provider_error_kind'] == 'overload'
    assert statuses==(['rejected','succeeded'] if recovers else ['rejected','rejected'])


@pytest.mark.parametrize('malformed', ['invalid', ['invalid'], {}, {'input_tokens':4}])
def test_cli_incomplete_turn_usage_preserves_answer_without_partial_totals(plan, cli_config, monkeypatch, malformed):
    def completed(command, **kwargs):
        events = [{'type':'turn.completed', 'turn_id':'first', 'usage':{'input_tokens':2, 'output_tokens':3}},
                  {'type':'turn.completed', 'turn_id':'second', 'usage':malformed}]
        Path(kwargs['log_path']).write_text('\n'.join(map(json.dumps, events)), encoding='utf-8')
        Path(command[command.index('--output-last-message')+1]).write_text(
            json.dumps({'content':'{"ok":true}', 'tool_calls':[]}), encoding='utf-8')
        return subprocess.CompletedProcess(command, 0, '', '')

    monkeypatch.setattr('manimind.execution_control.run_logged_process', completed)
    with scope(plan):
        result, _ = generate_json_for_role(cfg=cli_config, role_id='planner', instructions='JSON', prompt='one')
    assert result['ok']
    from manimind.execution_control import ledger_summary
    summary = ledger_summary(Path(plan.runtime_layout.project_context_dir))
    assert summary['sends'] == summary['unknown_usage_attempts'] == 1
    assert summary['unresolved_sends'] == 0 and summary['token_usage'] == {}


def test_completed_bad_output_keeps_actual_usage(plan, cli_config, monkeypatch):
    def malformed(command, **kwargs):
        Path(kwargs['log_path']).write_text(json.dumps({'type':'turn.completed',
            'usage':{'input_tokens':20,'output_tokens':10}}), encoding='utf-8')
        output = Path(command[command.index('--output-last-message') + 1])
        output.write_text('broken JSON', encoding='utf-8')
        return subprocess.CompletedProcess(command, 0, '', '')

    monkeypatch.setattr('manimind.execution_control.run_logged_process', malformed)
    with scope(plan), pytest.raises(LLMRequestError, match='codex_cli_invalid_output') as error:
        generate_json_for_role(cfg=cli_config, role_id='planner', instructions='JSON', prompt='one')
    assert error.value.metadata['usage']['output_tokens'] == 10


def test_explicit_cli_startup_rejection_allows_resume_after_fix(plan, cli_config, monkeypatch):
    from manimind.execution_control import run_logged_process

    def reject(command, **kwargs):
        return subprocess.CompletedProcess(command, 1, 'Error loading config.toml: fixture invalid config', '')

    monkeypatch.setattr('manimind.execution_control.run_logged_process', reject)
    with scope(plan), pytest.raises(LLMRequestError) as error:
        generate_json_for_role(cfg=cli_config, role_id='planner', instructions='JSON', prompt='one')
    assert error.value.rejected and error.value.metadata['status'] == 'rejected'
    monkeypatch.setattr('manimind.execution_control.run_logged_process', run_logged_process)
    with scope(plan, session='fixed'):
        result, _ = generate_json_for_role(cfg=cli_config, role_id='planner', instructions='JSON', prompt='one')
    assert result['ok']


def test_explicit_token_limit_blocks_cli_before_send(plan, cli_config, monkeypatch):
    root = Path(plan.runtime_layout.project_context_dir)
    (root / 'execution-policy.json').write_text(json.dumps({'profiles':{'html':{'output_tokens':100}}}), encoding='utf-8')
    monkeypatch.setattr('manimind.execution_control.run_logged_process', lambda *a, **k: pytest.fail('must not send'))
    with scope(plan), pytest.raises(RequestBlocked, match='codex_cli_output_limit_unsupported'):
        generate_json_for_role(cfg=cli_config, role_id='planner', instructions='JSON', prompt='one')


def test_work_list_uses_same_cli_endpoint_without_credentials(plan, monkeypatch, tmp_path):
    from manimind.production_control import work_list

    monkeypatch.setenv('CODEX_HOME', str(tmp_path))
    monkeypatch.setenv('MANIMIND_MODEL_WIRE_API', 'codex_cli')
    for name in ('OPENAI_API_KEY','MANIMIND_WORKER_API_KEY','MANIMIND_REVIEW_API_KEY'):
        monkeypatch.delenv(name, raising=False)
    work = work_list(plan, 'repair', ['s1'])
    assert work['allowed'][0]['route']['endpoint'] == load_llm_runtime_config().worker.endpoint
    assert work['pricing']['unknown_cost_sends'] > 0
