import json
from pathlib import Path

import pytest

from test_execution_control import plan
from manimind.artifact_store import output_path_for_key
from manimind.production_control import (advance, decide, load_control, state_path, status,
    save_timeline, require_delivery_approval, work_list, full_work_list, project_lock, rework_preview, LISTENING_CHECKS)
from manimind.runtime_store import _write_json
from manimind.audio_timeline import validate_timeline, timeline_path


def write(plan,key,payload):
    _write_json(output_path_for_key(plan,'one',f'{plan.project_id}.{key}'),payload)


def test_public_executor_stops_after_script_and_waits_without_loading_models(plan,monkeypatch):
    from manimind.executor import run_to_review
    for key in ('research.summary','glossary','formula.catalog','style.guide'):
        write(plan,key,{'value':'existing candidate'})
    from test_executor_review_flow import _install_executor_stubs
    _install_executor_stubs(monkeypatch)
    first=run_to_review(plan,'one','demo.json')
    monkeypatch.setattr('manimind.executor.load_llm_runtime_config',lambda:pytest.fail('waiting must not load LLM config'))
    before=state_path(plan).read_bytes()
    second=run_to_review(plan,'reopened','demo.json')
    assert first['status']==second['status']=='waiting_for_human'
    assert first['checkpoint']=='script' and second['costs']['sends']==0
    assert state_path(plan).read_bytes()==before


def test_checkpoint_approval_rejects_changed_artifacts(plan,monkeypatch):
    from test_executor_review_flow import _install_executor_stubs
    _install_executor_stubs(monkeypatch)
    for key in ('research.summary','glossary','formula.catalog','style.guide'):
        write(plan,key,{'value':'existing candidate'})
    advance(plan,'one','demo.json')
    write(plan,'research.summary',{'value':'changed'})
    with pytest.raises(ValueError,match='artifacts_changed'):
        decide(plan,'one',decision='approve')


def test_all_six_checkpoints_resume_and_use_locked_audio(plan,monkeypatch):
    from test_executor_review_flow import _install_executor_stubs
    _install_executor_stubs(monkeypatch)
    monkeypatch.setattr('manimind.post_produce.export_batch_preview',lambda p,s,t:{'video':'fixture.mp4','segments':t})
    monkeypatch.setattr('manimind.post_produce.export_review_video',lambda p,s:{'video':'fixture-final.mp4'})
    from production_fixtures import install_media_tools
    install_media_tools(monkeypatch)
    seen=[]
    for _ in range(10):
        current=advance(plan,'one','demo.json')
        if current['status']=='complete':break
        assert current['status']=='waiting_for_human'
        checkpoint=current['checkpoint'];seen.append(checkpoint)
        assert advance(plan,'reopened','demo.json')['checkpoint']==checkpoint
        if checkpoint=='audio':
            script=json.loads(output_path_for_key(plan,'one',f'{plan.project_id}.narration.script').read_text(encoding='utf-8'))
            timeline=json.loads(timeline_path(plan).read_text(encoding='utf-8'))
            for row in script['script_outline']:
                sid=row['segment_id'];duration=timeline['segments'][sid]['duration_seconds']
                save_timeline(plan,sid,[{'text':row['narration'],'start_seconds':0,'end_seconds':duration,'source':'human'}],[],True)
            validate_timeline(plan,script)
            with pytest.raises(ValueError,match='listening_confirmation_required'):
                decide(plan,'one',decision='approve')
        if checkpoint=='storyboard':
            from manimind.production_control import samples
            with pytest.raises(ValueError,match='samples_required'):
                decide(plan,'one',decision='approve')
            samples(plan,'one','demo.json')
        decide(plan,'one',decision='approve',listening_checks={key:True for key in LISTENING_CHECKS} if current['checkpoint']=='audio' else None)
    assert seen==['script','audio','storyboard','batch','final']
    require_delivery_approval(plan)
    state=load_control(plan)
    assert state['status']=='complete' and len(state['approvals'])==5
    audio_before=Path(json.loads(timeline_path(plan).read_text(encoding='utf-8'))['segments']['s1']['audio_path']).read_bytes()
    decide(plan,'one',decision='return',checkpoint='final',segment_id='s1',reason='只改这个镜头的标签')
    assert load_control(plan)['action']=='repair'
    assert Path(json.loads(timeline_path(plan).read_text(encoding='utf-8'))['segments']['s1']['audio_path']).read_bytes()==audio_before
    assert {'script','audio','storyboard'}.issubset({a['checkpoint'] for a in load_control(plan)['approvals']})
    assert all('s1' not in a.get('targets',[]) for a in load_control(plan)['approvals'] if a['checkpoint']=='batch')
    repaired=advance(plan,'repair-session','demo.json')
    assert repaired['targets']==['s1']
    assert repaired['preview']['segments']==['s1','s2']
    assert Path(json.loads(timeline_path(plan).read_text(encoding='utf-8'))['segments']['s1']['audio_path']).read_bytes()==audio_before


def test_no_delivery_without_checkpoint_history(plan):
    with pytest.raises(RuntimeError,match='checkpoints_required'):
        require_delivery_approval(plan)


def test_old_audio_approval_does_not_imply_heard_sentence_flow_or_prosody(plan):
    from manimind.production_control import require_prior_approvals
    with pytest.raises(RuntimeError,match='listening_confirmation_required'):
        require_prior_approvals(plan,{'approvals':[{'checkpoint':'audio','binding':'old'}]})


def test_audio_cannot_start_before_current_language_audit(plan,monkeypatch):
    from manimind import executor as ex
    state=load_control(plan);state.update(status='ready',action='audio')
    from production_fixtures import freeze_control
    freeze_control(plan,state)
    plan.production_context=None
    write(plan,'narration.script',{'script_outline':[],'narrative_contract':{}})
    monkeypatch.setattr(ex,'_synthesize_and_build_timing',lambda **_:pytest.fail('TTS must wait for language audit'))
    with pytest.raises(ValueError,match='preproduction_required'):
        advance(plan,'one','demo.json')


def test_audio_failure_diagnostics_persist_without_reverting_script_approval(plan,monkeypatch):
    from test_executor_review_flow import _install_executor_stubs
    from manimind import executor as ex
    _install_executor_stubs(monkeypatch)
    for checkpoint in ('script',):
        assert advance(plan,'one','demo.json')['checkpoint']==checkpoint
        decide(plan,'one',decision='approve')
    approvals=load_control(plan)['approvals']
    diagnostic={'segment_id':'s1','text':'声音有结构。','issues':['adjacent_pitch_drift']}
    def fail(**kwargs):
        exc=RuntimeError('pocket_tts_failed:s1:adjacent_pitch_drift')
        exc.audio_diagnostic=diagnostic
        raise exc
    monkeypatch.setattr(ex,'_synthesize_and_build_timing',fail)
    with pytest.raises(RuntimeError,match='adjacent_pitch_drift'):
        advance(plan,'one','demo.json')
    state=load_control(plan)
    assert state['status']=='blocked' and state['action']=='audio'
    assert state['approvals']==approvals
    failure=json.loads(Path(state['error_ref']).read_text(encoding='utf-8'))
    assert failure['audio_diagnostic']==diagnostic


def test_work_list_counts_all_operations_and_respects_local_tts(plan,monkeypatch):
    monkeypatch.setenv('MANIMIND_TTS_PROVIDER','pocket_tts')
    write(plan,'narration.script',{'script_outline':[{'segment_id':'s1','narration':'你好。'}]})
    listing=work_list(plan,'audio')
    assert listing['totals']['max_sends']==0
    assert len(listing['allowed'])==1
    assert listing['allowed'][0]['task_id']=='audio.complete_narration'
    whole=full_work_list(plan)
    assert whole['totals']['max_sends'] is None
    assert whole['totals']['estimated_sends']==sum(p['totals']['estimated_sends'] for p in whole['phases'])
    assert not state_path(plan).exists()


def test_project_execution_lock_rejects_duplicate_executor(plan):
    with project_lock(plan):
        with pytest.raises(RuntimeError,match='execution_in_progress'):
            with project_lock(plan):pass


def test_rework_preview_is_local_read_only_and_rejects_unknown_shots(plan):
    write(plan,'storyboard.master',{'swiss_shots':[
        {'segment_id':'s1','shot_id':'s1-first'},{'segment_id':'s1','shot_id':'s1-second'}]})
    preview=rework_preview(plan,'final','s1','s1-second')
    assert preview['segment_targets']==['s1'] and preview['audio_locked']
    assert len(preview['work_list']['allowed'])==1
    assert preview['work_list']['allowed'][0]['targets']==['s1-second']
    assert preview['work_list']['totals']['max_sends'] is None
    assert preview['work_list']['totals']['estimated_sends']==4
    assert not state_path(plan).exists()
    with pytest.raises(ValueError,match='unknown_physical_shot'):
        decide(plan,'one',decision='return',checkpoint='final',segment_id='s1',shot_id='not-a-shot',reason='label')
    assert not state_path(plan).exists()
    assert not list(Path(plan.runtime_layout.session_context_root).rglob('feedback-*.json'))


def test_explicit_rework_preview_does_not_count_existing_facts_as_free_reuse(plan):
    for key in ('research.summary','glossary','formula.catalog'):
        write(plan,key,{'value':'candidate'})
    assert work_list(plan,'facts')['totals']['estimated_sends']>0  # still includes writing and audits
    assert rework_preview(plan,'facts')['work_list']['totals']['estimated_sends']>0


def test_interrupted_storyboard_keeps_first_request_inputs_stable_for_response_reuse(plan,monkeypatch):
    from test_executor_review_flow import _install_executor_stubs
    from manimind import executor as ex
    _install_executor_stubs(monkeypatch)
    for _ in range(2):
        current=advance(plan,'one','demo.json')
        if current['checkpoint']=='audio':
            script=json.loads(output_path_for_key(plan,'one',f'{plan.project_id}.narration.script').read_text(encoding='utf-8'))
            timeline=json.loads(timeline_path(plan).read_text(encoding='utf-8'))
            for row in script['script_outline']:
                duration=timeline['segments'][row['segment_id']]['duration_seconds']
                save_timeline(plan,row['segment_id'],[{'text':row['narration'],'start_seconds':0,'end_seconds':duration,'source':'human'}],[],True)
        decide(plan,'one',decision='approve',listening_checks={key:True for key in LISTENING_CHECKS} if current['checkpoint']=='audio' else None)
    paths=[output_path_for_key(plan,'one',f'{plan.project_id}.{key}') for key in ('narration.script','storyboard.master')]
    before=[path.read_bytes() for path in paths]
    generate=ex._call_json_role
    inputs=[]
    interrupted=True
    def call(**kwargs):
        payload=kwargs['payload']
        if kwargs['recipe'].name=='audio-visual-plan':
            inputs.append(payload)
        if interrupted and kwargs['recipe'].name=='swiss-shot-plan':
            raise RuntimeError('local_interruption')
        return generate(**kwargs)
    monkeypatch.setattr(ex,'_call_json_role',call)
    with pytest.raises(RuntimeError,match='local_interruption'):
        advance(plan,'one','demo.json')
    assert [path.read_bytes() for path in paths]==before
    interrupted=False
    current=advance(plan,'reopened','demo.json')
    assert current['checkpoint']=='storyboard'
    assert inputs[0]==inputs[1]
