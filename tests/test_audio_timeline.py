from pathlib import Path
import json

import pytest

from test_execution_control import plan
from production_fixtures import write_voice
from manimind.audio_timeline import build_timeline,validate_timeline,update_timeline,bind_visual_beats


def prepared(plan):
    root=Path(plan.runtime_layout.output_dir)
    audio=Path(write_voice(root/'voice.wav','第一句。第二句。',duration=2))
    script={'script_outline':[{'segment_id':'s1','narration':'第一句。第二句。','formulas':[]}]}
    audio.with_suffix('.receipt.json').write_text(json.dumps({'chunks':[
        {'text':'第一句。','duration_seconds':1,'sample_count':16000},
        {'text':'第二句。','duration_seconds':1,'sample_count':16000}]}),encoding='utf-8')
    build_timeline(plan,script,{'segments':{'s1':{'audio_path':str(audio),'duration_seconds':2}}})
    return script,audio


def test_sample_boundaries_require_listening_confirmation_and_detect_wave_changes(plan):
    script,audio=prepared(plan)
    with pytest.raises(ValueError,match='confirmation_required'):validate_timeline(plan,script)
    from manimind.audio_timeline import timeline_path
    span=json.loads(timeline_path(plan).read_text(encoding='utf-8'))['segments']['s1']
    assert span['sentences'][1]['start_seconds']==1
    update_timeline(plan,script,'s1',sentences=span['sentences'],bookmarks=[{'name':'重点','time_seconds':1.1,'source':'human'}],confirmed=True)
    assert validate_timeline(plan,script)['segments']['s1']['confirmed'] is True
    audio.write_bytes(audio.read_bytes()+b'changed')
    with pytest.raises(ValueError,match='audio_changed'):validate_timeline(plan,script)


def test_invalid_manual_timing_never_replaces_valid_previous_copy(plan):
    script,_=prepared(plan)
    from manimind.audio_timeline import timeline_path
    before=timeline_path(plan).read_bytes()
    sentences=[{'text':'第一句。第二句。','start_seconds':0,'end_seconds':3,'source':'human'}]
    with pytest.raises(ValueError,match='invalid_interval'):
        update_timeline(plan,script,'s1',sentences=sentences,bookmarks=[],confirmed=True)
    assert timeline_path(plan).read_bytes()==before


def test_visual_cues_derive_from_real_marks_not_model_fractions():
    span={'duration_seconds':4,'sentences':[{'start_seconds':0},{'start_seconds':2.7}],
          'bookmarks':[{'name':'关键词','time_seconds':1.4}]}
    row={'segment_id':'s','visual_beats':[{'audio_anchor':{'sentence':0},'start_fraction':.8},
                                          {'audio_anchor':{'bookmark':'关键词'},'start_fraction':.9}]}
    bind_visual_beats(row,span)
    assert row['visual_beats'][1]['start_seconds']==1.4
    assert row['visual_beats'][1]['start_fraction']==.35
    with pytest.raises(ValueError,match='anchor_required'):
        bind_visual_beats({'segment_id':'s','visual_beats':[{},{}]},span)


def test_complete_audio_missing_alignment_preserves_the_take_without_estimating_times(tmp_path):
    from manimind.audio_timeline import split_complete_audio
    path=Path(write_voice(tmp_path/'whole.wav','第一句。第二句。',duration=2))
    before=path.read_bytes()
    with pytest.raises(RuntimeError,match='alignment_required') as error:
        split_complete_audio(path,[{'segment_id':'s1','narration':'第一句。'},{'segment_id':'s2','narration':'第二句。'}])
    assert path.read_bytes()==before and error.value.audio_diagnostic['audio_path']==str(path)
    assert not (tmp_path/'aligned').exists()


@pytest.mark.parametrize('corruption',['text','nan','backwards'])
def test_complete_audio_rejects_inconsistent_provider_alignment(tmp_path,corruption):
    import hashlib
    from manimind.audio_timeline import split_complete_audio
    text='第一句。第二句。'
    path=Path(write_voice(tmp_path/'whole.wav',text,duration=2))
    alignment={'characters':list(text),'character_start_times_seconds':[i*.2 for i in range(len(text))],
               'character_end_times_seconds':[(i+1)*.2 for i in range(len(text))]}
    if corruption=='text':alignment['characters'][0]='错'
    elif corruption=='nan':alignment['character_start_times_seconds'][2]=float('nan')
    else:alignment['character_start_times_seconds'][4]=.1
    path.with_suffix('.receipt.json').write_text(json.dumps({'wav_sha256':hashlib.sha256(path.read_bytes()).hexdigest(),
        'alignment':alignment}),encoding='utf-8')
    with pytest.raises(ValueError,match='alignment_'):
        split_complete_audio(path,[{'segment_id':'s1','narration':'第一句。'},{'segment_id':'s2','narration':'第二句。'}])
    assert not (tmp_path/'aligned').exists()
