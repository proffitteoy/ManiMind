import hashlib
import json
from pathlib import Path

import pytest

from test_execution_control import plan
from manimind.stages import audio as executor
from manimind.execution_control import digest
from manimind.contract_store import audio_output_contract
from manimind.runtime_store import _write_json
from manimind.tts import build_prosody_text


def test_semantic_groups_change_only_tts_punctuation():
    source='我们先观察局部结构，再比较不同尺度，最后检查结论。'
    groups=[{'text':'我们先观察局部结构，再比较不同尺度，','pause_after':'sentence'},
            {'text':'最后检查结论。','pause_after':'none'}]
    assert build_prosody_text(source,groups,[])=='我们先观察局部结构，再比较不同尺度。最后检查结论。'
    assert ''.join(row['text'] for row in groups)==source


@pytest.mark.parametrize('source,groups,spans,error',[
    ('原稿。',[{'text':'改稿。','pause_after':'none'}],[],'exact_text'),
    ('值为3.14。',[{'text':'值为3.','pause_after':'short'},{'text':'14。','pause_after':'none'}],[],'protected'),
    ('We use U.S. methods.',[{'text':'We use U.','pause_after':'short'},{'text':'S. methods.','pause_after':'none'}],[],'protected'),
    ('令 x plus two 成立。',[{'text':'令 x plus','pause_after':'short'},{'text':' two 成立。','pause_after':'none'}],
     [{'start_char':2,'end_char':12}],'protected'),
    ('先观察，再比较。',[{'text':'先观察','pause_after':'short'},{'text':'，再比较。','pause_after':'none'}],[],'before_punctuation'),
])
def test_unsafe_boundaries_or_rewrites_are_rejected(source,groups,spans,error):
    with pytest.raises(ValueError,match=error):
        build_prosody_text(source,groups,spans)


def setup_reading(plan):
    source='我们先观察局部结构，再比较不同尺度，最后检查结论。'
    _write_json(Path(plan.runtime_layout.project_context_dir)/'spoken-narration.json',
        {'candidate':{'full_spoken_text':source,'replacements':[]},'status':'pass'})
    rows=[{'segment_id':'s1','narration':source,'spoken_text':source}]
    return source,rows


def install_model(monkeypatch, *, first_block=False, invalid_audit=False):
    calls=[]
    def generate(**kwargs):
        payload=json.loads(kwargs['prompt'])
        calls.append((kwargs['role_id'],payload))
        operation='prosody' if kwargs['role_id']=='coordinator' else 'prosody-audit'
        assert json.loads(kwargs['instructions']) == {
            'operation':operation,'output_contract':audio_output_contract(operation)}
        if kwargs['role_id']=='coordinator':
            result={'source_sha256':payload['source_sha256'],'groups':[
                {'text':'我们先观察局部结构，再比较不同尺度，','pause_after':'sentence'},
                {'text':'最后检查结论。','pause_after':'none'}]}
            if len(calls)>2:assert payload['audit_feedback']['status']=='block'
        else:
            assert payload['tts_text']=='我们先观察局部结构，再比较不同尺度。最后检查结论。'
            blocked=first_block and len(calls)==2
            result={'candidate_sha256':payload['candidate_sha256'],'status':'block' if blocked else 'pass',
                'checks':[{'name':name,'status':'block' if blocked else 'pass','evidence':'已核对本稿的条件、原词句及停顿。'}
                          for name in ('coverage','semantic_boundaries','protected_readings','pacing')]}
            if invalid_audit:result['candidate_sha256']='old candidate'
        return kwargs['validate'](result),{'route':'offline-fixture'}
    monkeypatch.setattr(executor,'generate_json_for_role',generate)
    return calls


@pytest.mark.parametrize('first_block',[False,True])
def test_prosody_is_independently_audited_repaired_and_reused(plan,monkeypatch,first_block):
    source,rows=setup_reading(plan)
    calls=install_model(monkeypatch,first_block=first_block)
    result=executor.prepare_narration_prosody(plan,'prosody-test',rows,object())
    assert result['status']=='pass' and result['tts_text']!=source
    assert result['tts_text_sha256']==hashlib.sha256(result['tts_text'].encode()).hexdigest()
    assert len(calls)==(4 if first_block else 2)
    before=len(calls)
    assert executor.prepare_narration_prosody(plan,'new-session',rows,object())==result
    assert len(calls)==before
    assert not (Path(plan.runtime_layout.project_context_dir)/'prosody-pending.json').exists()


def test_wrong_independent_audit_cannot_reach_tts(plan,monkeypatch):
    _,rows=setup_reading(plan)
    install_model(monkeypatch,invalid_audit=True)
    with pytest.raises(ValueError,match='prosody_audit_invalid'):
        executor.prepare_narration_prosody(plan,'prosody-test',rows,object())
    assert not (Path(plan.runtime_layout.project_context_dir)/'narration-prosody.json').exists()


def test_changed_cached_tts_text_is_not_silently_reused(plan,monkeypatch):
    _,rows=setup_reading(plan)
    install_model(monkeypatch)
    executor.prepare_narration_prosody(plan,'prosody-test',rows,object())
    path=Path(plan.runtime_layout.project_context_dir)/'narration-prosody.json'
    value=json.loads(path.read_text(encoding='utf-8'));value['tts_text']='被替换的稿件。'
    _write_json(path,value)
    monkeypatch.setattr(executor,'generate_json_for_role',lambda **_:pytest.fail('tampered receipt must stop'))
    with pytest.raises(ValueError,match='prosody_cache_changed'):
        executor.prepare_narration_prosody(plan,'prosody-test',rows,object())
