import copy
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from test_executor_review_flow import prepared_review
from manimind.artifact_store import output_path_for_key
from manimind.execution_control import digest
from manimind.review_evidence import (review_units,audit_visual_units,pack_units,compact_final_payload,
                                      measure_review_packets,unit_packet)
from production_fixtures import unit_review_reply


def test_image_packing_accounts_for_body_bytes_as_well_as_image_count():
    def unit(index):
        return {'unit_id':str(index),'frames':[{'sha256':str(index),'image_bytes':4*1024*1024}]}
    batches=pack_units([unit(1),unit(2)])
    assert len(batches)==2


def test_final_payload_bounds_audit_prose_and_keeps_original_receipts():
    text='证据'*10000
    check={'status':'ok','evidence':text,'unexpected':text}
    receipt={'candidate_sha256':'candidate','status':'pass','audit':{
        'evidence_checks':[{'name':'mathematics',**check}],'continuity_pairs':[text]}}
    script={'narrative_contract':{},'script_outline':[],'production_quality':{'final_audit':receipt}}
    audit={'unit_id':'shot','binding':'hash','status':'ok','check':check,
           'swiss_check':{name:check for name in ('system','flatness','hierarchy','chart_match')},
           'request':{'usage':text},'unexpected':text}
    result=compact_final_payload(SimpleNamespace(project_id='p',title='title'),script,[],[audit])
    summary=result['visual_audits'][0]
    assert len(summary['check']['evidence'])==600 and summary['check']['truncated']
    assert len(summary['swiss_check']['system']['evidence'])==240
    assert len(result['preparation_audit']['checks'][0]['evidence'])==240
    assert len(json.dumps(result))<20000
    assert audit['check']['evidence']==receipt['audit']['evidence_checks'][0]['evidence']==text


def test_offline_packet_measurement_reads_real_images_without_creating_audits(prepared_review):
    plan=prepared_review
    def read(key):return json.loads(output_path_for_key(plan,'session-1',f'{plan.project_id}.{key}').read_text(encoding='utf-8'))
    root=Path(plan.runtime_layout.project_context_dir)/'visual-audits'
    before={str(p):p.read_bytes() for p in root.glob('*.json')}
    measured=measure_review_packets(plan,read('narration.script'),read('review.evidence')['render_evidence'])
    assert measured['status']=='measured' and measured['totals']['images']>0
    assert measured['totals']['max_sends'] is None and measured['totals']['max_output_tokens'] is None
    assert measured['totals']['estimated_sends']==2*len(measured['packets'])
    assert measured['totals']['text_utf8_bytes']==sum(p['text_utf8_bytes'] for p in measured['packets'])
    assert before=={str(p):p.read_bytes() for p in root.glob('*.json')}


def test_changed_frame_is_rejected_before_building_request(tmp_path):
    path=tmp_path/'frame.png';path.write_bytes(b'changed after binding')
    with pytest.raises(ValueError,match='review_frame_changed'):
        unit_packet([{'frames':[{'path':str(path),'sha256':'old binding'}]}])


def test_human_final_script_style_cannot_block_media_review_but_media_failure_still_can(prepared_review):
    from manimind.artifact_store import review_input_bindings
    from manimind.production_quality import PRODUCTION_VERSION,fingerprint,script_content
    from manimind.review_workflow import require_current_review_draft
    from manimind.runtime_store import _write_json
    import hashlib

    plan=prepared_review
    path=output_path_for_key(plan,'session-1',f'{plan.project_id}.narration.script')
    script=json.loads(path.read_text(encoding='utf-8'))
    script['full_narration']=''.join(row['narration'] for row in script['script_outline'])
    submitted=Path(plan.runtime_layout.session_context_root)/'session-1/script-imports/human-final.json'
    _write_json(submitted,{'script':script})
    script['production_quality']={'version':PRODUCTION_VERSION,
        'script_sha256':fingerprint(script_content(script['script_outline'],script['narrative_contract'])),
        'human_authority':{'decision':'use_exact_text',
            'submission':{'path':str(submitted),'sha256':hashlib.sha256(submitted.read_bytes()).hexdigest()}}}
    _write_json(path,script)
    events=Path(plan.runtime_layout.session_context_root)/'session-1/events.jsonl'
    records=[json.loads(line) for line in events.read_text(encoding='utf-8').splitlines()]
    for record in records:
        if record.get('event')=='review.draft':
            draft=record['payload']
            draft['script_quality']={'has_hooks':False}
            draft['input_bindings']=review_input_bindings(plan,'session-1')
    events.write_text('\n'.join(json.dumps(record) for record in records),encoding='utf-8')
    assert require_current_review_draft(plan,'session-1')['script_quality']['has_hooks'] is False
    for record in records:
        if record.get('event')=='review.draft':
            record['payload']['evidence_checks'].append({'name':'render_integrity','status':'block'})
    events.write_text('\n'.join(json.dumps(record) for record in records),encoding='utf-8')
    with pytest.raises(RuntimeError,match='review_evidence_checks_failed'):
        require_current_review_draft(plan,'session-1')


def test_legacy_visual_judge_cannot_send_requests_or_create_audits(tmp_path):
    plan=SimpleNamespace(runtime_layout=SimpleNamespace(project_context_dir=str(tmp_path)))
    with pytest.raises(RuntimeError,match='automatic_visual_review_removed'):
        audit_visual_units(plan,'unused',SimpleNamespace(),[],
                           lambda **kwargs:pytest.fail('retired judge must never be called'))
    assert not (tmp_path/'visual-audits').exists()


def test_final_stage_admits_no_model_review_operations(prepared_review):
    from manimind.production_control import work_list
    work=work_list(prepared_review,'final')
    assert all(row['stage']!='review' for row in work['allowed'])
    assert all(row.get('local_compute') and row['max_sends']==0 for row in work['allowed'])


def test_legacy_ai_repair_is_retired_and_valid_media_is_preserved(prepared_review):
    from manimind import production_control as control
    from manimind.models import TaskStatus
    plan=prepared_review
    sid=plan.segments[0].id
    before={p:p.read_bytes() for p in Path(plan.runtime_layout.output_dir).rglob('*.mp4')}
    state=control.load_control(plan)
    state.update(action='repair',targets=[sid],feedback=[
        {'authority':'independent_review','segment_id':sid,'resolved':False}])
    for task in plan.execution_tasks:
        if task.id.startswith('render.'+sid+'.'):task.status=TaskStatus.PENDING
    control._retire_visual_review_feedback(plan,state)
    assert state['action']=='captions' and state['targets']==[]
    assert state['feedback'][0]['resolution']=='automatic_visual_review_removed'
    restored=[a for a in state['approvals'] if a.get('reason','').startswith('automatic_visual_review_removed')]
    assert restored and all(a['authority']=='automated_checks' and a['validated_at'] and 'approved_at' not in a for a in restored)
    assert before=={p:p.read_bytes() for p in before}
    assert all(t.status==TaskStatus.COMPLETED for t in plan.execution_tasks if t.id.startswith('render.'+sid+'.'))


def test_retiring_ai_feedback_does_not_cancel_a_user_repair(prepared_review):
    from manimind import production_control as control
    plan=prepared_review
    sid=plan.segments[0].id
    manual={'segment_id':sid,'resolved':False,'reason':'用户要求修改这个镜头'}
    state={'action':'repair','targets':[sid],'feedback':[
        {'authority':'independent_review','segment_id':sid,'resolved':False},manual]}
    control._retire_visual_review_feedback(plan,state)
    assert state['action']=='repair' and state['targets']==[sid]
    assert not manual['resolved']


def test_interrupted_ai_repair_restores_hash_verified_existing_media(prepared_review):
    from manimind import production_control as control
    from manimind.production_assets import capture_versions
    plan=prepared_review
    sid=plan.segments[0].id
    state=control.load_control(plan)
    capture_versions(plan,state)
    evidence=control._read(plan,'review.evidence')['render_evidence']
    html=next(row for row in evidence if row['worker_role']=='html_worker')
    target=Path(html['metadata']['swiss_production']['shots'][0]['html_path'])
    original=target.read_bytes()
    target.write_bytes(b'interrupted candidate replaced the conventional view')
    state.update(action='repair',targets=[sid],feedback=[
        {'authority':'independent_review','segment_id':sid,'resolved':False}])
    control._retire_visual_review_feedback(plan,state)
    assert target.read_bytes()==original
    assert state['action']=='captions'


@pytest.mark.parametrize('status',['warn','block'])
def test_design_diagnostics_do_not_block_technical_delivery_but_bad_media_does(prepared_review,status):
    from manimind.production_quality import require_media_quality
    evidence=json.loads(output_path_for_key(prepared_review,'session-1',f'{prepared_review.project_id}.review.evidence').read_text(encoding='utf-8'))
    entry=copy.deepcopy(next(row for row in evidence['render_evidence']
        if not row.get('metadata',{}).get('swiss_production') and row.get('metadata',{}).get('visual_quality')))
    quality=entry['metadata']['visual_quality']
    quality.update(status=status,technical_status='pass',issues=[{'reason':'too_many_small_labels'}])
    require_media_quality([entry])
    quality['technical_status']='block'
    with pytest.raises(ValueError,match='visual_quality_required'):require_media_quality([entry])
    quality['technical_status']='pass'
    video=next(Path(p) for p in entry['artifact_files'] if p.endswith('.mp4'))
    video.write_bytes(video.read_bytes()+b' changed')
    with pytest.raises(ValueError,match='visual_quality_version_mismatch'):require_media_quality([entry])
