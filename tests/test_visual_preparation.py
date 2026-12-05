"""Remote drafts share frozen admission but never execute media or edit narration."""
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from copy import deepcopy
import json
from pathlib import Path
import threading
from types import SimpleNamespace

import pytest

from test_execution_control import plan, config
from manimind import visual_preparation as preparation, production_control as control, role_executor, llm_client
from manimind.artifact_store import read_project_output, write_project_output
from manimind.execution_control import execute_request, ledger_summary, RequestBlocked


@pytest.fixture
def drafting(plan, monkeypatch):
    monkeypatch.delenv('MANIMIND_VISUAL_PREPARATION', raising=False)
    cfg = config()
    monkeypatch.setattr(role_executor, 'load_llm_runtime_config', lambda: cfg)
    monkeypatch.setattr(llm_client, 'load_llm_runtime_config', lambda **_: cfg)
    for key in ('research.summary', 'glossary', 'formula.catalog'):
        write_project_output(plan, key, {'items': []})
    script = {'full_narration': ''.join(segment.narration for segment in plan.segments),
              'script_outline': [{'segment_id': segment.id, 'narration': segment.narration} for segment in plan.segments],
              'production_quality': {'human_authority': {'decision': 'use_exact_text'}}}
    write_project_output(plan, 'narration.script', script)
    state = control.load_control(plan)
    state.update(status='running', action='audio', session_id='preparation-test')
    plan.production_context = state
    state['active_work'] = control.work_list(plan, 'audio')
    calls = []
    response = {'units': [{'segment_id': segment.id, 'renderer': segment.modality.value,
        'visual_plan': '保持同一对象，展示本段的构造。', 'code_draft': 'raise AssertionError("draft must not execute")',
        'assets': [{'id': 'draft', 'svg': '<svg xmlns="http://www.w3.org/2000/svg"><circle r="1"/></svg>'}]
        } for segment in plan.segments]}
    def send():
        calls.append('remote')
        return {'reply': deepcopy(response)}
    def generate(*, cfg, role_id, instructions, prompt, validate, **kwargs):
        assert role_id == 'coordinator'
        route = cfg.route_for_role(role_id)
        result = execute_request(payload={'model': route.model, 'prompt': prompt}, route=route.route_name,
            endpoint=route.endpoint, send=send)
        return validate(result['reply']), {'request': result['_control']}
    monkeypatch.setattr(role_executor, 'generate_json_for_role', generate)
    return plan, calls, response


def test_default_preparation_is_frozen_remote_work_and_exactly_reused(drafting, monkeypatch):
    plan, calls, _ = drafting
    assert preparation.enabled()
    work = plan.production_context['active_work']
    row = next(row for row in work['allowed'] if row['task_id'] == 'plan.visual-preparation')
    assert row['recipes'] == ['visual-preparation'] and work['visual_preparation']['enabled']
    assert 'stream_candidates' not in work
    script_path = next(Path(plan.runtime_layout.project_context_dir).glob('artifacts/*.narration.script.json'))
    before = script_path.read_bytes()
    preparation.prepare(plan, 'first')
    result = preparation.read_preparation(plan)
    assert len(result['units']) == 2 and result['status'] == 'draft'
    assert not (Path(plan.runtime_layout.project_context_dir)/'production-state.sqlite3').exists()
    assert not read_project_output(plan, 'storyboard.master')
    assert script_path.read_bytes() == before
    assert ledger_summary(Path(plan.runtime_layout.project_context_dir), read_only=True)['sends'] == 1
    assert preparation.prepare(plan, 'reopened')['reference'] == result['reference']
    assert calls == ['remote']
    assert all(Path(asset['path']).is_file() for unit in result['units'] for asset in unit['assets'])
    assert preparation.reference(plan)['units'][0].get('code_draft') is None
    entry = {'modality': 'html', 'text_spans': [{'start_char': 0, 'end_char': 2}]}
    reference = preparation.reference(plan, entry)
    assert len(reference['units']) == 1 and 'draft must not execute' in reference['units'][0]['code_draft']
    assert 'untimed_reference_only' in reference['scope']
    from manimind.prompt_system import build_prompt_bundle, html_worker_recipe
    from manimind.models import PipelineStage
    bundle = build_prompt_bundle(plan=plan, session_id='formal', role_id='html_worker', stage=PipelineStage.DISPATCH,
        recipe=html_worker_recipe(), payload={'storyboard_entry': entry, 'current_source': 'keep-current-source'})
    assert 'visual_preparation' in bundle.user_prompt and 'draft must not execute' in bundle.user_prompt
    assert 'keep-current-source' in bundle.user_prompt


@pytest.mark.parametrize('change', ['manuscript', 'source', 'visual_rules', 'code', 'asset'])
def test_stale_drafts_never_reach_formal_consumers(drafting, monkeypatch, change):
    plan, _, _ = drafting
    preparation.prepare(plan, 'one')
    result = preparation.read_preparation(plan)
    if change == 'manuscript':
        script = read_project_output(plan, 'narration.script')
        script['full_narration'] += '用户新改稿。'
        write_project_output(plan, 'narration.script', script)
    elif change == 'source':
        Path(plan.source_bundle.paper_path).write_text('来源已变化。', encoding='utf-8')
    elif change == 'visual_rules':
        monkeypatch.setattr('manimind.production_assets.visual_bindings', lambda: {'changed': 'new-style'})
    elif change == 'code':
        Path(result['units'][0]['code_path']).write_text('changed', encoding='utf-8')
    else:
        Path(result['units'][0]['assets'][0]['path']).write_text('changed', encoding='utf-8')
    assert preparation.read_preparation(plan) == {}
    assert preparation.reference(plan) == {} and preparation.input_files(plan) == {}


@pytest.mark.parametrize('change', ['timing', 'narration', 'missing_segment', 'bad_asset'])
def test_remote_reply_cannot_become_a_measured_plan_or_rewrite(drafting, change):
    plan, _, response = drafting
    if change == 'timing': response['units'][0]['start_sample'] = 0
    if change == 'narration': response['units'][0]['narration'] = '替换人工稿。'
    if change == 'missing_segment': response['units'].pop()
    if change == 'bad_asset': response['units'][0]['assets'][0]['id'] = '../outside'
    with pytest.raises(ValueError, match='visual_preparation_'):
        preparation.prepare(plan, 'one')
    assert not read_project_output(plan, 'visual.preparation')
    assert not read_project_output(plan, 'storyboard.master')


def test_remote_drafting_requires_current_authorization_and_a_remote_route(drafting, monkeypatch):
    plan, calls, _ = drafting
    plan.production_context['active_work'].pop('visual_preparation')
    with pytest.raises(ValueError, match='not_authorized'): preparation.prepare(plan, 'one')
    plan.production_context['active_work']['visual_preparation'] = {'enabled': True}
    cfg = config()
    cfg.worker.base_url = 'http://127.0.0.1:8000/v1'
    monkeypatch.setattr(role_executor, 'load_llm_runtime_config', lambda: cfg)
    with pytest.raises(ValueError, match='requires_remote_model'): preparation.prepare(plan, 'one')
    assert not calls


def test_unknown_preparation_does_not_purchase_another_send(drafting, monkeypatch):
    plan, _, _ = drafting
    sends = []
    def fail(**kwargs):
        def unknown():
            sends.append('sent')
            raise OSError('provider outcome unknown')
        route = kwargs['cfg'].route_for_role(kwargs['role_id'])
        return execute_request(payload={'model': route.model}, route=route.route_name, endpoint=route.endpoint, send=unknown)
    monkeypatch.setattr(role_executor, 'generate_json_for_role', fail)
    with pytest.raises(OSError): preparation.prepare(plan, 'one')
    with pytest.raises(RequestBlocked, match='unknown'): preparation.prepare(plan, 'reopened')
    assert sends == ['sent']


def test_remote_preparation_preserves_context_and_does_not_block_audio_body(drafting, monkeypatch):
    plan, _, _ = drafting
    context = ContextVar('preparation-test')
    context.set('original-audio-context')
    started, finished = threading.Event(), threading.Event()
    def remote(*args):
        assert context.get() == 'original-audio-context'
        started.set()
        assert finished.wait(3)
    monkeypatch.setattr(preparation, 'prepare', remote)
    with preparation.during_audio(plan, 'one'):
        assert started.wait(3)
        finished.set()


def test_actual_audio_stage_runs_asr_only_after_tts_exits(drafting, monkeypatch):
    import wave
    from manimind.stages import audio
    from manimind import tts
    plan, _, _ = drafting
    root = Path(plan.runtime_layout.project_context_dir)
    write_project_output(plan, 'narration.script', {**read_project_output(plan, 'narration.script'), 'narrative_contract': {}})
    # Freeze the changed test input before starting either task.
    plan.production_context['active_work'] = control.work_list(plan, 'audio')
    events = []
    prepared = threading.Event()
    def remote(*args):
        events.append('remote-preparation')
        prepared.set()
    def synthesize(job):
        assert prepared.wait(3)
        events.append('tts-start')
        with wave.open(job.output_path, 'wb') as stream:
            stream.setnchannels(1); stream.setsampwidth(2); stream.setframerate(100)
            stream.writeframes(b'\0\0'*100)
        events.append('tts-exit')
        return job.output_path
    def analyze(*args, **kwargs):
        assert events[-1] == 'tts-exit'
        events.append('asr')
        return {**kwargs['timing'], 'alignment_status': 'partial'}
    def prosody(p, session, rows, cfg):
        (root/'narration-prosody.json').write_text('{}', encoding='utf-8')
        return {'tts_text': ''.join(row['narration'] for row in rows)}
    (root/'spoken-narration.json').write_text('{}', encoding='utf-8')
    monkeypatch.setenv('MANIMIND_TTS_PROVIDER', 'powershell_sapi')
    monkeypatch.setenv('MANIMIND_AUDIO_TRANSCRIPT_COMMAND', '["offline", "{audio}", "{output}"]')
    monkeypatch.setenv('MANIMIND_STREAM_AUDIO', '1')  # No longer enables local prefix ASR/rendering.
    monkeypatch.setattr(preparation, 'prepare', remote)
    monkeypatch.setattr('manimind.production_quality.require_preproduction', lambda *args: None)
    monkeypatch.setattr('manimind.production_quality.require_audio_timing', lambda *args: None)
    monkeypatch.setattr('manimind.audio_timeline.build_timeline', lambda *args: None)
    monkeypatch.setattr(audio, 'prepare_spoken_narration', lambda p, s, rows, cfg: rows)
    monkeypatch.setattr(audio, 'prepare_narration_prosody', prosody)
    monkeypatch.setattr(audio, 'analyze_complete_audio', analyze)
    monkeypatch.setattr(tts, 'build_tts_adapter', lambda *args: SimpleNamespace(synthesize=synthesize))
    monkeypatch.setattr('manimind.streaming_audio.run_streamed_take', lambda *args: pytest.fail('no local prefix work during TTS'))
    audio.run_audio_action(plan, plan.production_context)
    assert events == ['remote-preparation', 'tts-start', 'tts-exit', 'asr']


def test_unknown_audio_request_blocks_before_remote_visual_preparation(drafting,monkeypatch):
    from manimind.execution_control import request_task
    from manimind.stages import audio
    plan,calls,_=drafting
    route=next(r['route'] for r in plan.production_context['active_work']['allowed']
               if r['task_id']=='audio.spoken-reading')
    with request_task(plan,'stopped-old-script',task_id='audio.spoken-reading',stage='plan',
            profile='script',target='audio',recipe='spoken-reading',dependencies='old-script'):
        with pytest.raises(TimeoutError):
            execute_request(payload={'model':route['model'],'prompt':'old manuscript'},route=route['name'],
                endpoint=route['endpoint'],
                send=lambda:(_ for _ in ()).throw(TimeoutError('unknown result')))
    monkeypatch.setattr('manimind.production_quality.require_preproduction',lambda *a:None)
    monkeypatch.setattr(audio,'synthesize_and_build_timing',lambda **k:pytest.fail('unresolved audio must stop before synthesis'))
    with pytest.raises(RequestBlocked,match='request_result_unknown_in_prior_scope'):
        audio.run_audio_action(plan,plan.production_context)
    assert calls==[]
    assert ledger_summary(Path(plan.runtime_layout.project_context_dir))['sends']==1


def test_preparation_failure_cannot_replace_the_original_audio_failure(drafting, monkeypatch):
    plan, _, _ = drafting
    def remote(*args): raise RuntimeError('draft unavailable')
    monkeypatch.setattr(preparation, 'prepare', remote)
    with pytest.raises(RuntimeError, match='original TTS failure'):
        with preparation.during_audio(plan, 'one'):
            raise RuntimeError('original TTS failure')


def test_local_render_and_qa_share_one_default_slot(tmp_path, monkeypatch):
    from manimind import performance, worker_adapters
    monkeypatch.delenv('MANIMIND_RENDER_MAX_WORKERS', raising=False)
    monkeypatch.setattr(performance, 'available_resources', lambda: {'cpu_count': 8,
        'memory_total_bytes': 16*1024**3, 'memory_available_bytes': 8*1024**3, 'machine': 'test', 'processor': 'test'})
    monkeypatch.setenv('MANIMIND_PERFORMANCE_PROFILE', str(tmp_path/'profile.json'))
    scheduler = performance.RenderScheduler(2)
    assert scheduler.allocation['workers'] == 1 and scheduler.agent_workers == 2
    inside, release, checked = threading.Event(), threading.Event(), threading.Event()
    def rendering():
        with scheduler.slot('manim', 'render'):
            inside.set()
            assert release.wait(3)
    monkeypatch.setattr(worker_adapters, 'inspect_video', lambda *args, **kwargs: checked.set())
    with ThreadPoolExecutor(max_workers=2) as pool:
        render = pool.submit(rendering)
        assert inside.wait(3)
        qa = pool.submit(worker_adapters._inspect_video, tmp_path/'video.mp4', {'render_scheduler': scheduler})
        assert not checked.wait(.05)
        release.set()
        render.result(); qa.result()
    assert checked.is_set() and not scheduler.active
