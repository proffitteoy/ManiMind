"""Codex exec transport with real subprocesses, the request ledger and LangChain tools."""
from dataclasses import replace
import base64
import json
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
    envelope = {'content':'', 'tool_calls':[{'id':'call-one', 'name':'inspect_candidate', 'arguments':'{"name":"中文候选"}'}]}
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


def test_actual_image_bytes_are_attached_and_kept_out_of_prompt(plan, cli_config):
    raw = b'fixture-image-bytes'
    images = [{'data_url': 'data:image/png;base64,' + base64.b64encode(raw).decode()}]
    with scope(plan):
        result, meta = generate_json_for_role(cfg=cli_config, role_id='reviewer',
                                             instructions='审核图片', prompt='图中是否合格？', images=images)
    assert result['images'] == 1 and meta['request']['image_count'] == 1
    image = next(Path(plan.runtime_layout.session_context_root).glob('*/codex-requests/*/*/image-1.png'))
    assert image.read_bytes() == raw
    assert 'data:image/' not in (image.parent / 'prompt.txt').read_text(encoding='utf-8')


@pytest.mark.parametrize('failure', ['timeout', 'exit', 'incomplete'])
def test_unknown_cli_result_is_never_resent(plan, cli_config, monkeypatch, failure):
    sends = []

    def fail(command, **kwargs):
        sends.append(command)
        if failure == 'timeout':
            raise subprocess.TimeoutExpired(command, 1)
        Path(kwargs['log_path']).write_text('', encoding='utf-8')
        return subprocess.CompletedProcess(command, 1 if failure == 'exit' else 0, 'fixture error', '')

    monkeypatch.setattr('manimind.execution_control.run_logged_process', fail)
    with scope(plan), pytest.raises(LLMRequestError):
        generate_json_for_role(cfg=cli_config, role_id='planner', instructions='JSON', prompt='one')
    with scope(plan, session='new'), pytest.raises(RequestBlocked, match='unknown'):
        generate_json_for_role(cfg=cli_config, role_id='planner', instructions='JSON', prompt='changed')
    assert len(sends) == 1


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
