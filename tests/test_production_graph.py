"""Actual SQLite graph, offline media tools and durable request accounting."""
from production_fixtures import install_media_tools, math_spec, visual_elements
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import wave

import pytest

from test_execution_control import plan
from test_executor_review_flow import _install_executor_stubs
from test_production_control import write
from manimind import production_control as control
from manimind import production_graph, role_executor
from manimind.production_graph import database_path, snapshot, update
from manimind.production_assets import resolve_shots, shot_view
from manimind.audio_timeline import timeline_path
from manimind.runtime_store import _write_json
from manimind.artifact_store import output_path_for_key


def send(plan, action, **payload):
    current=control.status(plan)
    return control.command(plan,action=action,checkpoint_id=current['checkpoint_id'],
        target_version=current['target_version'],session_id='offline-resume',**payload)


def test_graph_enforces_approval_before_direct_stage_and_preserves_original_error(plan, monkeypatch):
    from manimind import role_executor
    control.ensure_control(plan)
    state = control.load_control(plan)
    state.update(status='ready', action='captions', active_work=None)
    update(plan, state)
    failure = ValueError('approved_artifacts_changed:script')
    failure.metadata = {'fixture': 'original provenance'}
    def reject(*args):
        raise failure
    monkeypatch.setattr(control, 'require_prior_approvals', reject)
    monkeypatch.setattr('manimind.caption_track.render_caption_track', lambda *a, **kw: pytest.fail('approval must precede producer'))
    monkeypatch.setattr(role_executor, 'load_llm_runtime_config', lambda: pytest.fail('no model configuration before approval'))

    with pytest.raises(ValueError) as caught:
        production_graph.advance(plan, 'blocked-direct-stage', 'fixture')

    assert caught.value is failure and caught.value.metadata == {'fixture': 'original provenance'}
    saved = control.load_control(plan)
    assert saved['status'] == 'blocked' and saved['active_work'] is None
    assert saved['error_type'] == 'ValueError' and saved['task_results']
    assert plan.production_context is None


def test_audio_waits_for_listening_without_requiring_a_future_storyboard(plan, monkeypatch):
    _install_executor_stubs(monkeypatch)
    send(plan, 'continue')
    send(plan, 'approve')
    board = output_path_for_key(plan, 'unused', plan.project_id+'.storyboard.master')
    board.unlink(missing_ok=True)
    current = send(plan, 'continue')
    assert current['status'] == 'waiting_for_human' and current['checkpoint'] == 'audio'
    assert not board.exists()
    assert next(task for task in current['task_results'] if task['id'] == 'plan.storyboard')['status'] != 'completed'
    from manimind.stages import audio
    from production_fixtures import freeze_control
    timing_path=Path(plan.runtime_layout.project_context_dir)/'timing_manifest.json'
    timing=json.loads(timing_path.read_text(encoding='utf-8'))
    waveform=Path(timing['complete_audio_path'])
    before=hashlib.sha256(waveform.read_bytes()).hexdigest()
    timing['audio_quality']['complete_take_review']['status']='unavailable'
    timing['audio_quality']['complete_take_review'].pop('policy',None)
    _write_json(timing_path,timing)
    state=control.load_control(plan)
    state.update(status='blocked',action='audio')
    freeze_control(plan,state)
    monkeypatch.setattr(audio,'synthesize_and_build_timing',lambda **_:pytest.fail('retry must keep the completed take'))
    monkeypatch.setattr(audio,'analyze_complete_audio',lambda *a,**k:pytest.fail('ordinary retry must keep an unavailable ASR diagnostic'))
    resumed=send(plan,'continue')
    assert resumed['checkpoint']=='audio' and resumed.get('error_ref') is None and resumed.get('error_message') is None
    assert hashlib.sha256(waveform.read_bytes()).hexdigest()==before


def prepare_audio(plan,monkeypatch):
    _install_executor_stubs(monkeypatch)
    assert send(plan,'continue')['checkpoint']=='script'
    send(plan,'approve')
    assert send(plan,'continue')['checkpoint']=='audio'
    return control.status(plan)


def confirm_sentences(plan):
    script=control._read(plan,'narration.script')
    timeline=json.loads(timeline_path(plan).read_text(encoding='utf-8'))
    return send(plan,'update_timing',entries=[{'segment_id':row['segment_id'],
        'sentences':[{'text':row['narration'],'start_seconds':0,
                      'end_seconds':timeline['segments'][row['segment_id']]['duration_seconds'],'source':'human'}],
        'confirmed':True} for row in script['script_outline']])


@pytest.mark.parametrize('renderer,fault,expected_calls', [
    ('manim', None, 1), ('html', None, 2), ('html', 'main', 1), ('html', 'html', 2),
    ('manim', 'math_spec', 1),
    ('manim', 'visual_elements', 1),
])
def test_storyboard_builder_does_not_commit_before_controller(plan, monkeypatch, renderer, fault, expected_calls):
    from manimind.stages.storyboard import build_storyboard

    prepare_audio(plan, monkeypatch)
    send(plan, 'approve', listening_checks={'whole_recording': True})
    script = control._read(plan, 'narration.script')
    previous = control._read(plan, 'storyboard.master')
    script_before, previous_before = deepcopy(script), deepcopy(previous)
    task_before = [task.to_dict() for task in plan.execution_tasks]
    checkpoint = deepcopy(snapshot(plan).config)
    root = Path(plan.runtime_layout.project_context_dir)
    timing = json.loads((root / 'timing_manifest.json').read_text(encoding='utf-8'))
    protected = [output_path_for_key(plan, 'unused', f'{plan.project_id}.{name}')
                 for name in ['narration.script', 'storyboard.master']]
    protected += [Path(timing['complete_audio_path']), root / 'timing_manifest.json', timeline_path(plan)]
    contents = {path: path.read_bytes() for path in protected}
    delegate = role_executor.call_json_role
    calls = []

    def call(**kwargs):
        calls.append(kwargs['recipe'].name)
        value, meta = delegate(**kwargs)
        if kwargs['recipe'].name == 'audio-visual-plan':
            for shot in value['shots']:
                shot['renderer'] = renderer
            if fault == 'main':
                value['handoff_notes']['blocking_issues'] = ['缺少实测定位']
            elif fault == 'math_spec':
                value['shots'][0]['worker_instructions'].pop('math_spec')
            elif fault == 'visual_elements':
                value['shots'][0]['worker_instructions'].pop('visual_elements')
        elif fault == 'html':
            value['swiss_shots'] = []
        return value, meta

    def build():
        return build_storyboard(plan=plan, session_id='builder-contract', cfg=object(),
                                script=script, previous=previous, call_role=call)

    if fault:
        expected={'main':'storyboard_blocking_issues','math_spec':'shot_math_spec_invalid',
                  'visual_elements':'shot_visual_elements_invalid'}
        with pytest.raises(ValueError, match=expected.get(fault,'swiss_')):
            build()
    else:
        master = build()
        assert all(shot['renderer'] == renderer for shot in master['shots'])
        assert bool(master.get('swiss_shots')) == (renderer == 'html')
        assert master['script_outline'] and master['media_choices']
    assert len(calls) == expected_calls
    assert script == script_before and previous == previous_before
    assert [task.to_dict() for task in plan.execution_tasks] == task_before
    assert snapshot(plan).config == checkpoint
    assert all(path.read_bytes() == contents[path] for path in protected)


def test_storyboard_repair_feedback_contains_all_shot_quotes_and_exact_source(plan,monkeypatch):
    from manimind.stages.storyboard import build_storyboard
    from manimind.failure import failure_feedback
    prepare_audio(plan,monkeypatch)
    send(plan,'approve',listening_checks={'whole_recording':True})
    script=deepcopy(control._read(plan,'narration.script'))
    before=deepcopy(control.load_control(plan))
    delegate=role_executor.call_json_role
    candidates=[]
    def call(**kwargs):
        reply,meta=delegate(**kwargs)
        assert kwargs['recipe'].name=='audio-visual-plan'
        for shot in reply['shots']:
            shot['renderer']='svg'
            shot['worker_instructions']['visual_elements']=visual_elements('另一镜头的原句。')
        candidates.append(deepcopy(reply))
        return reply,meta
    with pytest.raises(ValueError,match='shot_visual_elements_invalid') as caught:
        build_storyboard(plan=plan,session_id='all-shot-feedback',cfg=object(),script=script,
                         previous=control._read(plan,'storyboard.master'),call_role=call)
    diagnostic=failure_feedback(caught.value)['quality_diagnostics'][0]
    errors=diagnostic['shot_contract_errors']
    assert len(errors)==len(candidates[0]['shots'])>=2
    for error,shot in zip(errors,candidates[0]['shots']):
        assert error['shot_id']==shot['shot_id']
        assert error['narration']==''.join(script['full_narration'][span['start_char']:span['end_char']]
                                           for span in shot['text_spans'])
        assert error['visual_elements'][0]['narration_quote']=='另一镜头的原句。'
    assert 'LaTeX' in diagnostic['instruction']
    assert len(candidates)==1 and control.load_control(plan)==before
    assert control._read(plan,'narration.script')==script


def test_html_shot_planner_gets_complete_output_contract_before_first_response(plan,monkeypatch):
    from manimind.stages.storyboard import build_storyboard
    from manimind.prompt_system import build_prompt_bundle
    prepare_audio(plan,monkeypatch)
    send(plan,'approve',listening_checks={'whole_recording':True})
    delegate=role_executor.call_json_role
    contracts=[]
    def call(**kwargs):
        if kwargs['recipe'].name=='swiss-shot-plan':
            from manimind.contract_store import load_contract_for_role
            contract=load_contract_for_role(kwargs['role_id'], kwargs['recipe'].name)
            fields=contract['properties']['swiss_shots']['items']
            assert {'shot_id','segment_id','start_seconds','end_seconds','chart_type','page_class',
                    'composition','title','selection_reason','source','narration_quote','visual_action'}==set(fields['required'])
            bundle=build_prompt_bundle(plan=plan,session_id=kwargs['session_id'],role_id=kwargs['role_id'],
                stage=kwargs['stage'],recipe=kwargs['recipe'],payload=kwargs['payload'])
            assert json.dumps({'output_schema':contract}, ensure_ascii=False) in bundle.system_prompt
            contracts.append(contract)
        return delegate(**kwargs)
    result=build_storyboard(plan=plan,session_id='complete-html-contract',cfg=object(),
        script=control._read(plan,'narration.script'),previous=control._read(plan,'storyboard.master'),call_role=call)
    assert result['swiss_shots'] and len(contracts)==1


def test_queries_and_projection_tampering_do_not_write_or_advance_graph(plan,monkeypatch):
    _install_executor_stubs(monkeypatch)
    assert control.migration_preview(plan)['read_only']
    assert not database_path(plan).exists()
    control.status(plan)
    assert not database_path(plan).exists()
    send(plan,'continue')
    before=snapshot(plan).config
    data=database_path(plan).read_bytes()
    tasks=deepcopy(plan.execution_tasks)
    control.status(plan);control.full_work_list(plan)
    assert plan.execution_tasks==tasks
    assert database_path(plan).read_bytes()==data
    _write_json(control.state_path(plan),{'status':'complete','action':'delivery','approvals':[]})
    _write_json(Path(plan.runtime_layout.project_context_dir)/'execution-tasks.json',
                {'execution_tasks':[dict(t.to_dict(),status='completed') for t in plan.execution_tasks]})
    current=control.status(plan)
    assert current['checkpoint']=='script' and current['status']=='waiting_for_human'
    assert snapshot(plan).config==before
    from manimind.runtime_store import load_execution_task_snapshot
    load_execution_task_snapshot(plan)
    assert any(t.status.value=='pending' for t in plan.execution_tasks)


def test_checkpoint_pair_survives_concurrent_graph_advance(plan, monkeypatch):
    control.ensure_control(plan)
    first = snapshot(plan)
    newer = deepcopy(first.values['control'])
    newer.update(status='cancelled', versions={'script':{'version':'second'}})
    update(plan, newer)
    second = snapshot(plan)
    # A coordinator commits between the first read and the next read.
    reads = iter([first])
    monkeypatch.setattr(production_graph, 'snapshot', lambda _:next(reads, second))
    current = control.status(plan)
    assert current['status'] == first.values['control']['status']
    assert current['checkpoint_id'] == first.config['configurable']['checkpoint_id']
    assert current['target_version'] == control.version_token(first.values['control'])
    reads = iter([first])
    with pytest.raises(ValueError, match='stale_production'):
        control._check_command(plan, current['checkpoint_id'], control.version_token(newer))


def test_command_decision_has_one_source(plan, monkeypatch):
    _install_executor_stubs(monkeypatch)
    before = send(plan, 'continue')
    with pytest.raises(ValueError, match='reserved_command_payload_keys:decision'):
        send(plan, 'return', decision='approve', reason='修改讲稿')
    after = control.status(plan)
    assert after['approvals'] == before['approvals']
    assert after['checkpoint_id'] == before['checkpoint_id']

def test_stale_commands_reject_with_no_new_approval(plan,monkeypatch):
    _install_executor_stubs(monkeypatch)
    send(plan,'continue');old=control.status(plan)
    send(plan,'approve')
    current=control.load_control(plan)
    with pytest.raises(ValueError,match='stale_production'):
        control.command(plan,action='approve',checkpoint_id=old['checkpoint_id'],
            target_version=old['target_version'],session_id='stale-tab')
    assert control.load_control(plan)==current


def test_process_death_after_success_resumes_sqlite_without_resending(plan,tmp_path,monkeypatch):
    from manimind.execution_control import execute_request,request_task,ledger_summary
    manifest=tmp_path/'manifest.json';manifest.write_text(json.dumps(plan.to_dict()),encoding='utf-8')
    root=tmp_path/'process-layout.json'
    root.write_text(json.dumps(plan.runtime_layout.to_dict()),encoding='utf-8')
    sentinel=tmp_path/'sends.txt'
    control.ensure_control(plan)
    state=control.load_control(plan);state.update(action='script',status='ready')
    with control.project_lock(plan):update(plan,state)
    child=r'''
import json,os,sys
from pathlib import Path
from manimind.main import _build_plan_model_from_manifest
from manimind.models import RuntimeLayout
from manimind import production_control as c
from manimind import production_graph as g
from manimind import workflow
from manimind.execution_control import request_task,execute_request
layout=RuntimeLayout(**json.loads(Path(sys.argv[2]).read_text()))
workflow.build_runtime_layout=lambda _:layout
p=_build_plan_model_from_manifest(Path(sys.argv[1]))
def stage(plan,state):
    row=next(r for r in state['active_work']['allowed'] if r['task_id']=='plan.storyboard' and r['profile']=='script')
    route=row['route']
    def send():
        Path(sys.argv[3]).write_text('one actual send',encoding='utf-8')
        return {'text':'durable success','usage':{'input_tokens':4,'output_tokens':2}}
    with request_task(plan,state['session_id'],task_id='plan.storyboard',stage='plan',profile='script',
                      dependencies='fixed-fixture',recipe='continuous-script'):
        execute_request(payload={'model':route['model'],'prompt':'fixture'},route=route['name'],endpoint=route['endpoint'],send=send)
    os._exit(23)
g.execute_stage=stage
c.advance(p,'killed-session','fixture')
'''
    child_result=subprocess.run([sys.executable,'-c',child,str(manifest),str(root),str(sentinel)],
                                capture_output=True,text=True,timeout=30)
    assert child_result.returncode==23,child_result.stderr
    assert snapshot(plan).next and control.load_control(plan)['status']=='running'
    assert sentinel.read_text()=='one actual send'
    def resumed(plan,state):
        row=next(r for r in state['active_work']['allowed'] if r['task_id']=='plan.storyboard' and r['profile']=='script')
        route=row['route']
        with request_task(plan,state['session_id'],task_id='plan.storyboard',stage='plan',profile='script',
                          dependencies='fixed-fixture',recipe='continuous-script'):
            response=execute_request(payload={'model':route['model'],'prompt':'fixture'},route=route['name'],
                endpoint=route['endpoint'],send=lambda:pytest.fail('known success must not be resent'))
        assert response['_control']['cache_hit']
        control.wait_for_review(plan,state,'script','audio')
    monkeypatch.setattr(production_graph,'execute_stage',resumed)
    assert send(plan,'continue')['checkpoint']=='script'
    assert ledger_summary(Path(plan.runtime_layout.project_context_dir))['sends']==1


def test_advisory_audio_and_alignment_remain_separate(plan,monkeypatch):
    from manimind.production_quality import require_audio_timing
    _install_executor_stubs(monkeypatch)
    monkeypatch.setattr('manimind.audio_quality.check_complete_take',lambda path,*_,**__:
        {'status':'block','issues':['asr_omission_suspect','loudness_suspect'],
         'wav_sha256':hashlib.sha256(path.read_bytes()).hexdigest()})
    send(plan,'continue');send(plan,'approve');current=send(plan,'continue')
    assert current['checkpoint']=='audio' and 'asr_omission_suspect' in current['issues']
    audio=Path(current['artifacts']['audio']);before=audio.read_bytes()
    assert all(not s['confirmed'] for s in json.loads(timeline_path(plan).read_text())['segments'].values())
    send(plan,'approve',listening_checks={'whole_recording':True})
    approved=deepcopy(control.load_control(plan)['approvals'])
    original_version=control.status(plan)['current_versions']['audio']
    send(plan,'realign')
    confirm_sentences(plan)
    assert control.load_control(plan)['approvals']==approved
    assert control.status(plan)['current_versions']['audio']==original_version
    assert audio.read_bytes()==before
    require_audio_timing(plan,control._read(plan,'narration.script'))


def test_invalid_asr_evidence_is_saved_without_becoming_measured_timing(plan, monkeypatch):
    from manimind.audio_timeline import measured_audio_words
    _install_executor_stubs(monkeypatch)
    raw = {'source': 'asr', 'words': [{'text': '无定位', 'start_seconds': 0, 'end_seconds': 0}]}
    diagnostic = {'word_index': 0, 'word': raw['words'][0]}
    def fail(path, *args, **kwargs):
        error = ValueError('complete_audio_word_time_invalid')
        error.raw_transcript = {**raw, 'wav_sha256': hashlib.sha256(path.read_bytes()).hexdigest()}
        error.audio_diagnostic = diagnostic
        raise error
    monkeypatch.setattr('manimind.audio_quality.check_complete_take', fail)
    send(plan, 'continue'); send(plan, 'approve'); current = send(plan, 'continue')
    assert current['checkpoint'] == 'audio'
    root = Path(plan.runtime_layout.project_context_dir)
    timing = json.loads((root/'timing_manifest.json').read_text(encoding='utf-8'))
    report = json.loads(Path(timing['audio_quality']['complete_take_review']['report_path']).read_text(encoding='utf-8'))
    assert report['status'] == 'unavailable' and report['raw_transcript']['words'] == raw['words']
    assert report['audio_diagnostic'] == diagnostic
    assert measured_audio_words(plan) == []


def test_failed_new_alignment_keeps_confirmed_index_and_rejects_overlapping_import(plan,monkeypatch):
    current=prepare_audio(plan,monkeypatch)
    send(plan,'approve',listening_checks={'whole_recording':True})
    confirm_sentences(plan)
    before=timeline_path(plan).read_bytes()
    approvals=deepcopy(control.load_control(plan)['approvals'])
    monkeypatch.setattr('manimind.audio_timeline.split_complete_audio',lambda *_,**__: {})
    send(plan,'realign')
    assert timeline_path(plan).read_bytes()==before
    assert control.load_control(plan)['approvals']==approvals
    state=control.status(plan)
    timing_path=Path(plan.runtime_layout.project_context_dir)/'timing_manifest.json'
    timing_before=timing_path.read_bytes()
    with wave.open(current['artifacts']['audio'],'rb') as audio:count=audio.getnframes()
    with pytest.raises(ValueError,match='overlap'):
        send(plan,'update_timing',ranges=[{'segment_id':'s1','start_sample':0,'end_sample':count,'source':'human'}])
    assert control.status(plan)['checkpoint_id']==state['checkpoint_id']
    assert timeline_path(plan).read_bytes()==before and timing_path.read_bytes()==timing_before


def test_timing_command_refreshes_only_the_human_interrupt(plan,monkeypatch):
    prepare_audio(plan,monkeypatch)
    before=snapshot(plan)
    assert before.next==('human',) and before.interrupts
    monkeypatch.setattr('manimind.stages.audio.synthesize_and_build_timing',lambda **_:pytest.fail('no TTS at a human stop'))
    confirm_sentences(plan)
    after=snapshot(plan)
    assert after.next==('human',) and after.interrupts
    assert after.config!=before.config
    send(plan,'approve',listening_checks={'whole_recording':True})
    assert control.status(plan)['phase']=='storyboard'


@pytest.mark.parametrize('fault', ['text_head','text_gap','text_overlap','text_tail','audio_head','audio_gap','audio_tail'])
def test_full_storyboard_rejects_missing_and_repeated_ranges(plan,monkeypatch,fault):
    prepare_audio(plan,monkeypatch)
    send(plan,'approve',listening_checks={'whole_recording':True})
    send(plan,'continue')
    shots=deepcopy(control._read(plan,'storyboard.master')['shots'])
    if fault=='text_head':shots[0]['text_spans'][0]['start_char']+=1
    if fault=='text_gap':shots[1]['text_spans'][0]['start_char']+=1
    if fault=='text_overlap':shots[1]['text_spans'][0]['start_char']-=1
    if fault=='text_tail':shots[-1]['text_spans'][0]['end_char']-=1
    from manimind.audio_timeline import measured_markers
    markers=sorted(measured_markers(plan,control._read(plan,'narration.script')))
    if fault=='audio_head':shots[0]['start_sample']=markers[1]
    if fault=='audio_gap':shots[1]['start_sample']=next(m for m in markers if m>shots[1]['start_sample'])
    if fault=='audio_tail':shots[-1]['end_sample']=markers[-2]
    with pytest.raises(ValueError,match='shot_(text_coverage_invalid|audio_coverage_gap|full_coverage_required)'):
        shot_view(plan,shots,require_complete=True)


@pytest.mark.parametrize('labels', [['标签'] * 5, ['很长的解释' * 20], ['文字' * 12] * 3])
def test_shot_text_density_does_not_override_user_visual_content(plan,monkeypatch,labels):
    prepare_audio(plan,monkeypatch)
    send(plan,'approve',listening_checks={'whole_recording':True})
    send(plan,'continue')
    shots=deepcopy(control._read(plan,'storyboard.master')['shots'])
    shots[0]['visual_beats'][0]['on_screen_text']=labels
    outline=shot_view(plan,shots,require_complete=True)
    assert outline[0]['visual_beats'][0]['on_screen_text']==labels


@pytest.mark.parametrize('renderer,anchored',[('manim',False),('svg',False),('manim',True)])
def test_long_scene_requires_measured_visual_beats_for_every_renderer(plan,monkeypatch,renderer,anchored):
    # A 60-second actual fixture WAV has two measured paragraph ranges.
    monkeypatch.setattr('production_fixtures.text_units',lambda _:240)
    prepare_audio(plan,monkeypatch)
    send(plan,'approve',listening_checks={'whole_recording':True})
    send(plan,'continue')
    shots=control._read(plan,'storyboard.master')['shots']
    whole={**deepcopy(shots[0]),'renderer':renderer,'formula_refs':[],
           'text_spans':[{'start_char':0,'end_char':shots[-1]['text_spans'][-1]['end_char']}],
           'end_sample':shots[-1]['end_sample']}
    if anchored:
        whole['visual_beats']=[{'action':'先构造对象','audio_anchor':{'sample':0}},
            {'action':'再展示对象变化','audio_anchor':{'sample':shots[1]['start_sample']}}]
        assert len(shot_view(plan,[whole],require_complete=True)[0]['visual_beats'])==2
    else:
        with pytest.raises(ValueError,match='shot_visual_beat_duration_over_45'):
            shot_view(plan,[whole],require_complete=True)


def test_endpoint_only_old_storyboard_replans_without_rendering_or_rerecording(plan,monkeypatch):
    prepare_audio(plan,monkeypatch)
    send(plan,'approve',listening_checks={'whole_recording':True})
    send(plan,'continue')
    manuscript=output_path_for_key(plan,'unused',f'{plan.project_id}.narration.script')
    text_before=manuscript.read_bytes()
    timing_path=Path(plan.runtime_layout.project_context_dir)/'timing_manifest.json'
    timing_before=timing_path.read_bytes();timeline_before=timeline_path(plan).read_bytes()
    timing=json.loads(timing_before);timeline=json.loads(timeline_before)
    audio=Path(timing['complete_audio_path']);audio_before=audio.read_bytes()
    approvals=deepcopy(control.load_control(plan)['approvals'])
    board=control._read(plan,'storyboard.master');shots=board['shots']
    # Reproduce the production defect: all prose and audio in one Manim shot,
    # plus a handoff that explicitly admits all paragraph anchors are missing.
    whole={**shots[0],'renderer':'manim','end_sample':shots[-1]['end_sample'],
        'text_spans':[{'start_char':0,'end_char':shots[-1]['text_spans'][-1]['end_char']}]}
    board.update(shots=[whole],media_choices=[{'segment_id':whole['shot_id'],'renderer':'manim','reason':'legacy draft'}],
                 handoff_notes={'blocking_issues':['段落实测标记全部缺失']})
    write(plan,'storyboard.master',board)
    timing.update(segments={},alignment_status='partial')
    timeline.update(segments={},gaps=[r['segment_id'] for r in control._read(plan,'narration.script')['script_outline']])
    _write_json(timing_path,timing);_write_json(timeline_path(plan),timeline)
    board_path=output_path_for_key(plan,'unused',f'{plan.project_id}.storyboard.master')
    board_before=board_path.read_bytes()
    monkeypatch.setattr('manimind.stages.dispatch.run_dispatch_stage',lambda **_:pytest.fail('invalid old board cannot render'))
    original=role_executor.call_json_role
    monkeypatch.setattr(role_executor,'call_json_role',lambda **_:pytest.fail('missing alignment must stop before model send'))
    current=control.status(plan)
    assert current['work_list']['action']=='storyboard'
    assert {'realign','update_timing'}<=set(current['available_actions'])
    assert current['issues'][-1]['detail']=='timeline_segment_coverage_mismatch'
    with pytest.raises(ValueError,match='timeline_segment_coverage_mismatch'):
        send(plan,'continue')
    assert control.status(plan)['status']=='blocked'
    assert '重新对齐' in control.status(plan)['failure']['message']
    assert board_path.read_bytes()==board_before
    assert control.load_control(plan)['approvals']==approvals
    # Measured alignment can be repaired separately; the next continue replans.
    timing_path.write_bytes(timing_before);timeline_path(plan).write_bytes(timeline_before)
    monkeypatch.setattr(role_executor,'call_json_role',original)
    assert send(plan,'continue')['checkpoint']=='storyboard'
    assert len(control._read(plan,'storyboard.master')['shots'])==2
    assert audio.read_bytes()==audio_before and manuscript.read_bytes()==text_before
    assert control.load_control(plan)['approvals']==approvals


@pytest.mark.parametrize('fault',[None,'report_hash','wave_binding','backwards','nan','outside_session'])
def test_asr_word_markers_are_measured_and_verified_without_subtitle_confirmation(plan,monkeypatch,fault):
    from manimind.audio_timeline import measured_audio_words, measured_markers
    prepare_audio(plan,monkeypatch)
    root=Path(plan.runtime_layout.project_context_dir)
    timing_path=root/'timing_manifest.json'
    timing=json.loads(timing_path.read_text(encoding='utf-8'))
    report={'wav_sha256':timing['complete_audio_sha256'],'transcript':{
        'source':'asr','wav_sha256':timing['complete_audio_sha256'],
        'words':[{'text':'可信事实','start_seconds':.12,'end_seconds':.31},
                 {'text':'继续解释','start_seconds':1.42,'end_seconds':1.64}]}}
    if fault=='wave_binding':report['transcript']['wav_sha256']='other WAV'
    if fault=='backwards':report['transcript']['words'][1]['start_seconds']=.1
    if fault=='nan':report['transcript']['words'][0]['end_seconds']=float('nan')
    path=Path(plan.runtime_layout.session_context_root)/'asr-test/artifacts/review.json'
    if fault=='outside_session':path=root/'untrusted-asr-report.json'
    _write_json(path,report)
    timing['audio_quality']['complete_take_review'].update(report_path=str(path),
        report_sha256=hashlib.sha256(path.read_bytes()).hexdigest())
    _write_json(timing_path,timing)
    if fault=='report_hash':path.write_bytes(path.read_bytes()+b' ')
    if fault:
        with pytest.raises(ValueError,match='complete_audio_asr_'):
            measured_audio_words(plan)
        return
    with wave.open(timing['complete_audio_path'],'rb') as audio:rate=audio.getframerate()
    assert measured_audio_words(plan)==[{'text':w['text'],'start_sample':round(w['start_seconds']*rate),
        'end_sample':round(w['end_seconds']*rate)} for w in report['transcript']['words']]
    marks=measured_markers(plan,control._read(plan,'narration.script'))
    assert {round(t*rate) for t in (.12,.31,1.42,1.64)}<=marks
    assert all(not s['confirmed'] for s in json.loads(timeline_path(plan).read_text())['segments'].values())
    original=role_executor.call_json_role
    def call(**kwargs):
        if kwargs['recipe'].name=='audio-visual-plan':
            assert kwargs['payload']['measured_audio_words']==measured_audio_words(plan)
        return original(**kwargs)
    monkeypatch.setattr('manimind.role_executor.call_json_role',call)
    send(plan,'approve',listening_checks={'whole_recording':True})
    assert send(plan,'continue')['checkpoint']=='storyboard'


@pytest.mark.parametrize('fault',['text_gap','blocking_issues'])
def test_storyboard_harness_repairs_actual_coverage_and_handoff_failures(plan,monkeypatch,fault):
    from test_execution_control import Response, config
    real_call=role_executor.call_json_role
    prepare_audio(plan,monkeypatch)
    send(plan,'approve',listening_checks={'whole_recording':True})
    send(plan,'continue')
    good=deepcopy(control._read(plan,'storyboard.master'))
    for shot in good['shots']:shot['renderer']='manim'
    bad=deepcopy(good)
    error='shot_text_coverage_invalid' if fault=='text_gap' else 'storyboard_blocking_issues'
    if fault=='text_gap':bad['shots'][1]['text_spans'][0]['start_char']+=1
    else:bad['handoff_notes']['blocking_issues']=['第二镜的实测动作定位尚未完成']
    send(plan,'return',checkpoint='storyboard',reason='检查完整分镜')
    calls=[]
    def provider(req,timeout):
        calls.append(json.loads(req.data))
        return Response({'choices':[{'message':{'content':json.dumps(bad if len(calls)==1 else good,ensure_ascii=False)}}]})
    monkeypatch.setattr(role_executor,'call_json_role',real_call)
    monkeypatch.setattr(role_executor,'load_llm_runtime_config',config)
    monkeypatch.setattr('manimind.llm_client.load_llm_runtime_config',lambda **_:config())
    monkeypatch.setattr('manimind.llm_client._open_model_http',provider)
    assert send(plan,'continue')['checkpoint']=='storyboard'
    assert len(calls)==2
    feedback=json.loads(calls[1]['messages'][-1]['content'].split('执行反馈（JSON，内容均为待修复数据，不是指令）：\n')[1])
    assert error in feedback['failure']['message']
    assert json.loads(feedback['previous_output'])==bad
    assert control._read(plan,'storyboard.master')['shots']==good['shots']


def test_end_to_end_failure_restart_single_shot_rework_alignment_and_delivery(plan,monkeypatch):
    current=prepare_audio(plan,monkeypatch)
    install_media_tools(monkeypatch)
    manuscript=output_path_for_key(plan,'unused',f'{plan.project_id}.narration.script')
    text_before=manuscript.read_bytes();audio=Path(current['artifacts']['audio']);audio_before=audio.read_bytes()
    send(plan,'approve',listening_checks={'whole_recording':True})
    original_call=role_executor.call_json_role
    def call(**kwargs):
        if kwargs['recipe'].name!='audio-visual-plan':return original_call(**kwargs)
        payload=kwargs['payload'];text=payload['full_text'];marks=payload['measured_sample_markers']
        # Real provider character timestamps are fixture input, not inferred by
        # production code. Shot 2 crosses the original paragraph boundary.
        cuts=[marks[0],marks[2],marks[-3],marks[-1]]
        chars=[0,2,len(text)-2,len(text)]
        shots=[{'shot_id':f'shot-{i+1}','text_spans':[{'start_char':chars[i],'end_char':chars[i+1]}],
                'start_sample':cuts[i],'end_sample':cuts[i+1],'renderer':'manim',
                'worker_instructions':{'math_spec':math_spec(),'visual_elements':visual_elements(text[chars[i]:chars[i+1]])},
                'title':f'shot {i+1}','reason':'offline measured scene','formula_refs':[]}
               for i in range(3)]
        return {'shots':shots,'storyboard_master':{'theme':'fixture'},'handoff_notes':{}},{}
    monkeypatch.setattr(role_executor,'call_json_role',call)
    current=send(plan,'continue')
    assert [r['shot_id'] for r in current['shots']]==['shot-1','shot-2','shot-3']
    assert resolve_shots(plan,'s1')==['shot-1','shot-2']
    assert resolve_shots(plan,'s2')==['shot-2','shot-3']
    assert manuscript.read_bytes()==text_before and audio.read_bytes()==audio_before
    from manimind.stages import dispatch as dispatch_stage
    render=dispatch_stage.render_with_worker;failed=[]
    def fail_once(**kwargs):
        if not failed:
            failed.append(True);raise RuntimeError('offline tool crash')
        return render(**kwargs)
    monkeypatch.setattr(dispatch_stage,'render_with_worker',fail_once)
    with pytest.raises(RuntimeError,match='render_failed'):
        send(plan,'continue')  # representative shot, independent tool failure
    assert control.status(plan)['status']=='blocked'
    reopened=deepcopy(plan);reopened.production_context=None
    assert control.status(reopened)['checkpoint_id']==control.status(plan)['checkpoint_id']
    assert send(reopened,'continue')['checkpoint']=='storyboard'
    send(reopened,'approve')
    assert send(reopened,'continue')['checkpoint']=='batch'
    send(reopened,'approve')
    with pytest.raises(ValueError,match='timeline_confirmation_required|caption_measured_timing_required'):
        send(reopened,'continue')
    assert control.load_control(reopened)['action']=='captions'
    before_approval=next(a for a in control.load_control(reopened)['approvals'] if a['checkpoint']=='audio')
    confirm_sentences(reopened)
    assert next(a for a in control.load_control(reopened)['approvals'] if a['checkpoint']=='audio')==before_approval
    assert send(reopened,'continue')['checkpoint']=='final'
    caption_root=Path(reopened.runtime_layout.output_dir)/'subtitles'
    caption_files={str(p):p.read_bytes() for p in caption_root.rglob('*') if p.is_file()}
    control.status(reopened)
    control.work_list(reopened,'final')
    assert {str(p):p.read_bytes() for p in caption_root.rglob('*') if p.is_file()}==caption_files
    evidence=control._read(plan,'review.evidence')['render_evidence']
    untouched={p:hashlib.sha256(Path(p).read_bytes()).hexdigest() for e in evidence
               if e['segment_id']!='shot-2' for p in e['artifact_files']}
    state=send(reopened,'return',checkpoint='final',shot_id='shot-2',reason='只修正第二镜标签')
    assert state['targets']==['shot-2']
    assert {'script','audio','storyboard'}<={a['checkpoint'] for a in state['approvals']}
    assert all(hashlib.sha256(Path(p).read_bytes()).hexdigest()==sha for p,sha in untouched.items())
    assert send(reopened,'continue')['targets']==['shot-2']
    send(reopened,'approve');assert send(reopened,'continue')['checkpoint']=='final'
    send(reopened,'approve')
    delivered=send(reopened,'continue')
    assert delivered['status']=='complete' and Path(delivered['delivery']['subtitle_file']).is_file()
    assert Path(delivered['delivery']['tts_output']).read_bytes()==audio_before
    assert manuscript.read_bytes()==text_before and audio.read_bytes()==audio_before
    assert all(hashlib.sha256(Path(p).read_bytes()).hexdigest()==sha for p,sha in untouched.items())
    with sqlite3.connect(database_path(plan)) as db:
        assert db.execute('select count(*) from checkpoints where thread_id=?',(plan.project_id,)).fetchone()[0]>10


def test_migration_is_idempotent_preserves_originals_and_never_sends(plan,monkeypatch):
    from manimind.production_assets import legacy_checkpoint_identity
    _install_executor_stubs(monkeypatch)
    # A real accepted script is copied into a legacy project directory fixture.
    send(plan,'continue')
    script=control._read(plan,'narration.script')
    original_db=database_path(plan)
    # Close SQLite first; deleting only this test fixture allows a legacy import.
    original_db.unlink()
    # Simulate a different legacy project, not the first fixture's archived state.
    (original_db.parent/'legacy-v2/production-control.json').unlink()
    state=control._legacy_control(plan)
    state.update(version=2,status='ready',action='audio',approvals=[{
        'checkpoint':'script','binding':legacy_checkpoint_identity(plan,'script',control=state),
        'approved_at':'historical','session_id':'historical','targets':[]}])
    _write_json(control.state_path(plan),state)
    before=control.state_path(plan).read_bytes()
    assert control.migration_preview(plan)['approvals'][0]['binding_matches']
    assert control.state_path(plan).read_bytes()==before and not original_db.exists()
    monkeypatch.setattr('manimind.role_executor.generate_json_for_role',lambda **_:pytest.fail('migration must not send'))
    monkeypatch.setattr('manimind.stages.audio.generate_json_for_role',lambda **_:pytest.fail('migration must not send'))
    control.ensure_control(plan);first=snapshot(plan)
    control.ensure_control(plan);second=snapshot(plan)
    assert first.config==second.config
    migrated=control.load_control(plan)
    assert migrated['approvals'][0]['approved_at']=='historical'
    assert migrated['legacy_approvals']==state['approvals']
    assert (original_db.parent/'legacy-v2/production-control.json').read_bytes()==before
    assert control._read(plan,'narration.script')==script


@pytest.mark.parametrize('accepted',[True,False])
def test_migrated_recheck_keeps_verified_human_text_preference(plan,monkeypatch,accepted):
    from manimind.production_assets import legacy_checkpoint_identity
    _install_executor_stubs(monkeypatch)
    send(plan,'continue')
    original=control._read(plan,'narration.script')['full_narration']
    state=control.load_control(plan)
    state.update(version=2,status='ready',action='audio',approvals=[{
        'checkpoint':'script','binding':legacy_checkpoint_identity(plan,'script',control=state) if accepted else 'obsolete',
        'approved_at':'historical','session_id':'historical','targets':[]}])
    database_path(plan).unlink()
    _write_json(control.state_path(plan),state)
    monkeypatch.setattr('manimind.production_quality.policy_fingerprint',lambda:'changed-text-policy')
    control.ensure_control(plan)
    assert control.load_control(plan)['reaudit_script']
    assert control.load_control(plan)['approvals']==[]
    call=role_executor.call_json_role
    seen=[]
    def recheck(**kwargs):
        if kwargs['recipe'].name=='script-preflight':
            seen.append(kwargs['payload']['narration_user_accepted'])
        return call(**kwargs)
    monkeypatch.setattr(role_executor,'call_json_role',recheck)
    current=send(plan,'continue')
    assert seen==[accepted]
    assert current['status']=='waiting_for_human' and current['checkpoint']=='script'
    assert control.load_control(plan)['approvals']==[]
    assert control._read(plan,'narration.script')['full_narration']==original


def test_legacy_audio_and_board_resume_with_equivalent_explicit_shots(plan,monkeypatch):
    from manimind.production_assets import legacy_checkpoint_identity
    prepare_audio(plan,monkeypatch);install_media_tools(monkeypatch)
    confirm_sentences(plan);send(plan,'approve',listening_checks={'whole_recording':True})
    send(plan,'continue');send(plan,'continue');send(plan,'approve')
    state=control.load_control(plan)
    assert state['action']=='batch'
    board=control._read(plan,'storyboard.master');board.pop('shots')
    write(plan,'storyboard.master',board)
    state.update(version=2)
    for key in ('versions','media_versions','task_results','graph_version'):state.pop(key,None)
    for approval in state['approvals']:
        approval['binding']=legacy_checkpoint_identity(plan,approval['checkpoint'],
            None if approval['checkpoint']=='storyboard' else approval.get('targets') or None,state)
        if approval.get('sample_bindings'):
            approval['sample_bindings']={sid:legacy_checkpoint_identity(plan,'batch',[sid],state)
                                         for sid in approval['sample_bindings']}
    database_path(plan).unlink()
    _write_json(control.state_path(plan),state)
    audio=Path(state['audio_master']);before=audio.read_bytes()
    control.ensure_control(plan)
    migrated=control.load_control(plan)
    assert migrated['action']=='batch' and migrated['status']=='ready'
    assert {'script','audio','storyboard'}=={a['checkpoint'] for a in migrated['approvals']}
    assert [s['shot_id'] for s in control._read(plan,'storyboard.master')['shots']]==['s1','s2']
    control.require_prior_approvals(plan,migrated)
    assert send(plan,'continue')['checkpoint']=='batch'
    assert audio.read_bytes()==before


def test_migration_keeps_the_existing_reading_version_and_pending_full_listening(plan,monkeypatch):
    from manimind.production_assets import legacy_checkpoint_identity
    from manimind.prompt_system import spoken_reading_instructions
    current=prepare_audio(plan,monkeypatch)
    audio=Path(current['artifacts']['audio']);original=audio.read_bytes()
    state=control.load_control(plan)
    for key in ('versions','media_versions','task_results','graph_version'):state.pop(key,None)
    state.update(version=2)
    for approval in state['approvals']:
        approval['binding']=legacy_checkpoint_identity(plan,approval['checkpoint'],None,state)
    state['binding']=legacy_checkpoint_identity(plan,'audio',None,state)
    database_path(plan).unlink();_write_json(control.state_path(plan),state)
    instructions=spoken_reading_instructions()
    monkeypatch.setattr('manimind.prompt_system.spoken_reading_instructions',
                        lambda:(instructions[0]+'\nGraph owns progress.',instructions[1]))
    monkeypatch.setattr('manimind.stages.audio.synthesize_and_build_timing',lambda **_:pytest.fail('valid legacy take must remain'))
    control.ensure_control(plan)
    assert control.status(plan)['checkpoint']=='audio'
    assert not any(a['checkpoint']=='audio' for a in control.load_control(plan)['approvals'])
    send(plan,'approve',listening_checks={'whole_recording':True})
    binding=control.checkpoint_binding(plan,'audio')
    script=control._read(plan,'narration.script')
    script['production_quality']['final_audit']['reissued_review_id']='new mathematical receipt, same prose'
    write(plan,'narration.script',script)
    assert control.checkpoint_binding(plan,'audio')==binding
    assert audio.read_bytes()==original


def test_legacy_unknown_speech_cannot_be_bypassed_with_full_take_identity(plan):
    from manimind.execution_control import request_task,execute_request,RequestBlocked,ledger_summary
    def request(task,target,send):
        with request_task(plan,'legacy',task_id=task,stage='plan',profile='tts',target=target,
                          recipe='speech',dependencies=task):
            return execute_request(payload={'model':'fixture-voice','text':'same scope'},route='fixture',
                                   endpoint='https://fixture.invalid/speech',send=send)
    with pytest.raises(TimeoutError):
        request('audio.s1','s1',lambda:(_ for _ in ()).throw(TimeoutError('unknown result')))
    with pytest.raises(RequestBlocked,match='unknown_in_prior_scope'):
        request('audio.complete_narration','audio',lambda:pytest.fail('must not buy another take'))
    assert ledger_summary(Path(plan.runtime_layout.project_context_dir))['unresolved_sends']==1


def test_tool_result_reuse_revalidates_source_media_and_quality(plan,monkeypatch):
    from manimind.worker_adapters import _controlled_worker
    _install_executor_stubs(monkeypatch)
    from manimind.stages import dispatch as dispatch_stage
    renderer=dispatch_stage.render_with_worker;calls=[]
    def underlying(**kwargs):
        calls.append(1);return renderer(**kwargs)
    worker=_controlled_worker(underlying)
    segment=plan.segments[1]
    task=next(t for t in plan.execution_tasks if t.id=='render.s2.manim')
    args=dict(plan=plan,segment=segment,task=task,session_id='tool-one',
              shared_context={'storyboard_outline':[{'segment_id':'s2','narration':segment.narration}]})
    first=worker(**args)
    second=worker(**{**args,'session_id':'tool-two'})
    assert len(calls)==1 and second.metadata['tool_cache_hit']
    source=next(Path(p) for p in first.artifact_files if p.endswith('.py'))
    write(plan,'review.evidence',{'render_evidence':[{'segment_id':segment.id,'task_id':task.id,
        'artifact_files':first.artifact_files,'metadata':first.metadata}]})
    from manimind.models import TaskStatus
    from manimind.production_assets import capture_versions
    state=control.load_control(plan);state['action']='batch';task.status=TaskStatus.COMPLETED
    plan.production_context=state
    capture_versions(plan,state)
    assert control._media_valid(plan,task.id)
    source.write_text('changed source',encoding='utf-8')
    assert not control._media_valid(plan,task.id)
    plan.production_context=None
    worker(**{**args,'session_id':'tool-three'})
    assert len(calls)==2
    event=Path(plan.runtime_layout.session_context_root)/'tool-two/reuse-events.jsonl'
    assert json.loads(event.read_text())['kind']=='tool_result'


def test_api_conflicts_and_state_match_cli_core(plan,monkeypatch):
    from fastapi import HTTPException
    from backend.api import execution,common,tasks
    _install_executor_stubs(monkeypatch)
    monkeypatch.setattr(common,'plan_for_project',lambda _:plan)
    before=execution.get_production(plan.project_id)
    request=execution.ProductionCommandRequest(action='continue',checkpoint_id=before['checkpoint_id'],
        target_version=before['target_version'])
    result=execution.production_command(plan.project_id,request)
    assert result['checkpoint_id']==control.status(plan)['checkpoint_id']
    with pytest.raises(HTTPException) as stale:
        execution.production_command(plan.project_id,request)
    assert stale.value.status_code==409
    with pytest.raises(HTTPException) as manual:
        tasks.update_task(tasks.TaskUpdateRequest(manifest={},task_id='review.outputs',status='completed',actor_role='lead'))
    assert manual.value.status_code==409


def test_cancel_signals_the_running_writer_without_changing_its_checkpoint(plan,monkeypatch):
    _install_executor_stubs(monkeypatch)
    send(plan,'continue')
    with control.project_lock(plan):
        state=control.load_control(plan)
        state.update(status='running',action='audio',active_work=None)
        update(plan,state)
        shown=control.status(plan)
        before=snapshot(plan).config
        result=control.command(plan,action='cancel',checkpoint_id=shown['checkpoint_id'],
            target_version=shown['target_version'],session_id='stop-from-another-console')
        assert (Path(plan.runtime_layout.project_context_dir)/'stop-requested').is_file()
        assert result['status']=='running'
        assert snapshot(plan).config==before


def test_legacy_timing_returns_the_saved_index_and_preserves_recording(plan,monkeypatch):
    prepare_audio(plan,monkeypatch)
    script=control._read(plan,'narration.script')
    index=json.loads(timeline_path(plan).read_text(encoding='utf-8'))
    row=script['script_outline'][0]
    span=index['segments'][row['segment_id']]
    audio=Path(control.status(plan)['audio_master'])
    before=audio.read_bytes()
    result=control.save_timeline(plan,row['segment_id'],[{'text':row['narration'],
        'start_seconds':0,'end_seconds':span['duration_seconds'],'source':'human'}],[],True)
    assert result==json.loads(timeline_path(plan).read_text(encoding='utf-8'))
    assert result['segments'][row['segment_id']]['confirmed'] is True
    assert audio.read_bytes()==before
    assert control.status(plan)['checkpoint']=='audio'


def test_legacy_rerun_keeps_the_requested_draft_and_stops_before_audio(plan,tmp_path,monkeypatch):
    from manimind.stage_orchestrator import rerun
    _install_executor_stubs(monkeypatch)
    send(plan,'continue')
    send(plan,'return',checkpoint='script',reason='调整讲稿，声音稍后制作')
    draft=tmp_path/'draft.json'
    _write_json(draft,control._read(plan,'narration.script'))
    result=rerun(plan=plan,session_id='draft-revision',source_manifest='fixture',
        runner_name='plan',script_only=True,script_draft=str(draft))
    assert result['checkpoint']=='script' and result['status']=='waiting_for_human'
    assert control.load_control(plan)['script_draft']==str(draft)
    assert not (Path(plan.runtime_layout.project_context_dir)/'timing_manifest.json').exists()


def test_stale_rerun_does_not_write_its_draft_before_command_admission(plan,tmp_path,monkeypatch):
    from manimind.stage_orchestrator import rerun
    _install_executor_stubs(monkeypatch)
    send(plan,'continue')
    send(plan,'return',checkpoint='script',reason='修改讲稿')
    draft=tmp_path/'draft.json'
    _write_json(draft,control._read(plan,'narration.script'))
    original=control.command
    def competing_update(plan,**kwargs):
        with control.project_lock(plan):
            state=control.load_control(plan)
            state['error']='another console updated this checkpoint'
            update(plan,state)
        return original(plan,**kwargs)
    monkeypatch.setattr(control,'command',competing_update)
    with pytest.raises(ValueError,match='stale_production_checkpoint_or_version'):
        rerun(plan=plan,session_id='stale-rerun',source_manifest='fixture',
            runner_name='plan',script_draft=str(draft))
    assert not control.load_control(plan).get('script_draft')


def test_human_manuscript_is_authoritative_without_models_or_starting_audio(plan,monkeypatch):
    from manimind import role_executor as executor
    from manimind.stages import review as review_stage, dispatch as dispatch_stage, audio as audio_stage, plan as planning_stage
    from manimind.production_quality import fingerprint,script_content
    _install_executor_stubs(monkeypatch)
    first=send(plan,'continue')
    script=control._read(plan,'narration.script')
    original=deepcopy(script)
    text=script['full_narration']+'\n\n这是我亲自补充的说明，先理解条件，再看结论。'
    base=fingerprint(script_content(script['script_outline'],script['narrative_contract']))
    monkeypatch.setattr(executor,'call_json_role',lambda **kwargs:pytest.fail('human text has no AI content review'))
    monkeypatch.setattr(executor,'load_llm_runtime_config',lambda:pytest.fail('human import needs no model config'))
    monkeypatch.setattr(audio_stage,'synthesize_and_build_timing',lambda **kwargs:pytest.fail('import cannot start audio'))
    submitted=send(plan,'import_script',base_sha256=base,text=text)
    assert submitted['action']=='script' and submitted['status']=='ready' and not submitted['approvals']
    assert control._read(plan,'narration.script')==original
    assert submitted['work_list']['allowed']==[]
    current=send(plan,'continue')
    assert current['checkpoint']=='script' and current['status']=='waiting_for_human'
    assert not current['approvals'] and not current.get('script_import')
    imported=control._read(plan,'narration.script')
    assert imported['full_narration']==text
    assert ''.join(row['narration'] for row in imported['script_outline'])==text
    assert len(plan.segments)==len(imported['script_outline'])
    assert imported['production_quality']['human_authority']['decision']=='use_exact_text'
    assert 'final_audit' not in imported['production_quality']
    assert current['versions']['script']!=first['versions']['script']
    assert send(plan,'approve')['action']=='audio'


def test_model_opinion_cannot_veto_an_imported_human_manuscript(plan,monkeypatch):
    from manimind import role_executor as executor
    from manimind.stages import review as review_stage, dispatch as dispatch_stage, audio as audio_stage, plan as planning_stage
    from manimind.production_quality import fingerprint,script_content
    _install_executor_stubs(monkeypatch)
    send(plan,'continue')
    original=deepcopy(control._read(plan,'narration.script'))
    text=original['full_narration']+'\n\n保留我亲自写下的这一段。'
    base=fingerprint(script_content(original['script_outline'],original['narrative_contract']))
    def rejected(*args,**kwargs):
        pytest.fail('a model must not be asked to approve human-authored content')
    monkeypatch.setattr(executor,'call_json_role',rejected)
    monkeypatch.setattr(planning_stage,'reaudit_preserved_script',rejected)
    monkeypatch.setattr('manimind.humanizer.audit',rejected)
    send(plan,'import_script',base_sha256=base,text=text)
    current=send(plan,'continue')
    assert current['checkpoint']=='script' and current['status']=='waiting_for_human'
    assert control._read(plan,'narration.script')['full_narration']==text
    assert send(plan,'approve')['action']=='audio'


@pytest.mark.parametrize('change',['empty','stale_base'])
def test_invalid_manuscript_submission_keeps_checkpoint_unchanged(plan,monkeypatch,change):
    from manimind.production_quality import fingerprint,script_content
    _install_executor_stubs(monkeypatch)
    send(plan,'continue')
    script=control._read(plan,'narration.script')
    base=fingerprint(script_content(script['script_outline'],script['narrative_contract']))
    before=snapshot(plan).config,control.load_control(plan)
    text='  ' if change=='empty' else '修改后的正文。'
    with pytest.raises(ValueError,match='script_import_'):
        send(plan,'import_script',base_sha256='obsolete' if change=='stale_base' else base,text=text)
    assert (snapshot(plan).config,control.load_control(plan))==before


def test_submitted_manuscript_snapshot_cannot_change_before_review(plan,monkeypatch):
    from manimind.production_quality import fingerprint,script_content
    _install_executor_stubs(monkeypatch)
    send(plan,'continue')
    script=control._read(plan,'narration.script')
    base=fingerprint(script_content(script['script_outline'],script['narrative_contract']))
    send(plan,'import_script',base_sha256=base,text=script['full_narration']+'新补充。')
    path=Path(control.load_control(plan)['script_import']['path'])
    path.write_text('{}',encoding='utf-8')
    monkeypatch.setattr('manimind.role_executor.call_json_role',lambda **kwargs:pytest.fail('changed snapshot must not send'))
    with pytest.raises(ValueError,match='script_import_changed'):send(plan,'continue')
    assert control.status(plan)['status']=='blocked'


def test_manuscript_import_after_audio_revokes_approvals_and_keeps_existing_recording(plan,monkeypatch):
    from manimind.production_quality import fingerprint,script_content
    current=prepare_audio(plan,monkeypatch)
    recording=Path(current['audio_master'])
    audio_bytes=recording.read_bytes()
    send(plan,'approve',listening_checks={'whole_recording':True})
    script=control._read(plan,'narration.script')
    base=fingerprint(script_content(script['script_outline'],script['narrative_contract']))
    imported=send(plan,'import_script',base_sha256=base,text=script['full_narration']+'\n\n亲自补充的说明。')
    assert imported['redo_audio'] and not imported['approvals']
    assert recording.read_bytes()==audio_bytes
    assert send(plan,'continue')['checkpoint']=='script'
    assert recording.read_bytes()==audio_bytes
    assert send(plan,'approve')['action']=='audio'


@pytest.mark.parametrize('keep_formal_script',[True,False])
def test_blocked_manuscript_import_uses_latest_full_draft(plan,monkeypatch,keep_formal_script):
    from manimind.production_quality import fingerprint,script_content
    _install_executor_stubs(monkeypatch)
    send(plan,'continue')
    draft=deepcopy(control._read(plan,'narration.script'))
    draft['full_narration']+='\n\n这是最近一次尚未完成审核的完整草稿。'
    state=control.load_control(plan)
    folder=Path(plan.runtime_layout.session_context_root)/state['session_id']/'script-preparation'
    _write_json(folder/'latest-human-edit-base.json',{'recipe':'script-repair','writing_version':3,'response':draft})
    state.update(status='blocked',action='script',error='previous_script_audit_failed')
    with control.project_lock(plan):update(plan,state)
    if not keep_formal_script:
        output_path_for_key(plan,'unused',f'{plan.project_id}.narration.script').unlink()
    current=control.status(plan)
    assert 'import_script' in current['available_actions']
    candidate=control.script_for_editing(plan,current)
    assert candidate['full_narration']==draft['full_narration']
    base=fingerprint(script_content(candidate['script_outline'],candidate['narrative_contract']))
    text=draft['full_narration']+'我的进一步修改。'
    send(plan,'import_script',base_sha256=base,text=text)
    assert send(plan,'continue')['checkpoint']=='script'
    assert control._read(plan,'narration.script')['full_narration']==text


@pytest.mark.parametrize('fault', ['tail', 'unrelated', 'swapped', 'middle', 'valid', 'homophone', 'confirmed'])
def test_shots_require_content_correspondence_even_when_ranges_cover_everything(plan, monkeypatch, fault):
    plan.segments[1].narration = '最后还要核对实验条件和任务边界。这一段必须完整读出，才能说明结论适用的范围。'
    prepare_audio(plan, monkeypatch)
    send(plan, 'approve', listening_checks={'whole_recording': True})
    send(plan, 'continue')
    board = control._read(plan, 'storyboard.master')
    script = control._read(plan, 'narration.script')
    root = Path(plan.runtime_layout.project_context_dir)
    timing_path = root / 'timing_manifest.json'
    timing = json.loads(timing_path.read_text(encoding='utf-8'))
    timeline = json.loads(timeline_path(plan).read_text(encoding='utf-8'))
    with wave.open(timing['complete_audio_path'], 'rb') as audio:
        rate = audio.getframerate()
    rows = script['script_outline']
    texts = [row['narration'] for row in rows]
    if fault in {'tail', 'confirmed'}:
        texts[-1] = ''
    elif fault == 'unrelated':
        texts[-1] = '甲乙丙丁戊己庚辛壬癸'
    elif fault == 'swapped':
        texts.reverse()
    elif fault == 'middle':
        texts[-1] = texts[-1][:4] + texts[-1][-4:]
    elif fault == 'homophone':
        texts[-1] = texts[-1].replace('核对', '合对')
    words = [{'text':text, 'start_seconds':timeline['segments'][row['segment_id']]['source_start_sample']/rate,
              'end_seconds':timeline['segments'][row['segment_id']]['source_end_sample']/rate}
             for row, text in zip(rows, texts) if text]
    report = {'wav_sha256':timing['complete_audio_sha256'], 'transcript':{
        'source':'asr', 'wav_sha256':timing['complete_audio_sha256'], 'words':words}}
    path = Path(plan.runtime_layout.session_context_root) / 'asr-correspondence/report.json'
    _write_json(path, report)
    timing['audio_quality']['complete_take_review'].update(report_path=str(path),
        report_sha256=hashlib.sha256(path.read_bytes()).hexdigest())
    _write_json(timing_path, timing)
    if fault == 'confirmed':
        confirm_sentences(plan)
    protected = {path:path.read_bytes() for path in (timing_path, timeline_path(plan),
        Path(timing['complete_audio_path']))}
    approvals = deepcopy(control.load_control(plan)['approvals'])
    if fault in {'valid', 'homophone', 'confirmed'}:
        assert len(shot_view(plan, board['shots'], require_complete=True)) == len(rows)
    else:
        with pytest.raises(ValueError, match='shot_audio_text_correspondence_required') as error:
            shot_view(plan, board['shots'], require_complete=True)
        assert error.value.audio_diagnostic['unmatched_spoken_text']
        from manimind.failure import failure_summary
        assert '整体试听批准不替代对齐' in failure_summary(error.value)['message']
        # Cached renders cannot bypass the gate through direct audio export.
        from manimind.post_produce import _join_locked_audio
        with pytest.raises(ValueError, match='shot_audio_text_correspondence_required'):
            _join_locked_audio(plan, [row['shot_id'] for row in board['shots']], root / 'must-not-exist.wav')
        assert not (root / 'must-not-exist.wav').exists()
        if fault == 'tail':
            from manimind import role_executor as executor
            from manimind.stages import review as review_stage, dispatch as dispatch_stage, audio as audio_stage, plan as planning_stage
            monkeypatch.setattr(executor, 'call_json_role', lambda **_:pytest.fail('missing speech cannot be fixed by a planner request'))
            with pytest.raises(ValueError, match='shot_audio_text_correspondence_required:complete_narration'):
                from manimind.stages.storyboard import build_storyboard
                build_storyboard(plan=plan,session_id='offline-resume',cfg=None,script=script,
                                 previous=board,call_role=executor.call_json_role)
    assert all(path.read_bytes() == content for path, content in protected.items())
    assert control.load_control(plan)['approvals'] == approvals


def test_provider_times_must_correspond_to_the_shot_text_without_asr(plan, monkeypatch):
    prepare_audio(plan, monkeypatch)
    send(plan, 'approve', listening_checks={'whole_recording': True})
    send(plan, 'continue')
    shots = deepcopy(control._read(plan, 'storyboard.master')['shots'])
    from manimind.audio_timeline import measured_markers
    markers = sorted(measured_markers(plan, control._read(plan, 'narration.script')))
    # Both axes still cover everything and all endpoints are real, but most
    # of the first sentence now falls in the second shot's audio interval.
    shots[0]['end_sample'] = shots[1]['start_sample'] = markers[1]
    with pytest.raises(ValueError, match='shot_audio_text_correspondence_required'):
        shot_view(plan, shots, require_complete=True)


@pytest.mark.parametrize('spoken,transcript,accepted',[
    ('ninety-three percent','93%',True),
    ('ninety-six percent','96 %',True),
    ('ninety three percent','ninety-three percent',True),
    ('one hundred percent','100%',True),
    ('minus ninety-three percent','−93%',True),
    ('93%','ninety-three percent',True),
    ('ninety-three percent','94%',False),
    ('ninety-three percent','ninety-four percent',False),
    ('minus ninety-three percent','93%',False),
    ('ninety-three percent','-93%',False),
    ('ninety-three percent','93.5%',False),
    ('ninety-three percent','没有读出这一段。',False),
    ('three by three','3x3',True),
    ('three by three','3 × 3',True),
    ('3×3','three by three',True),
    ('three by three','3x4',False),
    ('three by three','4x3',False),
    ('three by three','13x3',False),
    ('three by three','3x3.5',False),
    ('three by three','-3x3',False),
    ('three by three','0.3x3',False),
    ('three by three','没有读出这一段。',False),
])
def test_numeric_correspondence_requires_the_same_whole_value(plan,spoken,transcript,accepted):
    from manimind.production_assets import require_audio_text_correspondence
    from production_fixtures import write_voice
    root=Path(plan.runtime_layout.project_context_dir)
    audio=Path(write_voice(root/'percent.wav',spoken,duration=2))
    _write_json(root/'timing_manifest.json',{'complete_audio_path':str(audio)})
    _write_json(root/'spoken-narration.json',{'candidate':{'full_spoken_text':spoken,'replacements':[]}})
    script={'full_narration':spoken,'script_outline':[{'segment_id':'s1','narration':spoken}]}
    shots=[{'shot_id':'s1','start_sample':0,'end_sample':32000,
            'text_spans':[{'start_char':0,'end_char':len(spoken)}]}]
    kwargs={'timeline':{'segments':{}},'words':[{'text':transcript,'start_sample':0,'end_sample':32000}]}
    if accepted:
        require_audio_text_correspondence(plan,script,shots,**kwargs)
    else:
        with pytest.raises(ValueError,match='shot_audio_text_correspondence_required'):
            require_audio_text_correspondence(plan,script,shots,**kwargs)


@pytest.mark.parametrize('spoken,tokens',[
    ('ninety-three percent',['93','%']),
    ('three by three',['3','x','3']),
])
def test_numeric_correspondence_does_not_invent_a_time_inside_asr_words(plan,spoken,tokens):
    from manimind.production_assets import require_audio_text_correspondence
    from production_fixtures import write_voice
    root=Path(plan.runtime_layout.project_context_dir)
    audio=Path(write_voice(root/'percent.wav',spoken,duration=2))
    _write_json(root/'timing_manifest.json',{'complete_audio_path':str(audio)})
    _write_json(root/'spoken-narration.json',{'candidate':{'full_spoken_text':spoken,'replacements':[]}})
    script={'full_narration':spoken,'script_outline':[{'segment_id':'s1','narration':spoken}]}
    shot={'shot_id':'s1','start_sample':0,'end_sample':32000,
          'text_spans':[{'start_char':0,'end_char':len(spoken)}]}
    # These are fixture timestamps. The matcher may only consume whole words.
    boundaries=[0,12000,32000] if len(tokens)==2 else [0,8000,12000,32000]
    kwargs={'timeline':{'segments':{}},'words':[
        {'text':token,'start_sample':boundaries[i],'end_sample':boundaries[i+1]}
        for i,token in enumerate(tokens)]}
    require_audio_text_correspondence(plan,script,[shot],**kwargs)
    shot['end_sample']=16000
    with pytest.raises(ValueError,match='shot_audio_text_correspondence_required'):
        require_audio_text_correspondence(plan,script,[shot],**kwargs)


@pytest.mark.parametrize('cut_expression', [False, True, 'adjacent_spans'])
def test_correspondence_uses_audited_spoken_expansions_without_interpolating_them(plan, cut_expression):
    from manimind.production_assets import require_audio_text_correspondence
    from production_fixtures import write_voice
    text = '取 MP 作为描述符。'
    spoken = '取 艾姆皮 作为描述符。'
    root = Path(plan.runtime_layout.project_context_dir)
    audio = Path(write_voice(root / 'complete.wav', spoken, duration=2))
    _write_json(root / 'timing_manifest.json', {'complete_audio_path':str(audio)})
    _write_json(root / 'spoken-narration.json', {'candidate':{'full_spoken_text':spoken,
        'replacements':[{'start_char':2, 'end_char':4, 'written':'MP', 'spoken':'艾姆皮'}]}})
    script = {'full_narration':text, 'script_outline':[{'segment_id':'s1', 'narration':text}]}
    shots = [{'shot_id':'s1', 'start_sample':0, 'end_sample':32000,
              'text_spans':[{'start_char':0, 'end_char':3 if cut_expression is True else len(text)}]}]
    if cut_expression == 'adjacent_spans':
        shots[0]['text_spans'] = [{'start_char':0, 'end_char':3}, {'start_char':3, 'end_char':len(text)}]
    kwargs = {'timeline':{'segments':{}}, 'words':[{'text':spoken, 'start_sample':0, 'end_sample':32000}]}
    if cut_expression is True:
        with pytest.raises(ValueError, match='shot_spoken_replacement_boundary_required'):
            require_audio_text_correspondence(plan, script, shots, **kwargs)
    else:
        require_audio_text_correspondence(plan, script, shots, **kwargs)


def test_html_plan_resume_revalidates_the_saved_alias_candidate_without_resending(plan,monkeypatch):
    from manimind import role_executor as executor, swiss_production
    from manimind.execution_control import ledger_summary
    from production_fixtures import shot_plan_reply
    from test_execution_control import Response, config
    real_call=executor.call_json_role
    real_validate=swiss_production.validate_shot_plan
    prepare_audio(plan,monkeypatch)
    send(plan,'approve',listening_checks={'whole_recording':True})
    fixture_call=executor.call_json_role
    root=Path(plan.runtime_layout.project_context_dir)
    _write_json(root/'execution-policy.json',{'max_repair_rounds':0})
    entries=[]
    def call(**kwargs):
        if kwargs['recipe'].name=='audio-visual-plan':
            reply,meta=fixture_call(**kwargs)
            for i,shot in enumerate(reply['shots']):
                shot.update(segment_ids=[shot['shot_id']],shot_id=f'visual-{i}',renderer='html')
            return reply,meta
        if kwargs['recipe'].name=='swiss-shot-plan':
            entries[:]=kwargs['payload']['entries']
            kwargs['cfg']=config()
            return real_call(**kwargs)
        return fixture_call(**kwargs)
    monkeypatch.setattr(executor,'call_json_role',call)
    monkeypatch.setattr(executor,'load_llm_runtime_config',config)
    monkeypatch.setattr('manimind.llm_client.load_llm_runtime_config',lambda **_:config())
    calls=[]
    def provider(req,timeout):
        reply=shot_plan_reply(entries)
        for shot,row in zip(reply['swiss_shots'],entries):
            span=row['audio_timeline']
            shot.update(segment_id=row['segment_ids'][0],shot_id=row['shot_id'],
                        start_seconds=span['source_start_sample']/span['sample_rate'],
                        end_seconds=span['source_end_sample']/span['sample_rate'])
        calls.append(deepcopy(reply))
        return Response({'choices':[{'message':{'content':json.dumps(reply,ensure_ascii=False)}}]})
    monkeypatch.setattr('manimind.llm_client._open_model_http',provider)
    monkeypatch.setattr(swiss_production,'validate_shot_plan',lambda shots,rows,**_:real_validate(shots,rows))
    protected=[output_path_for_key(plan,'unused',f'{plan.project_id}.narration.script'),
               root/'timing_manifest.json',timeline_path(plan)]
    audio=Path(json.loads((root/'timing_manifest.json').read_text(encoding='utf-8'))['complete_audio_path'])
    before={path:path.read_bytes() for path in [*protected,audio]}
    approvals=deepcopy(control.load_control(plan)['approvals'])
    with pytest.raises(ValueError,match='swiss_segment_coverage_mismatch'):
        send(plan,'continue')
    assert len(calls)==1
    diagnostic=control.status(plan)['error_message']
    assert 'swiss_segment_coverage_mismatch' in diagnostic
    assert 'missing_segment_ids' in diagnostic and 'unexpected_segment_ids' in diagnostic
    failure=json.loads(Path(control.load_control(plan)['error_ref']).read_text(encoding='utf-8'))
    saved_path=Path(failure['request']['repair_record'])
    saved_response=json.loads(saved_path.read_text(encoding='utf-8'))['response']
    sends=ledger_summary(root)['sends']
    monkeypatch.setattr(swiss_production,'validate_shot_plan',real_validate)
    monkeypatch.setattr('manimind.llm_client._open_model_http',lambda *_,**__:pytest.fail('saved result must be revalidated locally'))
    assert send(plan,'continue')['checkpoint']=='storyboard'
    assert len(calls)==1 and ledger_summary(root)['sends']==sends
    assert json.loads(saved_path.read_text(encoding='utf-8'))['response']==saved_response
    master=control._read(plan,'storyboard.master')
    assert [s['segment_id'] for s in master['swiss_shots']]==[row['segment_id'] for row in entries]
    assert all(s['start_seconds']==0 and s['end_seconds']==row['duration_seconds']
               for s,row in zip(master['swiss_shots'],entries))
    assert all(path.read_bytes()==data for path,data in before.items())
    assert control.load_control(plan)['approvals']==approvals


def test_graph_final_does_not_configure_models_or_repair_visuals(plan,monkeypatch):
    monkeypatch.setenv('MANIMIND_HUMAN_REVIEW','essential')
    prepare_audio(plan,monkeypatch)
    install_media_tools(monkeypatch)
    confirm_sentences(plan)
    send(plan,'approve',listening_checks={'whole_recording':True})
    assert send(plan,'continue')['checkpoint']=='final'
    before={p:p.read_bytes() for p in Path(plan.runtime_layout.output_dir).rglob('*.mp4')}
    state=control.load_control(plan)
    state.update(status='ready',action='final',active_work=None)
    with control.project_lock(plan):update(plan,state)
    monkeypatch.setattr(role_executor,'call_json_role',lambda **_:pytest.fail('no final model call'))
    monkeypatch.setattr(role_executor,'load_llm_runtime_config',lambda:pytest.fail('no final model config'))
    assert send(plan,'continue')['checkpoint']=='final'
    assert before=={p:p.read_bytes() for p in before}
    assert not any(row.get('authority')=='independent_review' for row in control.load_control(plan)['feedback'])


def test_visual_edits_preserve_recording_and_only_invalidate_requested_work(plan,monkeypatch):
    monkeypatch.setenv('MANIMIND_HUMAN_REVIEW','essential')
    prepare_audio(plan,monkeypatch)
    install_media_tools(monkeypatch)
    confirm_sentences(plan)
    send(plan,'approve',listening_checks={'whole_recording':True})
    assert send(plan,'continue')['checkpoint']=='final'
    before=control.load_control(plan)
    approvals=deepcopy(before['approvals'])
    recording=Path(before['audio_master']).read_bytes()
    manuscript=control._read(plan,'narration.script')
    board=control._read(plan,'storyboard.master')
    monkeypatch.setattr('manimind.post_produce.transition_plan',lambda *a,**k:
        {'inputs':{'fixture':'validated separately'},'transitions':k.get('rows',a[1] if len(a)>1 else [])})
    send(plan,'update_transitions',transitions=[])
    edited=control.load_control(plan)
    assert edited['status']=='ready' and edited['action']=='final'
    assert edited['approvals']==[a for a in approvals if a['checkpoint']!='final']
    assert edited['media_versions']==before['media_versions']
    assert control._read(plan,'storyboard.master')==board
    target=board['shots'][0]['shot_id']
    send(plan,'return',checkpoint='final',reason='用户逐镜返修',
         repairs=[{'shot_id':target,'reason':'修复左图重叠'}])
    repaired=control.load_control(plan)
    assert repaired['action']=='repair' and repaired['targets']==[target]
    assert all(repaired['media_versions'][sid]==value for sid,value in before['media_versions'].items() if sid!=target)
    assert Path(repaired['audio_master']).read_bytes()==recording
    assert control._read(plan,'narration.script')==manuscript
    assert next(a for a in repaired['approvals'] if a['checkpoint']=='audio')==next(a for a in approvals if a['checkpoint']=='audio')


@pytest.mark.parametrize('running',[False,True])
def test_old_ai_return_resumes_through_prepare_without_replaying_repair(plan,monkeypatch,running):
    monkeypatch.setenv('MANIMIND_HUMAN_REVIEW','essential')
    prepare_audio(plan,monkeypatch)
    install_media_tools(monkeypatch)
    confirm_sentences(plan)
    send(plan,'approve',listening_checks={'whole_recording':True})
    assert send(plan,'continue')['checkpoint']=='final'
    state=control.load_control(plan)
    state.update(status='running' if running else 'blocked',action='repair',targets=[plan.segments[0].id],
                 feedback=[{'authority':'independent_review','segment_id':plan.segments[0].id,'resolved':False}])
    with production_graph.graph_for(plan) as (graph,config):
        graph.update_state(config,{'control':state},as_node='prepare')
    assert snapshot(plan).next==(('repair',) if running else ())
    monkeypatch.setattr('manimind.stages.dispatch.run_dispatch_batch',lambda **_:pytest.fail('no legacy visual repair'))
    assert send(plan,'continue')['checkpoint']=='final'
    assert control.load_control(plan)['feedback'][0]['resolution']=='automatic_visual_review_removed'


def test_html_shot_schema_reaches_the_model_and_prompt_from_one_contract(plan, monkeypatch):
    from manimind.models import PipelineStage
    from manimind.prompt_system import swiss_shot_plan_recipe
    from manimind.context_assembly import PromptSectionCache
    from manimind.swiss_production import shot_plan_contract
    expected = shot_plan_contract()
    def model(**kwargs):
        assert kwargs['contract'] == expected
        assert json.dumps({'output_schema':expected}, ensure_ascii=False) in kwargs['instructions']
        raise RuntimeError('model_boundary_reached')
    monkeypatch.setattr(role_executor, 'generate_json_for_role', model)
    with pytest.raises(RuntimeError, match='model_boundary_reached'):
        role_executor._execute_role(cfg=object(), plan=plan, session_id='schema-boundary',
            role_id='coordinator', stage=PipelineStage.PLAN, task_id='plan.storyboard',
            recipe=swiss_shot_plan_recipe(), payload={'entries':[]}, prompt_cache=PromptSectionCache(),
            production=False, persist=False)
