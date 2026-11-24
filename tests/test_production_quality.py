"""Local acoustic regression cases."""
import json
from pathlib import Path
import pytest
from manimind.audio_quality import inspect_wav
from manimind.production_quality import text_units
from production_fixtures import write_voice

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

