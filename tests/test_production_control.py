
from manimind import role_executor
import json
from pathlib import Path

import pytest

from test_execution_control import plan
from manimind.artifact_store import output_path_for_key
from manimind.production_control import (advance, decide, load_control, state_path, status,
    save_timeline, require_delivery_approval, work_list, full_work_list, project_lock, rework_preview, LISTENING_CHECKS)
from manimind.runtime_store import _write_json
from manimind.stages import audio as audio_stage
from manimind import production_graph
from manimind.audio_timeline import validate_timeline, timeline_path


def write(plan,key,payload):
    _write_json(output_path_for_key(plan,'one',f'{plan.project_id}.{key}'),payload)


def test_essential_review_runs_all_visuals_without_faking_human_approvals(plan,monkeypatch):
    from test_executor_review_flow import _install_executor_stubs
    from production_fixtures import install_media_tools
    monkeypatch.delenv('MANIMIND_HUMAN_REVIEW',raising=False)
    monkeypatch.setenv('MANIMIND_BATCH_SIZE','1')
    _install_executor_stubs(monkeypatch)
    from manimind.stages import dispatch
    dispatch_calls=[]
    original=dispatch.run_dispatch_stage
    def run_dispatch(**kwargs):
        dispatch_calls.append(kwargs['segment_ids'])
        return original(**kwargs)
    monkeypatch.setattr(dispatch,'run_dispatch_stage',run_dispatch)
    install_media_tools(monkeypatch)
    monkeypatch.setattr('manimind.post_produce.export_batch_preview',
        lambda *args:pytest.fail('essential policy must not encode unused intermediate previews'))
    monkeypatch.setattr('manimind.post_produce.export_review_video',lambda *args:{'video':'fixture-final.mp4'})
    current=advance(plan,'one','demo.json')
    assert current['checkpoint']=='script'
    decide(plan,'one',decision='approve')
    current=advance(plan,'one','demo.json')
    assert current['checkpoint']=='audio'
    script=json.loads(output_path_for_key(plan,'one',f'{plan.project_id}.narration.script').read_text(encoding='utf-8'))
    timeline=json.loads(timeline_path(plan).read_text(encoding='utf-8'))
    for row in script['script_outline']:
        sid=row['segment_id']
        save_timeline(plan,sid,[{'text':row['narration'],'start_seconds':0,
            'end_seconds':timeline['segments'][sid]['duration_seconds'],'source':'human'}],[],True)
    decide(plan,'one',decision='approve',listening_checks={'whole_recording':True})
    current=advance(plan,'one','demo.json')
    assert current['status']=='waiting_for_human' and current['checkpoint']=='final'
    assert dispatch_calls and all(len(targets)==1 for targets in dispatch_calls)
    automated=[row for row in current['approvals'] if row.get('authority')=='automated_checks']
    assert {row['checkpoint'] for row in automated}=={'storyboard','batch'}
    assert all('approved_at' not in row and row.get('validated_at') for row in automated)
    assert {sid for row in automated if row['checkpoint']=='batch' for sid in row['targets']}=={'s1','s2'}
    with pytest.raises(RuntimeError,match='checkpoints_required'):
        require_delivery_approval(plan)
    decide(plan,'one',decision='approve')
    state=load_control(plan)
    final_approval=next(row.copy() for row in state['approvals'] if row['checkpoint']=='final')
    state['approvals']=[row for row in state['approvals'] if not (row['checkpoint']=='batch' and row['targets']==['s2'])]
    production_graph.update(plan,state)
    advance(plan,'one','demo.json')
    require_delivery_approval(plan)
    state=load_control(plan)
    assert next(row for row in state['approvals'] if row['checkpoint']=='final')==final_approval
    assert any(row['checkpoint']=='batch' and row['targets']==['s2'] and
               row.get('reason')=='completed_media_revalidated' and row['authority']=='automated_checks'
               for row in state['approvals'])


def test_public_executor_stops_after_script_and_waits_without_loading_models(plan,monkeypatch):
    from manimind.executor import run_to_review
    for key in ('research.summary','glossary','formula.catalog','style.guide'):
        write(plan,key,{'value':'existing candidate'})
    from test_executor_review_flow import _install_executor_stubs
    _install_executor_stubs(monkeypatch)
    first=run_to_review(plan,'one','demo.json')
    monkeypatch.setattr('manimind.role_executor.load_llm_runtime_config',lambda:pytest.fail('waiting must not load LLM config'))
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


def test_revalidate_batch_coverage_checks_existing_media_and_preserves_human_approvals(plan,monkeypatch):
    from copy import deepcopy
    from manimind import production_control as control
    from manimind.models import TaskStatus
    monkeypatch.delenv('MANIMIND_HUMAN_REVIEW',raising=False)
    for task in plan.execution_tasks:
        if task.id.startswith('render.'):task.status=TaskStatus.COMPLETED
    human={'checkpoint':'final','authority':'human','binding':'actual-user-approved-video','approved_at':'original-time'}
    state={'approvals':[deepcopy(human)],'session_id':'offline'}
    verified=[]
    monkeypatch.setattr(control,'require_prior_approvals',lambda p,s:verified.append('prior'))
    monkeypatch.setattr(control,'_media_valid',lambda p,tid:verified.append(tid) or True)
    monkeypatch.setattr(control,'checkpoint_binding',lambda p,checkpoint,targets,state:'media:'+targets[0])
    control.revalidate_batch_coverage(plan,state)
    checks=[r for r in state['approvals'] if r['checkpoint']=='batch']
    assert {sid for r in checks for sid in r['targets']}=={s.id for s in plan.segments}
    assert len(verified)==1+len(plan.segments) and verified[0]=='prior'
    assert all(r['authority']=='automated_checks' and 'approved_at' not in r for r in checks)
    assert state['approvals'][0]==human
    before=deepcopy(state)
    control.revalidate_batch_coverage(plan,state)
    assert state==before


@pytest.mark.parametrize('failure',['pending','changed_media','stale_approval','stepwise'])
def test_revalidate_batch_coverage_never_grants_checks_for_invalid_or_human_review_work(plan,monkeypatch,failure):
    from copy import deepcopy
    from manimind import production_control as control
    from manimind.models import TaskStatus
    monkeypatch.setenv('MANIMIND_HUMAN_REVIEW','stepwise' if failure=='stepwise' else 'essential')
    for task in plan.execution_tasks:
        if task.id.startswith('render.'):task.status=TaskStatus.COMPLETED
    tasks=[t for t in plan.execution_tasks if t.id.startswith('render.')]
    if failure=='pending':tasks[-1].status=TaskStatus.PENDING
    state={'approvals':[{'checkpoint':'final','authority':'human','binding':'original'}],'session_id':'offline'}
    before=deepcopy(state)
    def prior(*args):
        if failure=='stale_approval':raise RuntimeError('approved_artifacts_changed:final')
    monkeypatch.setattr(control,'require_prior_approvals',prior)
    monkeypatch.setattr(control,'_media_valid',lambda p,tid:failure!='changed_media' or tid!=tasks[-1].id)
    monkeypatch.setattr(control,'checkpoint_binding',lambda p,checkpoint,targets,state:'media:'+targets[0])
    with pytest.raises(RuntimeError,match='batch_approval_coverage_required|batch_media_validation_required|approved_artifacts_changed'):
        control.revalidate_batch_coverage(plan,state)
    assert state==before


@pytest.mark.parametrize('legacy_reference',[False,True])
def test_multi_shot_feedback_survives_each_batch_until_all_requested_shots_finish(plan,monkeypatch,legacy_reference):
    import hashlib
    from manimind import production_control as control
    monkeypatch.delenv('MANIMIND_HUMAN_REVIEW',raising=False)
    path=Path(plan.runtime_layout.session_context_root)/'batch-feedback.json'
    repairs=[{'kind':'timing_only','shot_id':sid,'reason':'Match locked recording.'} for sid in ('s1','s2')]
    _write_json(path,{'shot_targets':['s1','s2'],'repairs':repairs})
    reference={'checkpoint':'batch','target':'batch','segment_id':None,'resolved':False,
               'path':str(path),'sha256':hashlib.sha256(path.read_bytes()).hexdigest()}
    if not legacy_reference:reference['shot_targets']=['s1','s2']
    state={'checkpoint':'batch','status':'waiting_for_human','binding':'fixed','targets':['s1'],
           'next_action':'batch','approvals':[],'feedback':[reference]}
    monkeypatch.setattr(control,'load_control',lambda _:state)
    monkeypatch.setattr(control,'checkpoint_binding',lambda *args:'fixed')
    monkeypatch.setattr(control,'load_execution_task_snapshot',lambda *args:None)
    monkeypatch.setattr(control,'sync_routes',lambda *args:None)
    monkeypatch.setattr(control,'_pending_segments',lambda _:['s2'])
    monkeypatch.setattr('manimind.production_assets.capture_versions',lambda *args:None)
    control._apply_decision(plan,state,'offline',decision='approve',_automatic=True)
    assert not reference['resolved'] and reference['resolved_shot_targets']==['s1']
    assert control.latest_visual_repair(plan,'s2')==repairs[1]
    state.update(status='waiting_for_human',checkpoint='batch',binding='fixed',targets=['s2'])
    monkeypatch.setattr(control,'_pending_segments',lambda _:[])
    control._apply_decision(plan,state,'offline',decision='approve',_automatic=True)
    assert reference['resolved'] and set(reference['resolved_shot_targets'])=={'s1','s2'}
    assert control.latest_visual_repair(plan,'s2') is None


@pytest.mark.parametrize('caption_state',['ready','unconfirmed','render_failed'])
def test_batch_overlaps_only_ready_captions_and_preserves_frozen_targets(plan,monkeypatch,caption_state):
    import threading
    from manimind import production_control as control
    monkeypatch.setenv('MANIMIND_BATCH_SIZE','4')
    for name in ('load_execution_task_snapshot','sync_routes','require_prior_approvals','active_feedback'):
        monkeypatch.setattr(control,name,lambda *args:None)
    monkeypatch.setattr(control,'work_list',lambda *args:{'allowed':[],'bindings':{}})
    monkeypatch.setattr(control,'wait_for_review',lambda p,s,*args:s.update(status='waiting_for_human'))
    plan.production_context={}
    state={'action':'batch','session_id':'offline-batch','targets':['s1'],'batch_size':2}
    barrier=threading.Barrier(2,timeout=3)
    calls=[]
    def inputs(_):
        if caption_state=='unconfirmed':
            raise ValueError('timeline_confirmation_required:s1')
        return {},'current'
    def captions(*args,**kwargs):
        assert kwargs['prepare_review_frames'] is False
        calls.append('captions')
        barrier.wait()
        if caption_state=='render_failed':
            raise RuntimeError('caption_render_failed')
    def dispatch(**kwargs):
        assert kwargs['segment_ids']==['s1']
        calls.append('dispatch')
        if caption_state!='unconfirmed':
            barrier.wait()
    monkeypatch.setattr('manimind.caption_track._inputs',inputs)
    monkeypatch.setattr('manimind.caption_track.render_caption_track',captions)
    monkeypatch.setattr('manimind.stages.dispatch.run_dispatch_stage',dispatch)
    monkeypatch.setattr('manimind.post_produce.export_batch_preview',lambda *args:calls.append('preview') or {})
    if caption_state=='render_failed':
        with pytest.raises(RuntimeError,match='caption_render_failed'):
            production_graph.execute_stage(plan,state)
        assert 'preview' not in calls
    else:
        production_graph.execute_stage(plan,state)
        assert calls[-1]=='preview'
    assert ('captions' in calls)==(caption_state!='unconfirmed')
    assert state['batch_size']==4 and state['targets']==['s1']


def test_old_audio_approval_does_not_imply_heard_sentence_flow_or_prosody(plan):
    from manimind.production_control import require_prior_approvals
    with pytest.raises(RuntimeError,match='listening_confirmation_required'):
        require_prior_approvals(plan,{'approvals':[{'checkpoint':'audio','binding':'old'}]})


def test_audio_cannot_start_before_current_language_audit(plan,monkeypatch):
    state=load_control(plan);state.update(status='ready',action='audio')
    from production_fixtures import freeze_control
    freeze_control(plan,state)
    plan.production_context=None
    write(plan,'narration.script',{'script_outline':[],'narrative_contract':{}})
    monkeypatch.setattr(audio_stage,'synthesize_and_build_timing',lambda **_:pytest.fail('TTS must wait for language audit'))
    with pytest.raises(ValueError,match='preproduction_required'):
        advance(plan,'one','demo.json')


def test_audio_failure_diagnostics_persist_without_reverting_script_approval(plan,monkeypatch):
    from test_executor_review_flow import _install_executor_stubs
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
    monkeypatch.setattr(audio_stage,'synthesize_and_build_timing',fail)
    with pytest.raises(RuntimeError,match='adjacent_pitch_drift'):
        advance(plan,'one','demo.json')
    state=load_control(plan)
    assert state['status']=='blocked' and state['action']=='audio'
    assert state['approvals']==approvals
    failure=json.loads(Path(state['error_ref']).read_text(encoding='utf-8'))
    assert failure['audio_diagnostic']==diagnostic


def test_work_list_counts_all_operations_and_respects_local_tts(plan,monkeypatch):
    state_path(plan).unlink()  # Preview an unstarted new project.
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
    state_path(plan).unlink()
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


def test_multiple_visual_repairs_resolve_all_targets_before_any_state_write(plan):
    state_path(plan).unlink()
    write(plan,'storyboard.master',{'shots':[
        {'shot_id':'s1','text_spans':[{'start_char':0,'end_char':2}],'renderer':'html'},
        {'shot_id':'s2','text_spans':[{'start_char':2,'end_char':4}],'renderer':'manim'}]})
    repairs=[{'shot_id':'s2','reason':'左右点使用同一参数'}, {'shot_id':'s1','reason':'修复标签重叠'}]
    preview=rework_preview(plan,'final',repairs=repairs)
    assert preview['shot_targets']==['s1','s2'] and preview['audio_locked']
    with pytest.raises(ValueError):
        rework_preview(plan,'final',repairs=[*repairs,{'shot_id':'missing','reason':'不存在'}])
    with pytest.raises(ValueError,match='duplicate'):
        rework_preview(plan,'final',repairs=[repairs[0],repairs[0]])
    assert not state_path(plan).exists()


def test_explicit_rework_preview_does_not_count_existing_facts_as_free_reuse(plan):
    for key in ('research.summary','glossary','formula.catalog'):
        write(plan,key,{'value':'candidate'})
    assert work_list(plan,'facts')['totals']['estimated_sends']>0  # still includes writing and audits
    assert rework_preview(plan,'facts')['work_list']['totals']['estimated_sends']>0


def test_timing_only_repair_requires_a_measured_manim_shot(plan,monkeypatch):
    from test_production_graph import prepare_audio,send
    from manimind.production_assets import shot_view
    from manimind.production_control import _read
    monkeypatch.setenv('MANIMIND_HUMAN_REVIEW','stepwise')
    prepare_audio(plan,monkeypatch)
    send(plan,'approve',listening_checks={'whole_recording':True})
    send(plan,'continue')
    board=_read(plan,'storyboard.master')
    board['shots'][0]['renderer']='manim'
    write(plan,'storyboard.master',board)
    measured=shot_view(plan,board['shots'])
    manim=next(row for row in measured if row['renderer']=='manim')
    html=next(row for row in measured if row['renderer']=='html')
    assert 'duration_seconds' not in next(row for row in board['shots'] if row['shot_id']==manim['shot_id'])
    before=load_control(plan)
    repair={'kind':'timing_only','shot_id':manim['shot_id'],'reason':'Match the locked recording duration.'}
    preview=rework_preview(plan,'final',repairs=[repair])
    assert preview['shot_targets']==[manim['shot_id']] and preview['audio_locked']
    with pytest.raises(ValueError,match='timing_only_requires_measured_manim_shot'):
        rework_preview(plan,'final',repairs=[{**repair,'shot_id':html['shot_id']}])
    with pytest.raises(ValueError,match='visual_repairs_required'):
        rework_preview(plan,'final',repairs=[{**repair,'kind':'unknown'}])
    assert load_control(plan)==before


def test_title_return_preview_is_zero_send_and_ordinary_feedback_supersedes_it(plan,monkeypatch):
    import hashlib
    from manimind.production_control import latest_visual_repair
    state_path(plan).unlink()
    write(plan,'storyboard.master',{'shots':[
        {'shot_id':'s1','text_spans':[{'start_char':0,'end_char':2}],'renderer':'html'}]})
    source=Path(plan.runtime_layout.output_dir)/'html/s1/s1/slots.json'
    source.parent.mkdir(parents=True,exist_ok=True)
    source.write_bytes(json.dumps({'css':'css','markup':'markup','cue_code':'cue'}).encode())
    repair={'kind':'title_only','shot_id':'s1','base_candidate_sha256':hashlib.sha256(source.read_bytes()).hexdigest(),
            'changes':{'title':'明确新标题'}}
    preview=rework_preview(plan,'final',repairs=[repair])
    assert preview['work_list']['totals']['estimated_sends']==0
    assert preview['work_list']['pricing']['unknown_cost_sends']==0
    assert not state_path(plan).exists()
    monkeypatch.setattr('manimind.production_control.active_feedback',lambda _: [
        {'repairs':[repair]}, {'shot_targets':['s1'],'reason':'现在调整图形布局'}])
    assert latest_visual_repair(plan,'s1') is None


def test_interrupted_storyboard_keeps_first_request_inputs_stable_for_response_reuse(plan,monkeypatch):
    from test_executor_review_flow import _install_executor_stubs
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
    generate=role_executor.call_json_role
    inputs=[]
    interrupted=True
    def call(**kwargs):
        payload=kwargs['payload']
        if kwargs['recipe'].name=='audio-visual-plan':
            inputs.append(payload)
        if interrupted and kwargs['recipe'].name=='swiss-shot-plan':
            raise RuntimeError('local_interruption')
        return generate(**kwargs)
    monkeypatch.setattr(role_executor,'call_json_role',call)
    with pytest.raises(RuntimeError,match='local_interruption'):
        advance(plan,'one','demo.json')
    assert [path.read_bytes() for path in paths]==before
    interrupted=False
    current=advance(plan,'reopened','demo.json')
    assert current['checkpoint']=='storyboard'
    assert inputs[0]==inputs[1]


def test_first_canonical_status_is_read_only_and_keeps_the_callers_task_view(plan):
    from copy import deepcopy
    root = Path(plan.runtime_layout.project_context_dir).parent.parent.parent
    before_files = {str(path): path.read_bytes() for path in root.rglob('*') if path.is_file()}
    before_plan = deepcopy(plan.to_dict())

    first = status(plan)
    second = status(plan)

    assert first == second
    assert first['project_id'] == plan.project_id and first['session_id'] is None
    assert first['current_stage'] == 'prestart' and first['rendered_tasks'] == []
    assert first['task_results'] == before_plan['execution_tasks']
    assert first['review_status'] == 'pending' and first['review_evidence'] is None
    assert plan.to_dict() == before_plan
    assert {str(path): path.read_bytes() for path in root.rglob('*') if path.is_file()} == before_files
    assert not production_graph.database_path(plan).exists()


def test_no_graph_status_reads_legacy_task_projection_without_overwriting_it(plan):
    from copy import deepcopy
    from manimind.models import PipelineStage
    completed = {PipelineStage.INGEST, PipelineStage.SUMMARIZE, PipelineStage.PLAN, PipelineStage.DISPATCH}
    rows = []
    for task in plan.execution_tasks:
        row = task.to_dict()
        if task.stage in completed:
            row['status'] = 'completed'
        elif task.id == 'review.outputs':
            row.update(status='in_progress', last_progress='reading actual frames', last_progress_at='2026-11-29T00:00:00Z')
        rows.append(row)
    project = Path(plan.runtime_layout.project_context_dir)
    _write_json(project / 'execution-tasks.json', {'project_id': plan.project_id, 'execution_tasks': rows})
    _write_json(project / 'state.json', {'project_id': plan.project_id, 'current_stage': 'prestart'})
    directory = project.parent.parent.parent
    before_files = {str(path): path.read_bytes() for path in directory.rglob('*') if path.is_file()}
    before_plan = deepcopy(plan.to_dict())

    first = status(plan)
    second = status(plan)

    assert first == second and first['task_results'] == rows
    assert first['current_stage'] == 'review' and first['review_status'] == 'in_progress'
    assert first['rendered_tasks'] == [row['id'] for row in rows if row['stage'] == 'dispatch']
    assert plan.to_dict() == before_plan
    assert {str(path): path.read_bytes() for path in directory.rglob('*') if path.is_file()} == before_files
    assert not production_graph.database_path(plan).exists()


def test_canonical_status_uses_graph_task_results_without_changing_stale_plan(plan):
    from copy import deepcopy
    from manimind.models import PipelineStage, TaskStatus
    from manimind.production_control import ensure_control
    ensure_control(plan)
    state = load_control(plan)
    state.update(status='ready', action='final', session_id='persisted-origin', targets=[], active_work=None)
    for task in plan.execution_tasks:
        if task.stage in {PipelineStage.INGEST, PipelineStage.SUMMARIZE, PipelineStage.PLAN, PipelineStage.DISPATCH}:
            task.status = TaskStatus.COMPLETED
        elif task.id == 'review.outputs':
            task.status = TaskStatus.IN_PROGRESS
    expected_rendered = [task.id for task in plan.execution_tasks if task.stage == PipelineStage.DISPATCH]
    state['task_results'] = [task.to_dict() for task in plan.execution_tasks]
    production_graph.update(plan, state)
    evidence = output_path_for_key(plan, 'unused', f'{plan.project_id}.review.evidence')
    _write_json(evidence, {'render_evidence': []})
    for task in plan.execution_tasks:
        task.status = TaskStatus.PENDING
    before_plan = deepcopy(plan.to_dict())
    directory = Path(plan.runtime_layout.project_context_dir).parent.parent.parent
    # SQLite mode=ro may create/update WAL connection sidecars; production
    # bytes and checkpoint records remain read-only.
    before_files = {str(path): path.read_bytes() for path in directory.rglob('*')
                    if path.is_file() and not path.name.endswith(('.sqlite3-wal', '.sqlite3-shm'))}

    result = status(plan)

    assert result['session_id'] == 'persisted-origin'
    assert result['rendered_tasks'] == expected_rendered
    assert result['current_stage'] == 'review' and result['review_status'] == 'in_progress'
    assert result['review_evidence'] == str(evidence)
    assert result['task_results'] == state['task_results'] and result['active_work'] is None
    assert plan.to_dict() == before_plan
    assert {str(path): path.read_bytes() for path in directory.rglob('*')
            if path.is_file() and not path.name.endswith(('.sqlite3-wal', '.sqlite3-shm'))} == before_files


def test_first_migration_preview_does_not_create_an_index_or_any_project_file(plan):
    from copy import deepcopy
    from manimind.production_control import migration_preview
    directory = Path(plan.runtime_layout.project_context_dir).parent.parent.parent
    before_files = {str(path): path.read_bytes() for path in directory.rglob('*') if path.is_file()}
    before_plan = deepcopy(plan.to_dict())

    first = migration_preview(plan)
    second = migration_preview(plan)

    assert first == second and first['read_only'] and not first['migrated']
    assert first['model_calls'] == 0 and first['unresolved_sends'] == 0
    assert plan.to_dict() == before_plan
    assert {str(path): path.read_bytes() for path in directory.rglob('*') if path.is_file()} == before_files


@pytest.mark.parametrize('preview', ['work-list', 'full-work-list', 'rework-facts'])
def test_first_work_estimates_leave_directory_and_caller_unchanged(plan, preview):
    from copy import deepcopy
    directory = Path(plan.runtime_layout.project_context_dir).parent.parent.parent
    before_files = {str(path): path.read_bytes() for path in directory.rglob('*') if path.is_file()}
    before_plan = deepcopy(plan.to_dict())
    if preview == 'work-list':
        query = lambda: work_list(plan, read_only=True)
    elif preview == 'full-work-list':
        query = lambda: full_work_list(plan)
    else:
        query = lambda: rework_preview(plan, 'facts')

    first = query()
    second = query()

    assert first == second
    assert plan.to_dict() == before_plan
    assert {str(path): path.read_bytes() for path in directory.rglob('*') if path.is_file()} == before_files
    assert not production_graph.database_path(plan).exists()


@pytest.mark.parametrize('command, arguments, message', [
    ('role-exec', ['coordinator', 'plan'], 'role-exec 仅支持 --preview-only'),
    ('finalize', ['--tts-provider', 'f5_tts'], 'finalize_tts_provider_retired'),
])
def test_retired_cli_actions_reject_before_reading_project(monkeypatch, command, arguments, message):
    from manimind import main as cli
    monkeypatch.setattr('sys.argv', ['manimind', command, 'not-read.json', *arguments])
    monkeypatch.setattr(cli, '_build_plan_model_from_manifest',
                        lambda *_: pytest.fail('retired action must not load or migrate a project'))
    with pytest.raises(SystemExit, match=message):
        cli.main()


def test_finalize_voice_option_rejects_before_migration():
    from manimind.post_produce import finalize_delivery
    with pytest.raises(ValueError, match='finalize_tts_provider_retired'):
        finalize_delivery(None, 'not-started', tts_provider='f5_tts')


def test_pending_script_uses_producer_record_time_when_filesystem_times_tie(plan, monkeypatch):
    from types import SimpleNamespace
    import os
    from manimind.production_control import pending_script
    from manimind.models import PipelineStage

    old_script = {'full_narration': '这是第一份旧稿。', 'narrative_contract': {
        'central_question': '问题', 'throughline': '主线', 'ending_answer': '答案'}}
    new_script = {**old_script, 'full_narration': '这是第二份新稿。'}
    old_meta = {'request': {'attempt_id': 22, 'send_finished_at': '2026-11-30T00:00:20Z'}}
    new_meta = {'request': {'attempt_id': 1, 'send_finished_at': '2026-11-30T00:00:10Z',
                            'cache_hit': True, 'new_sends': 0}}
    replies = iter([(old_script, old_meta), (new_script, new_meta)])
    identities = iter(['0' * 32, 'f' * 32])
    stamps = iter([1_800_000_000_000_000_001, 1_800_000_000_000_000_002])
    monkeypatch.setattr(role_executor, 'build_prompt_bundle', lambda **_: SimpleNamespace(
        packet={}, prompt_sections=[], system_prompt='', user_prompt=''))
    monkeypatch.setattr(role_executor, 'generate_json_for_role', lambda **_: next(replies))
    monkeypatch.setattr(role_executor, 'uuid4', lambda: SimpleNamespace(hex=next(identities)))
    monkeypatch.setattr(role_executor.time, 'time_ns', lambda: next(stamps))
    for _ in range(2):
        role_executor._execute_role(cfg=object(), plan=plan, session_id='candidate-order',
            role_id='coordinator', stage=PipelineStage.PLAN, task_id='plan.storyboard',
            recipe=SimpleNamespace(name='continuous-script'), payload={}, prompt_cache=None,
            production=True, persist=False)

    folder = Path(plan.runtime_layout.session_context_root) / 'candidate-order' / 'script-preparation'
    paths = sorted(folder.glob('*.json'))
    assert len(paths) == 2
    for path in paths:
        os.utime(path, ns=(1_700_000_000_000_000_000, 1_700_000_000_000_000_000))
    before = {path: path.read_bytes() for path in paths}
    current = {'session_id': 'candidate-order'}
    assert pending_script(plan, current)[0]['full_narration'] == new_script['full_narration']
    records = [json.loads(path.read_text(encoding='utf-8')) for path in paths]
    assert [record['recorded_at_ns'] for record in records] == [
        1_800_000_000_000_000_001, 1_800_000_000_000_000_002]
    assert [record['request'] for record in records] == [old_meta['request'], new_meta['request']]
    assert [record['response'] for record in records] == [old_script, new_script]
    assert pending_script(plan, current)[0]['full_narration'] == new_script['full_narration']
    assert {path: path.read_bytes() for path in paths} == before


def test_pending_script_reads_legacy_candidates_by_nanosecond_mtime(plan):
    import os
    from manimind.production_control import pending_script

    folder = Path(plan.runtime_layout.session_context_root) / 'legacy-order' / 'script-preparation'
    folder.mkdir(parents=True)
    for index, text in enumerate(['这是第一份旧稿。', '这是第二份新稿。']):
        path = folder / f'legacy-{index}.json'
        _write_json(path, {'recipe': 'continuous-script', 'writing_version': 3,
            'response': {'full_narration': text, 'narrative_contract': {
                'central_question': '问题', 'throughline': '主线', 'ending_answer': '答案'}}})
        stamp = 1_700_000_000_000_000_000 + index * 1000
        os.utime(path, ns=(stamp, stamp))
    assert pending_script(plan, {'session_id': 'legacy-order'})[0]['full_narration'] == '这是第二份新稿。'


@pytest.mark.parametrize('path', ['manual', 'automatic', 'recovery'])
def test_locked_shot_duration_is_checked_before_approving_the_batch(plan, monkeypatch, path):
    from manimind import production_control as control
    from manimind.models import TaskStatus
    monkeypatch.delenv('MANIMIND_HUMAN_REVIEW', raising=False)
    state = {'status':'waiting_for_human','checkpoint':'batch','binding':'bound','targets':['s1'],
             'approvals':[], 'feedback':[], 'session_id':'offline'}
    evidence = {'render_evidence':[{'segment_id':'s1', 'metadata':{
        'visual_quality':{'duration_seconds':28.265367}}}]}
    monkeypatch.setattr(control, 'checkpoint_binding', lambda *a, **k:'bound')
    monkeypatch.setattr(control, '_read', lambda plan, key:{'shots':[{}]} if key=='storyboard.master' else evidence)
    monkeypatch.setattr('manimind.production_assets.shot_view', lambda *a:[{'segment_id':'s1','duration_seconds':27.233333333333334}])
    monkeypatch.setattr('manimind.production_assets.capture_versions', lambda *a:None)
    monkeypatch.setattr(control, '_media_valid', lambda *a:True)
    for task in plan.execution_tasks:
        if task.id.startswith('render.'):
            task.status = TaskStatus.COMPLETED
    with pytest.raises(ValueError, match='shot_duration_mismatch:s1') as failure:
        if path == 'automatic':
            control.wait_for_review(plan, state, 'batch', 'batch', ['s1'])
        elif path == 'recovery':
            control.revalidate_batch_coverage(plan, state)
        else:
            control.validate_decision(plan, state, {'decision':'approve','checkpoint':'batch'})
    assert state['approvals'] == []
    from manimind.failure import failure_summary
    assert failure_summary(failure.value)['category'] == 'audio_video_duration_mismatch'
    assert state['status'] == 'waiting_for_human'
