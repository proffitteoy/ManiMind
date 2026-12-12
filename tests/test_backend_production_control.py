
from manimind import role_executor
import pytest

pytest.importorskip('fastapi')
from fastapi import HTTPException
from test_execution_control import plan
from test_production_control import write


def test_api_cannot_finalize_or_skip_checkpoints(plan,monkeypatch):
    from backend.api import execution
    monkeypatch.setattr(execution,'resolve_manifest_payload',lambda **_: {})
    monkeypatch.setattr(execution,'build_plan_from_manifest_payload',lambda _:plan)
    monkeypatch.setattr('manimind.role_executor.load_llm_runtime_config',lambda:pytest.fail('must not start models'))
    with pytest.raises(HTTPException) as error:
        execution.execute_finalize(execution.FinalizeRequest(manifest={}))
    assert error.value.status_code==409
    result=execution.execute_rerun(execution.RerunRequest(manifest={},runner_name='dispatch',segment_id='s1'))
    assert result['result']['action']=='facts'


@pytest.mark.parametrize('reserved', ['plan', 'action', 'checkpoint_id', 'target_version', 'session_id', 'source_manifest', 'decision', '_automatic'])
def test_command_payload_rejects_reserved_keys_before_project_lookup(monkeypatch, reserved):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from backend.api import common, execution

    lookups = []
    def inert_project(project_id):
        lookups.append(project_id)
        return object()
    monkeypatch.setattr(common, 'plan_for_project', inert_project)
    app = FastAPI()
    app.include_router(execution.router, prefix='/api/projects')
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.post('/api/projects/fixture/production/commands', json={
            'action': 'continue', 'checkpoint_id': 'fixture', 'target_version': 'fixture',
            'payload': {reserved: 'ordinary invalid input'}})
    assert response.status_code == 422
    assert 'reserved_command_payload_keys:' + reserved in response.text
    assert lookups == []


def test_api_and_cli_core_share_the_same_approval_state(plan,monkeypatch):
    from backend.api import execution,reviews
    for module in (execution,reviews):
        monkeypatch.setattr(module,'resolve_manifest_payload',lambda **_: {})
        monkeypatch.setattr(module,'build_plan_from_manifest_payload',lambda _:plan)
    for key in ('research.summary','glossary','formula.catalog','style.guide'):
        write(plan,key,{'value':'candidate'})
    from test_executor_review_flow import _install_executor_stubs
    _install_executor_stubs(monkeypatch)
    result=execution.execute_run_to_review(execution.RunToReviewRequest(manifest={},session_id='api'))
    assert result['result']['checkpoint']=='script'
    from manimind.production_control import status
    current=status(plan)
    reply=reviews.submit_review_decision(reviews.ReviewDecisionRequest(manifest={},session_id='another-session',
        decision='approve',checkpoint='script',binding=current['binding']))
    assert reply['result']['action']=='audio' and status(plan)['status']=='ready'


def test_api_rework_preview_is_read_only_and_scoped_to_physical_shot(plan,monkeypatch):
    from backend.api import reviews
    from manimind.production_control import state_path
    state_path(plan).unlink()
    monkeypatch.setattr(reviews,'resolve_manifest_payload',lambda **_: {})
    monkeypatch.setattr(reviews,'build_plan_from_manifest_payload',lambda _:plan)
    write(plan,'storyboard.master',{'swiss_shots':[{'segment_id':'s1','shot_id':'target-shot'}]})
    preview=reviews.preview_rework(reviews.ReviewDecisionRequest(manifest={},decision='return',
        checkpoint='final',segment_id='s1',shot_id='target-shot'))
    assert preview['work_list']['totals']['estimated_sends']==4 and preview['physical_shot']=='target-shot'
    assert preview['work_list']['totals']['max_sends'] is None
    assert not state_path(plan).exists()


def _saved_graph_with_stale_caller(plan, *, complete=False, checkpoint='final'):
    from manimind.models import PipelineStage, TaskStatus
    from manimind.production_control import load_control
    from manimind.production_graph import update

    for task in plan.execution_tasks:
        if complete or task.stage in {PipelineStage.INGEST, PipelineStage.SUMMARIZE}:
            task.status = TaskStatus.COMPLETED
        elif checkpoint == 'final' and task.stage in {PipelineStage.PLAN, PipelineStage.DISPATCH}:
            task.status = TaskStatus.COMPLETED
        elif checkpoint == 'final' and task.id == 'review.outputs':
            task.status = TaskStatus.IN_PROGRESS
    state = load_control(plan)
    state.update(status='complete' if complete else 'waiting_for_human', action='delivery' if complete else checkpoint,
                 checkpoint=checkpoint, next_action='delivery' if checkpoint == 'final' else 'audio',
                 session_id='persisted-origin', targets=[], active_work=None, binding='synthetic-binding',
                 task_results=[task.to_dict() for task in plan.execution_tasks])
    if complete:
        state['delivery'] = {'asset_manifest': 'saved-delivery.json', 'current_stage': 'done'}
    update(plan, state)
    for task in plan.execution_tasks:
        task.status = TaskStatus.PENDING
    plan.current_stage = PipelineStage.PRESTART


@pytest.mark.parametrize('entry', ['run', 'rerun', 'finalize'])
def test_legacy_execution_api_envelope_uses_saved_graph_not_new_plan(plan, monkeypatch, entry):
    from backend.api import execution
    from manimind.production_control import status
    from manimind.production_graph import snapshot
    _saved_graph_with_stale_caller(plan, complete=entry == 'finalize')
    monkeypatch.setattr(execution, 'resolve_manifest_payload', lambda **_: {})
    monkeypatch.setattr(execution, 'build_plan_from_manifest_payload', lambda _: plan)
    monkeypatch.setattr(role_executor, 'load_llm_runtime_config', lambda: pytest.fail('a saved stop must not produce work'))
    before = snapshot(plan).config
    if entry == 'run':
        reply = execution.execute_run_to_review(execution.RunToReviewRequest(manifest={}, session_id='reopened'))
    elif entry == 'rerun':
        reply = execution.execute_rerun(execution.RerunRequest(manifest={}, runner_name='review', session_id='reopened'))
    else:
        reply = execution.execute_finalize(execution.FinalizeRequest(manifest={}, session_id='reopened'))
    current = status(plan)
    assert reply['current_stage'] == current['current_stage'] == ('done' if entry == 'finalize' else 'review')
    assert reply['execution_tasks'] == current['task_results']
    assert any(task['status'] == 'completed' for task in reply['execution_tasks'])
    assert snapshot(plan).config == before
    if entry != 'finalize':
        assert reply['result']['session_id'] == 'persisted-origin'
        assert reply['execution_tasks'] == reply['result']['task_results']


@pytest.mark.parametrize('entry', ['run-to-review', 'finalize'])
def test_legacy_cli_envelope_uses_saved_graph_not_new_plan(plan, monkeypatch, capsys, entry):
    import json
    import sys
    from manimind import main
    from manimind.production_control import status
    _saved_graph_with_stale_caller(plan, complete=entry == 'finalize')
    monkeypatch.setenv('MANIMIND_PROGRESS_LOG', '0')
    monkeypatch.setattr(main, '_build_plan_model_from_manifest', lambda _: plan)
    monkeypatch.setattr(sys, 'argv', ['manimind', entry, 'unused.json', '--session-id', 'reopened'])
    monkeypatch.setattr(role_executor, 'load_llm_runtime_config', lambda: pytest.fail('a saved stop must not produce work'))
    main.main()
    reply = json.loads(capsys.readouterr().out)
    assert reply['execution_tasks'] == status(plan)['task_results']
    assert any(task['status'] == 'completed' for task in reply['execution_tasks'])


@pytest.mark.parametrize('entry', ['tasks', 'event'])
def test_task_and_message_api_stage_matches_saved_graph(plan, monkeypatch, entry):
    from backend.api import events, tasks
    from manimind.models import EventType, PipelineStage
    from manimind.production_control import status
    _saved_graph_with_stale_caller(plan)
    module = tasks if entry == 'tasks' else events
    monkeypatch.setattr(module, 'build_plan_from_manifest_payload', lambda _: plan)
    if entry == 'tasks':
        reply = tasks.list_tasks(tasks.TaskListRequest(manifest={}))
        assert reply['execution_tasks'] == status(plan)['task_results']
    else:
        reply = events.append_agent_message(events.AgentMessageRequest(
            manifest={}, event_type=EventType.WORKER_PROGRESS, role_id='coordinator', stage=PipelineStage.PLAN,
            payload={'progress_label': 'retained message'}, session_id='reopened'))
        assert reply['event_type'] == 'worker.progress'
    assert reply['current_stage'] == status(plan)['current_stage'] == 'review'


def test_review_api_envelope_uses_post_decision_graph_view(plan, monkeypatch):
    from backend.api import reviews
    from manimind.production_control import status
    _saved_graph_with_stale_caller(plan, checkpoint='script')
    monkeypatch.setattr(reviews, 'resolve_manifest_payload', lambda **_: {})
    monkeypatch.setattr(reviews, 'build_plan_from_manifest_payload', lambda _: plan)
    reply = reviews.submit_review_decision(reviews.ReviewDecisionRequest(
        manifest={}, session_id='reopened', decision='return', checkpoint='script', reason='保留材料并返修讲稿'))
    current = status(plan)
    assert reply['current_stage'] == current['current_stage'] == 'plan'
    assert reply['execution_tasks'] == current['task_results'] == reply['result']['task_results']


def test_review_cli_stage_uses_post_decision_graph_view(plan, monkeypatch, capsys):
    import json
    import sys
    from manimind import main
    from manimind.production_control import status
    _saved_graph_with_stale_caller(plan, checkpoint='script')
    monkeypatch.setenv('MANIMIND_PROGRESS_LOG', '0')
    monkeypatch.setattr(main, '_build_plan_model_from_manifest', lambda _: plan)
    monkeypatch.setattr(sys, 'argv', ['manimind', 'human-review', 'unused.json', 'return',
                                    '--checkpoint', 'script', '--reason', '保留材料并返修讲稿'])
    main.main()
    reply = json.loads(capsys.readouterr().out)
    assert reply['current_stage'] == status(plan)['current_stage'] == 'plan'


def test_finalize_rejects_retired_voice_option_before_loading_project(monkeypatch):
    from backend.api import execution
    monkeypatch.setattr(execution, 'resolve_manifest_payload',
                        lambda **_: pytest.fail('retired option must not load or migrate a project'))
    with pytest.raises(HTTPException) as error:
        execution.execute_finalize(execution.FinalizeRequest(
            manifest_path='not-read.json', tts_provider='f5_tts'))
    assert error.value.status_code == 400
    assert 'finalize_tts_provider_retired' in error.value.detail


@pytest.mark.parametrize('brief', [None, {}, {'central_question': '问题'}, 'invalid'])
def test_new_project_creation_requires_a_complete_brief_without_writes(tmp_path, monkeypatch, brief):
    import asyncio
    from backend.api import inputs
    monkeypatch.setattr(inputs, 'repo_root', lambda: tmp_path)
    with pytest.raises(HTTPException) as error:
        asyncio.run(inputs.create_project({'project_id': 'new-project', 'title': '新视频', 'creative_brief': brief}))
    assert error.value.status_code == 400
    assert 'creative_brief' in error.value.detail
    assert not list(tmp_path.iterdir())


def test_new_project_creation_persists_the_human_goal_and_cannot_overwrite_an_existing_project(tmp_path, monkeypatch):
    import asyncio
    import json
    from backend.api import inputs
    from manimind.workflow import build_project_plan_from_manifest
    from manimind.production_control import load_control
    from manimind.bootstrap import build_runtime_layout
    monkeypatch.setattr(inputs, 'repo_root', lambda: tmp_path)
    monkeypatch.setattr('manimind.workflow.build_runtime_layout', lambda project: build_runtime_layout(project, root=tmp_path))
    brief = {'central_question': '为什么观察多个尺度？', 'communication_goal': '理解环的持续性'}
    body = {'project_id': 'new-project', 'title': '新视频', 'creative_brief': brief}
    result = asyncio.run(inputs.create_project(body))
    manifest = tmp_path / result['manifest_path']
    original = manifest.read_bytes()
    assert json.loads(original)['source_bundle']['creative_brief'] == brief
    assert json.loads(original)['speech_policy'] == {'math_language': 'zh-CN'}
    assert build_project_plan_from_manifest(result['manifest']).speech_policy == {'math_language': 'zh-CN'}
    assert load_control(build_project_plan_from_manifest(result['manifest']))['narrative_first_required'] is True
    with pytest.raises(HTTPException) as error:
        asyncio.run(inputs.create_project({**body, 'title': '不能覆盖旧项目'}))
    assert error.value.status_code == 409 and manifest.read_bytes() == original


@pytest.mark.parametrize('policy', [None, {'math_language': 'unknown'}])
def test_new_project_rejects_invalid_speech_policy_without_saving_manifest(tmp_path, monkeypatch, policy):
    import asyncio
    from backend.api import inputs
    monkeypatch.setattr(inputs, 'repo_root', lambda: tmp_path)
    body = {'project_id': 'invalid-speech', 'title': '新视频', 'speech_policy': policy,
            'creative_brief': {'central_question': '为什么观察多个尺度？', 'communication_goal': '理解环的持续性'}}
    with pytest.raises(HTTPException) as error:
        asyncio.run(inputs.create_project(body))
    assert error.value.status_code == 400 and 'invalid_speech_policy' in error.value.detail
    assert not (tmp_path/'configs/invalid-speech.json').exists()
