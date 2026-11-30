"""Real LangChain work loops, SQLite recovery, and candidate evidence contracts."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import Field
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from test_execution_control import plan, config, Response
from test_agent_work_references import work_state
from manimind import agent_harness as harness
from manimind import production_control as control
from manimind.execution_control import RequestBlocked, request_task, ledger_summary


def sha(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def call(name, args=None, identity=None):
    return AIMessage(content='', tool_calls=[{'id': identity or name, 'name': name, 'args': args or {}}],
                     response_metadata={'route': 'worker', 'request': {'request_id': identity or name}})


class ScriptedModel(BaseChatModel):
    replies: list[Any]
    seen: list[Any] = Field(default_factory=list)
    cursor: int = 0

    @property
    def _llm_type(self):
        return 'offline-harness-fixture'

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.seen.append(list(messages))
        if self.cursor >= len(self.replies):
            raise AssertionError('unexpected additional model request')
        reply = self.replies[self.cursor]
        self.cursor += 1
        if isinstance(reply, BaseException):
            raise reply
        return ChatResult(generations=[ChatGeneration(message=reply)])


@pytest.fixture
def worker(plan):
    folder = Path(plan.runtime_layout.output_dir) / 'manim' / 's2'
    folder.mkdir(parents=True)
    source, media, report, frame = [folder / name for name in ('scene.py', 'scene.mp4', 'scene.visual-quality.json', 'frame.png')]
    checked, renders = {}, []

    def validate(text):
        renders.append(text)
        source.write_text(text, encoding='utf-8')
        media.write_bytes(('video:' + text).encode())
        frame.write_bytes(('frame:' + text).encode())
        quality = {'status': 'pass', 'report_path': str(report), 'issues': [],
                   'samples': [{'path': str(frame), 'time_seconds': 0}],
                   'video_sha256': hashlib.sha256(media.read_bytes()).hexdigest()}
        report.write_text(json.dumps(quality), encoding='utf-8')
        checked.update(attempts=len(renders), quality=quality)

    return {'plan': plan, 'validate': validate, 'checked': checked, 'renders': renders,
            'artifacts': lambda: [str(source), str(media), str(report), str(frame)],
            'source': source, 'media': media, 'report': report, 'frame': frame}


def run(worker, *, session='origin', validate=None, source_check=None, limit=None):
    plan = worker['plan']
    with request_task(plan, session, task_id='render.s2.manim', stage='dispatch', profile='manim',
                      target='s2', dependencies='fixed-input', recipe='render'):
        return harness.run_worker_agent(cfg=config(), role_id='manim_worker', instructions='fixed rules',
            prompt='fixed task', validate=validate or worker['validate'],
            validation=lambda: dict(worker['checked']), artifacts=worker['artifacts'],
            repairable=(ValueError,), source_check=source_check, max_repair_rounds=limit)


def install(monkeypatch, replies):
    model = ScriptedModel(replies=replies)
    monkeypatch.setattr(harness, 'ControlledChatModel', lambda **kwargs: model)
    return model


def happy(text='good'):
    digest = sha(text)
    return [call('write_source', {'content': text}, 'write'),
            call('check_source', {'source_sha256': digest}, 'check'),
            call('render_candidate', {'source_sha256': digest}, 'render'),
            call('submit_candidate', {'source_sha256': digest}, 'submit')]


def test_real_loop_requires_validated_submission_and_preserves_history(worker, monkeypatch):
    model = install(monkeypatch, happy())
    checked = []
    text, meta = run(worker, source_check=lambda value: checked.append(value))
    assert text == 'good' and checked == ['good'] and worker['renders'] == ['good']
    assert meta['worker_validation']['quality']['status'] == 'pass'
    folder = Path(meta['agent_work_dir'])
    assert folder.is_relative_to(Path(worker['plan'].runtime_layout.session_context_root))
    assert (folder / 'checkpoints.sqlite3').is_file() and (folder / 'submission.json').is_file()
    assert model.cursor == 4
    assert any(isinstance(message, ToolMessage) and message.name == 'check_source' for message in model.seen[-1])
    assert not (Path(worker['plan'].runtime_layout.project_context_dir) / 'production-state.sqlite3').exists()
    events = Path(worker['plan'].runtime_layout.project_context_dir) / 'events.jsonl'
    progress = [json.loads(line) for line in events.read_text(encoding='utf-8').splitlines()]
    assert any(row['payload'].get('kind') == 'tool_started' for row in progress)
    assert any(row['payload'].get('kind') == 'candidate_submitted' for row in progress)


def test_repeated_call_id_in_new_model_turn_counts_as_new_failure(worker, monkeypatch):
    model = install(monkeypatch, [call('check_source', {'source_sha256': 'missing'}, 'same-error')
                                 for _ in range(5)] + happy())
    with pytest.raises(harness.CandidateRejected, match='agent_content_repair_limit'):
        run(worker, limit=1)
    assert model.cursor == 2
    assert worker['renders'] == []


def test_render_failure_feedback_is_seen_then_source_is_patched(worker, monkeypatch):
    def reject_bad(text):
        if text == 'bad':
            error = ValueError('visual_quality_failed:paper_fraction')
            error.quality_diagnostic = {'stage': 'visual_quality', 'issues': [
                {'metric': 'paper_fraction', 'actual': .149, 'threshold': .30}]}
            raise error
        worker['validate'](text)

    model = install(monkeypatch, [call('write_source', {'content': 'bad'}, 'write-bad'),
        call('render_candidate', {'source_sha256': sha('bad')}, 'render-bad'),
        call('patch_source', {'expected_sha256': sha('bad'), 'old': 'bad', 'new': 'good'}, 'patch'),
        call('render_candidate', {'source_sha256': sha('good')}, 'render-good'),
        call('submit_candidate', {'source_sha256': sha('good')}, 'submit')])
    text, meta = run(worker, validate=reject_bad)
    assert text == 'good' and meta['correction_rounds'] == 1
    feedback = [message for message in model.seen[2] if isinstance(message, ToolMessage)][-1]
    assert feedback.status == 'error'
    diagnostic = json.loads(feedback.content)['quality_diagnostics'][0]
    assert diagnostic['issues'][0] == {'metric': 'paper_fraction', 'actual': .149, 'threshold': .30}


def test_exhausted_render_keeps_measurements_and_report_for_the_console(worker,monkeypatch):
    from manimind.failure import failure_summary
    def reject(text):
        error=ValueError('visual_quality_failed:measured_frame')
        error.quality_diagnostic={'stage':'visual_quality','report_path':'F:/diagnostic/current.json',
            'issues':[{'time_seconds':1.25,'metrics':[{'metric':'text_units','actual':104,'threshold':70,'comparison':'<='}]}]}
        raise error
    install(monkeypatch,[call('write_source',{'content':'bad'},'write'),
                         call('render_candidate',{'source_sha256':sha('bad')},'render')])
    with pytest.raises(harness.CandidateRejected,match='agent_content_repair_limit') as caught:
        run(worker,validate=reject,limit=0)
    summary=failure_summary(caught.value)
    assert summary['category']=='html_render_failed'
    assert summary['checks'][0]['metrics'][0]['actual']==104
    assert 'F:/diagnostic/current.json' in summary['reports']


def test_stale_source_sha_returns_error_without_running_source_check(worker, monkeypatch):
    checked = []
    model = install(monkeypatch, [call('write_source', {'content': 'good'}, 'write'),
        call('check_source', {'source_sha256': 'stale'}, 'stale-check'),
        *happy()[1:]])
    run(worker, source_check=lambda value: checked.append(value))
    assert checked == ['good']
    assert 'candidate_source_changed_or_missing' in model.seen[2][-1].content


@pytest.mark.parametrize('bad_call', [call('missing_tool', {}, 'unknown'),
    call('write_source', {'content': 7}, 'wrong-type')])
def test_framework_tool_errors_respect_zero_correction_limit(worker, monkeypatch, bad_call):
    model = install(monkeypatch, [bad_call])
    with pytest.raises(harness.CandidateRejected, match='agent_content_repair_limit'):
        run(worker, limit=0)
    assert model.cursor == 1 and worker['renders'] == []


@pytest.mark.parametrize('reply', [AIMessage(content='finished'), AIMessage(content='', invalid_tool_calls=[
    {'id': 'broken', 'name': 'write_source', 'args': '{broken', 'error': 'bad JSON', 'type': 'invalid_tool_call'}])])
def test_text_or_invalid_tool_arguments_cannot_replace_submission(worker, monkeypatch, reply):
    model = install(monkeypatch, [reply, *happy()])
    text, meta = run(worker)
    assert text == 'good' and meta['correction_rounds'] == 1
    assert model.cursor == 5
    assert any('工具协议未通过' in str(message.content) for message in model.seen[1])


def test_submission_before_render_is_rejected_and_does_not_approve(worker, monkeypatch):
    model = install(monkeypatch, [call('write_source', {'content': 'good'}, 'write'),
        call('submit_candidate', {'source_sha256': sha('good')}, 'early-submit'),
        call('render_candidate', {'source_sha256': sha('good')}, 'render'),
        call('submit_candidate', {'source_sha256': sha('good')}, 'submit')])
    text, meta = run(worker)
    assert text == 'good'
    assert 'render_and_quality_required_before_submission' in model.seen[2][-1].content
    assert 'approve' not in json.loads((Path(meta['agent_work_dir']) / 'submission.json').read_text())


def test_submission_must_be_alone_in_a_tool_batch(worker, monkeypatch):
    mixed = AIMessage(content='', tool_calls=[
        {'id': 'mixed-submit', 'name': 'submit_candidate', 'args': {'source_sha256': sha('good')}},
        {'id': 'mixed-write', 'name': 'write_source', 'args': {'content': 'better', 'expected_sha256': sha('good')}}])
    model = install(monkeypatch, [*happy()[:3], mixed,
        call('render_candidate', {'source_sha256': sha('better')}, 'render-better'),
        call('submit_candidate', {'source_sha256': sha('better')}, 'submit-better')])
    text, _ = run(worker)
    assert text == 'better' and worker['renders'] == ['good', 'better']
    errors = [message for message in model.seen[-1]
              if isinstance(message, ToolMessage) and message.tool_call_id == 'mixed-submit']
    assert errors and errors[0].status == 'error'


def test_completed_submission_reuses_only_hash_bound_artifacts(worker, monkeypatch):
    install(monkeypatch, happy())
    first, meta = run(worker)
    monkeypatch.setattr(harness, 'ControlledChatModel', lambda **kwargs: (_ for _ in ()).throw(AssertionError('must not call model')))
    second, reused = run(worker)
    assert first == second and worker['renders'] == ['good']
    assert reused['request']['cache_hit'] and reused['request']['new_sends'] == 0
    worker['media'].write_bytes(b'tampered')
    install(monkeypatch, [call('render_candidate', {'source_sha256': sha('good')}, 'repair-render'),
                         call('submit_candidate', {'source_sha256': sha('good')}, 'repair-submit')])
    repaired, _ = run(worker)
    assert repaired == 'good' and worker['renders'] == ['good', 'good']


@pytest.mark.parametrize('tamper', [False, True])
def test_completed_tool_receipt_recovery_checks_message_identity(worker, monkeypatch, tamper):
    write = harness._write_json
    recorded = []

    def crash_after_receipt(path, value):
        write(path, value)
        if (not recorded and Path(path).parent.name == 'tools' and value.get('status') == 'completed'
                and value.get('call', {}).get('name') == 'render_candidate'):
            recorded.append(Path(path))
            raise RuntimeError('fixture exit after durable render receipt')

    monkeypatch.setattr(harness, '_write_json', crash_after_receipt)
    install(monkeypatch, happy())
    with pytest.raises(RuntimeError, match='fixture exit after durable render receipt'):
        run(worker)
    assert worker['renders'] == ['good']
    monkeypatch.setattr(harness, '_write_json', write)
    if tamper:
        receipt = json.loads(recorded[0].read_text(encoding='utf-8'))
        receipt['message']['tool_call_id'] = 'different-call'
        write(recorded[0], receipt)
        install(monkeypatch, [])
        with pytest.raises(RequestBlocked, match='tool_receipt'):
            run(worker)
    else:
        install(monkeypatch, [happy()[-1]])
        text, _ = run(worker)
        assert text == 'good' and worker['renders'] == ['good']


def test_new_console_resumes_original_short_term_work_without_repeating_render(worker, monkeypatch):
    plan = worker['plan']
    state = work_state(plan)
    control.prepare_agent_work_refs(plan, state)
    plan.production_context = state
    first_model = install(monkeypatch, [*happy()[:3], RuntimeError('fixture request failed after render')])
    try:
        with pytest.raises(RuntimeError, match='fixture request failed'):
            run(worker)
        assert worker['renders'] == ['good'] and first_model.cursor == 4
        refs = deepcopy(state['agent_work_refs'])
        state['session_id'] = 'reopened'
        control.prepare_agent_work_refs(plan, state)
        second_model = install(monkeypatch, [happy()[-1]])
        text, meta = run(worker, session='reopened')
        assert text == 'good' and worker['renders'] == ['good']
        assert state['agent_work_refs'] == refs
        assert 'origin' in Path(meta['agent_work_dir']).parts
        assert second_model.cursor == 1
    finally:
        plan.production_context = None


@pytest.mark.parametrize('rework', [False, True])
def test_real_worker_prompt_resumes_after_progress_and_rework_source_changes(worker, monkeypatch, rework):
    from manimind.models import PipelineStage, TaskStatus
    from manimind.prompt_system import build_prompt_bundle, manim_generate_recipe
    from manimind.worker_adapters import ManimWorkerAdapter, WorkerRunResult, _controlled_worker

    plan = worker['plan']
    task = next(item for item in plan.execution_tasks if item.id == 'render.s2.manim')
    segment = next(item for item in plan.segments if item.id == 's2')
    adapter = ManimWorkerAdapter()
    state = work_state(plan)
    if rework:
        state['revisions']['s2'] = 1
        worker['source'].write_text('old approved source', encoding='utf-8')
    control.prepare_agent_work_refs(plan, state)
    plan.production_context = state
    prompts, previous_sources = [], []
    monkeypatch.setattr('manimind.production_quality.require_media_quality', lambda evidence: None)

    @_controlled_worker
    def actual_worker(*, plan, segment, task, session_id, shared_context):
        payload = adapter._scene_payload(plan=plan, segment=segment, task=task,
                                         scene_class='SegmentS2Scene', shared_context=shared_context)
        previous_sources.append(payload['current_source'])
        bundle = build_prompt_bundle(plan=plan, session_id=session_id, role_id=task.owner_role,
            stage=PipelineStage.DISPATCH, recipe=manim_generate_recipe(backend=adapter.backend), payload=payload)
        prompts.append(bundle.user_prompt)
        text, meta = harness.run_worker_agent(cfg=config(), role_id=task.owner_role,
            instructions=bundle.system_prompt, prompt=bundle.user_prompt,
            validate=worker['validate'], validation=lambda: dict(worker['checked']),
            artifacts=worker['artifacts'], repairable=(ValueError,))
        return WorkerRunResult(task.owner_role, segment.id, text, worker['artifacts'](), meta)

    try:
        install(monkeypatch, [*happy()[:3], RuntimeError('fixture rejected after durable render')])
        with pytest.raises(RuntimeError, match='fixture rejected'):
            actual_worker(plan=plan, segment=segment, task=task, session_id='origin', shared_context={})
        task.status, task.blocked_reason, task.blocked_at = TaskStatus.IN_PROGRESS, 'fixture failure', 'later'
        state['session_id'] = 'reopened'
        control.prepare_agent_work_refs(plan, state)
        model = install(monkeypatch, [happy()[-1]])
        result = actual_worker(plan=plan, segment=segment, task=task, session_id='reopened', shared_context={})
        assert result.summary == 'good' and worker['renders'] == ['good'] and model.cursor == 1
        assert prompts[0] == prompts[1]
        assert previous_sources == ['old approved source' if rework else None] * 2
        assert 'origin' in Path(result.metadata['agent_work_dir']).parts
        assert any(isinstance(message, ToolMessage) and message.name == 'render_candidate'
                   for message in model.seen[0])
    finally:
        plan.production_context = None


def test_started_render_without_durable_result_is_not_blindly_repeated(worker, monkeypatch):
    effects = []

    def uncertain(text):
        effects.append(text)
        raise RequestBlocked('fixture interrupted tool')

    install(monkeypatch, happy()[:3])
    with pytest.raises(RequestBlocked, match='fixture interrupted tool'):
        run(worker, validate=uncertain)
    install(monkeypatch, [])
    with pytest.raises(RequestBlocked, match='tool_result_unknown'):
        run(worker, validate=uncertain)
    assert effects == ['good']


def test_stop_request_prevents_tool_side_effect(worker, monkeypatch):
    stop = Path(worker['plan'].runtime_layout.project_context_dir) / 'stop-requested'

    class StopBeforeTool(ScriptedModel):
        def _generate(self, messages, **kwargs):
            stop.parent.mkdir(parents=True, exist_ok=True)
            stop.write_text('stop', encoding='utf-8')
            return super()._generate(messages, **kwargs)

    model = StopBeforeTool(replies=happy())
    monkeypatch.setattr(harness, 'ControlledChatModel', lambda **kwargs: model)
    with pytest.raises(RequestBlocked, match='execution_stop_requested'):
        run(worker)
    assert worker['renders'] == [] and not worker['source'].exists()


def test_evidence_reader_cannot_read_an_unrelated_file(worker, monkeypatch, tmp_path):
    private = tmp_path / 'unrelated.json'
    private.write_text('{"private":"not-for-model"}', encoding='utf-8')
    model = install(monkeypatch, [call('read_evidence', {'path': str(private)}, 'bad-read'), *happy()])
    run(worker)
    feedback = model.seen[1][-1]
    assert feedback.status == 'error' and 'evidence_path_not_allowed' in feedback.content
    assert 'not-for-model' not in feedback.content


def test_real_transport_requests_are_ledgered_and_have_noncredential_evidence(worker, monkeypatch):
    captures = []
    steps = [happy()[0], happy()[2], happy()[3]]

    def send(req, timeout):
        captures.append(json.loads(req.data))
        reply = steps[len(captures) - 1].tool_calls[0]
        return Response({'id': 'request-' + str(len(captures)), 'choices': [{'message': {'content': '',
            'tool_calls': [{'id': reply['id'], 'type': 'function', 'function': {'name': reply['name'],
                'arguments': json.dumps(reply['args'])}}]}}], 'usage': {'prompt_tokens': 10, 'completion_tokens': 4}})

    monkeypatch.setattr('manimind.llm_client.request.urlopen', send)
    text, meta = run(worker)
    assert text == 'good' and len(captures) == 3
    assert ledger_summary(Path(worker['plan'].runtime_layout.project_context_dir))['sends'] == 3
    records = sorted((Path(meta['agent_work_dir']) / 'requests').glob('*.json'))
    assert len(records) == 3
    for path in records:
        data = json.loads(path.read_text(encoding='utf-8'))
        assert data['payload']['messages'] and data['payload']['tools']
        assert 'Authorization' not in path.read_text(encoding='utf-8')
        assert config().worker.api_key not in path.read_text(encoding='utf-8')
