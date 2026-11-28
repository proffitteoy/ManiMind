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


def test_actual_image_audits_reuse_unchanged_units_and_only_recheck_changed_claim(prepared_review):
    plan=prepared_review
    def read(key):return json.loads(output_path_for_key(plan,'session-1',f'{plan.project_id}.{key}').read_text(encoding='utf-8'))
    units=review_units(plan,read('review.evidence')['render_evidence'],read('narration.script'))
    cfg=SimpleNamespace(review=SimpleNamespace(model='independent-image-fixture',wire_api='responses'))
    calls=[]
    def call(**kwargs):
        calls.append(kwargs)
        assert kwargs['images'] and all(image['data_url'].startswith('data:image/') for image in kwargs['images'])
        return unit_review_reply(kwargs['payload']),{'model':'fixture'}
    first=audit_visual_units(plan,'images',cfg,units,call)
    assert len(first)==len(units)
    before=len(calls)
    audit_visual_units(plan,'reopened',cfg,units,call)
    assert len(calls)==before
    changed=copy.deepcopy(units)
    changed[0]['narration']+='修正这一镜的结论范围。'
    changed[0]['binding']=digest({k:v for k,v in changed[0].items() if k!='binding'})
    audit_visual_units(plan,'claim-change',cfg,changed,call)
    assert len(calls)==before+1
    assert [u['unit_id'] for u in calls[-1]['payload']['units']]==[changed[0]['unit_id']]


def test_image_packing_accounts_for_body_bytes_as_well_as_image_count():
    def unit(index):
        return {'unit_id':str(index),'frames':[{'sha256':str(index),'image_bytes':4*1024*1024}]}
    batches=pack_units([unit(1),unit(2)])
    assert len(batches)==2


def test_parallel_image_audits_keep_successes_when_another_package_fails(prepared_review,monkeypatch):
    import threading
    from manimind import production_control as control
    units=review_units(prepared_review,control._read(prepared_review,'review.evidence')['render_evidence'],
                       control._read(prepared_review,'narration.script'))[:2]
    assert len(units)==2
    monkeypatch.setenv('MANIMIND_REVIEW_MAX_WORKERS','2')
    monkeypatch.setattr('manimind.review_evidence.pack_units',lambda selected,**_: [[u] for u in selected])
    barrier=threading.Barrier(2,timeout=3)
    calls=[]
    failing=True
    def call(**kwargs):
        uid=kwargs['payload']['units'][0]['unit_id']
        calls.append(uid)
        if failing:
            barrier.wait()
            if uid==units[1]['unit_id']:
                raise RuntimeError('offline image request failed')
        return unit_review_reply(kwargs['payload']),{}
    cfg=SimpleNamespace(review=SimpleNamespace(model='parallel-image-fixture'))
    with pytest.raises(RuntimeError,match='offline image request failed'):
        audit_visual_units(prepared_review,'images',cfg,units,call)
    assert sorted(calls)==sorted(u['unit_id'] for u in units)
    failing=False
    audits=audit_visual_units(prepared_review,'images-resumed',cfg,units,call)
    assert calls[-1]==units[1]['unit_id'] and len(calls)==3
    assert [a['unit_id'] for a in audits]==[u['unit_id'] for u in units]


def test_changed_review_skill_invalidates_cached_image_approval(prepared_review,monkeypatch):
    from manimind import prompt_system
    plan=prepared_review
    def read(key):return json.loads(output_path_for_key(plan,'session-1',f'{plan.project_id}.{key}').read_text(encoding='utf-8'))
    units=review_units(plan,read('review.evidence')['render_evidence'],read('narration.script'))
    cfg=SimpleNamespace(review=SimpleNamespace(model='skill-fixture'))
    calls=[]
    def call(**kwargs):
        calls.append(kwargs['payload'])
        return unit_review_reply(kwargs['payload']),{}
    audit_visual_units(plan,'before',cfg,units,call)
    before=len(calls)
    load=prompt_system.load_skill_prompt
    monkeypatch.setattr(prompt_system,'load_skill_prompt',lambda name:load(name)+'\n更新逐镜核验要求')
    audit_visual_units(plan,'after',cfg,units,call)
    assert len(calls)==2*before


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


def test_ordinary_image_resource_change_keeps_valid_math_image_audits(prepared_review):
    plan=prepared_review
    def read(key):return json.loads(output_path_for_key(plan,'session-1',f'{plan.project_id}.{key}').read_text(encoding='utf-8'))
    units=review_units(plan,read('review.evidence')['render_evidence'],read('narration.script'))
    units[0]['formulas']=[]
    units[0]['binding']=digest({k:v for k,v in units[0].items() if k!='binding'})
    # This test explicitly assigns a source formula to a visual unit; formulas
    # are no longer inserted into the first manuscript paragraph.
    for unit in units[1:]:
        unit['formulas']=[read('formula.catalog')['items'][0]['formula']]
        unit['binding']=digest({k:v for k,v in unit.items() if k!='binding'})
    assert any(u['formulas'] for u in units[1:])
    cfg=SimpleNamespace(review=SimpleNamespace(model='resource-fixture'))
    calls=[]
    def call(**kwargs):
        calls.append(kwargs['payload'])
        return unit_review_reply(kwargs['payload']),{}
    audit_visual_units(plan,'one',cfg,units,call)
    before=len(calls)
    policy=Path(plan.runtime_layout.project_context_dir)/'execution-policy.json'
    policy.write_text(json.dumps({'profiles':{'visual_audit':{'output_tokens':4000}}}),encoding='utf-8')
    audit_visual_units(plan,'two',cfg,units,call)
    assert len(calls)==before+1
    assert [u['unit_id'] for u in calls[-1]['units']]==[units[0]['unit_id']]
