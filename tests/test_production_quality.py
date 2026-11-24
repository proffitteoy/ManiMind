"""Regression cases for the failures observed in the first real trial."""
import copy
import json
from pathlib import Path

import pytest

from manimind.audio_quality import inspect_wav
from manimind.production_quality import (fingerprint, validate_script, require_script_audit,
                                         require_preproduction, PRODUCTION_VERSION, policy_fingerprint, text_units)
from production_fixtures import coordinator_reply,audit_reply,write_voice


def candidate():
    reply=coordinator_reply({'script_outline':[
        {'segment_id':'a','narration':'把同一时刻的两次采样排成一个点。','formulas':['(x(t),x(t+tau))']},
        {'segment_id':'b','narration':'这些点组成点云，接着比较它在不同距离下的连接关系。','formulas':[]} ]},{})
    return {'segments':reply['script_outline'],'narrative_contract':reply['narrative_contract']}


def test_presence_of_bridge_fields_cannot_mask_broken_state_handoff():
    draft=candidate()
    draft['segments'][1]['input_from']='unrelated-segment'
    draft['segments'][0]['bridge_to_next']='接下来'
    assert any(i['reason']=='broken_handoff' for i in validate_script(draft['segments'],draft['narrative_contract']))


def test_screen_budget_counts_simultaneous_text_and_rejects_paragraph_dump():
    draft=candidate()
    draft['segments'][0]['visual_beats'][0]['on_screen_text']=['很长的解释'*20]
    assert any(i['reason']=='screen_text_over_budget' for i in validate_script(draft['segments'],draft['narrative_contract']))


def test_full_script_audit_rejects_hallucinated_transition_quotes():
    draft=candidate()
    audit=audit_reply(draft)
    audit['continuity_pairs'][0]['from_quote']='前文没有说过的结论'
    with pytest.raises(ValueError,match='unsupported_continuity_claim'):
        require_script_audit(audit,draft,phase='final')


def test_edits_invalidate_the_previous_mathematical_and_editorial_receipt():
    draft=candidate()
    audit=audit_reply(draft)
    draft['segments'][1]['narration']='因此所有语音分类任务都能得到改善。'
    with pytest.raises(ValueError,match='audit_version_mismatch'):
        require_script_audit(audit,draft,phase='final')


def test_old_trial_cannot_satisfy_new_production_gate():
    with pytest.raises(ValueError,match='preproduction_required'):
        require_preproduction({'script_outline':candidate()['segments']})


def test_changed_rules_invalidate_preproduction(monkeypatch):
    draft=candidate()
    audit=audit_reply(draft)
    receipt=require_script_audit(audit,draft,phase='final')
    script={'script_outline':draft['segments'],'narrative_contract':draft['narrative_contract'],
        'production_quality':{'version':PRODUCTION_VERSION,'script_sha256':fingerprint(draft),
            'policy_sha256':policy_fingerprint(),'mathematical_audit':receipt,'final_audit':receipt}}
    require_preproduction(script)
    monkeypatch.setattr('manimind.production_quality.policy_fingerprint',lambda:'changed')
    with pytest.raises(ValueError,match='production_policy_changed'):
        require_preproduction(script)


def test_too_high_voice_blocks_even_when_text_and_duration_are_correct(tmp_path):
    ref=Path(write_voice(tmp_path/'ref.wav','声音有结构。',pitch=220,duration=3))
    high=Path(write_voice(tmp_path/'high.wav','声音有结构。',pitch=440,duration=1.25))
    result=inspect_wav(high,'声音有结构。',reference=ref)
    assert 'reference_pitch_drift' in result['issues']
    assert result['status']=='block'


def test_stable_reference_voice_and_rate_pass_measurements(tmp_path):
    ref=Path(write_voice(tmp_path/'ref.wav','声音有结构。',pitch=220,duration=3))
    voice=Path(write_voice(tmp_path/'voice.wav','声音有结构。',pitch=225))
    result=inspect_wav(voice,'声音有结构。',reference=ref,
        chunks=[{'text':'声音有结构。','duration_seconds':1.25}])
    assert result['status']=='pass'
    assert 210<result['pitch_median_hz']<240


def test_natural_pause_does_not_become_a_false_articulation_drift(tmp_path):
    import hashlib
    import wave
    ref = Path(write_voice(tmp_path/'target.wav', '声音有结构。', duration=1))
    ref.with_suffix('.receipt.json').write_text(json.dumps({'inputs':{'text':'声音有结构。'},
        'wav_sha256':hashlib.sha256(ref.read_bytes()).hexdigest()}), encoding='utf-8')
    with wave.open(str(ref),'rb') as stream:
        data=stream.readframes(stream.getnframes())
    voice=tmp_path/'pause.wav'
    with wave.open(str(voice),'wb') as stream:
        stream.setnchannels(1);stream.setsampwidth(2);stream.setframerate(16000)
        stream.writeframes(data[:16000]+b'\0'*16000+data[16000:])
    report=inspect_wav(voice,'声音有结构。',reference=ref)
    assert report['status']=='pass'
    assert report['articulation_rate_units_per_second']==pytest.approx(5,abs=.3)


def test_formula_list_has_an_explicit_slower_target_without_relaxing_prose(tmp_path):
    import hashlib
    ref=Path(write_voice(tmp_path/'ref.wav','声音有结构。',duration=1))
    ref.with_suffix('.receipt.json').write_text(json.dumps({'inputs':{'text':'声音有结构。'},
        'wav_sha256':hashlib.sha256(ref.read_bytes()).hexdigest()}),encoding='utf-8')
    voice=Path(write_voice(tmp_path/'formula.wav','声音有结构。',duration=1.38))
    assert 'calibrated_speaking_rate_drift' in inspect_wav(voice,'声音有结构。',reference=ref)['issues']
    measured=inspect_wav(voice,'声音有结构。',reference=ref,speech_kind='formula_list')
    assert measured['status']=='pass'
    assert measured['target_rate_scale']==.8


def test_short_formula_does_not_change_the_entire_prose_target(tmp_path):
    import hashlib
    text = '三圆模型的贝塔一等于五和克莱因瓶模型不是同一组贝蒂数。'
    units = text_units(text)
    ref = Path(write_voice(tmp_path/'ref.wav', text, duration=units/5))
    ref.with_suffix('.receipt.json').write_text(json.dumps({'inputs':{'text':text},
        'wav_sha256':hashlib.sha256(ref.read_bytes()).hexdigest()}), encoding='utf-8')
    voice = Path(write_voice(tmp_path/'mixed.wav', text, duration=units/5.5))
    assert inspect_wav(voice, text, reference=ref, speech_kind='formula_list')['status'] == 'block'
    report = inspect_wav(voice, text, reference=ref, speech_kind='mixed_formula', formula_units=3)
    assert report['status'] == 'pass'
    assert .95 < report['target_rate_scale'] < 1
    with pytest.raises(ValueError, match='invalid_formula_units'):
        inspect_wav(voice, text, formula_units=units+1)


def test_local_rate_jump_is_not_hidden_by_a_correct_total_duration(tmp_path):
    voice=Path(write_voice(tmp_path/'voice.wav','声音有结构。声音有结构。',duration=2.5))
    result=inspect_wav(voice,'声音有结构。声音有结构。',
        chunks=[{'text':'声音有结构。','duration_seconds':2.0},
                {'text':'声音有结构。','duration_seconds':.5}])
    assert 'unstable_speaking_rate' in result['issues']
    assert result['status']=='block'


@pytest.mark.parametrize('color,expected', [('F0EFEB', 'pass'), ('111133', 'block')])
def test_real_pixel_palette_check_rejects_an_unrelated_dark_theme(monkeypatch, color, expected):
    from types import SimpleNamespace
    from manimind.visual_quality import inspect_frame_palette
    profile = json.loads((Path(__file__).resolve().parents[1]/'configs/visual-style.json').read_text(encoding='utf-8'))
    pixels = bytes.fromhex(color) * (160 * 90)
    monkeypatch.setattr('manimind.visual_quality.subprocess.run', lambda *args, **kwargs: SimpleNamespace(stdout=pixels))
    report = inspect_frame_palette(Path('actual-frame.png'), 'ffmpeg', profile)
    assert report['status'] == expected
    assert report['profile_id'] == profile['id']
