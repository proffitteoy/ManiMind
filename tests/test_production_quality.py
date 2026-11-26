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


def test_narration_audit_needs_explicit_scope_and_all_text_checks():
    draft=candidate()
    audit=audit_reply(draft)
    audit['audit_scope']='narration'
    audit['evidence_checks']=[c for c in audit['evidence_checks'] if c['name']!='visual_load']
    receipt=require_script_audit(audit,draft,phase='final',narration_only=True)
    assert receipt['status']=='pass' and receipt['scope']=='narration'
    with pytest.raises(ValueError,match='audit_coverage_missing'):
        require_script_audit(audit,draft,phase='visual_plan')
    for name in ('mathematics','claim_scope','continuity','spoken_language','language_consistency'):
        failed=copy.deepcopy(audit)
        next(c for c in failed['evidence_checks'] if c['name']==name)['status']='block'
        with pytest.raises(ValueError,match='audit_blocked:'+name):
            require_script_audit(failed,draft,phase='final',narration_only=True)
    audit['return_recommendation_if_needed']['should_return']=True
    with pytest.raises(ValueError,match='return_recommended'):
        require_script_audit(audit,draft,phase='final',narration_only=True)


def test_old_visual_rejection_cannot_be_relabelled_as_narration_approval():
    draft=candidate()
    audit=audit_reply(draft)
    next(c for c in audit['evidence_checks'] if c['name']=='visual_load')['status']='block'
    with pytest.raises(ValueError,match='narration_scope_required'):
        require_script_audit(audit,draft,phase='final',narration_only=True)
    audit['audit_scope']='narration'
    with pytest.raises(ValueError,match='visual_check_outside_narration_scope'):
        require_script_audit(audit,draft,phase='review_protocol',contract_only=True,narration_only=True)


def test_verbatim_language_quote_crossing_sentence_boundary_is_resolved_without_changing_raw_audit():
    draft=candidate()
    draft['segments'][0]['narration']='我们先从一个问题开始。声音是一条曲线。最后回到原问题。'
    audit=audit_reply(draft)
    item=audit['language_checks'][0]
    item.update(first_quote='我们先从一个问题开始。声音是一条曲线',
                last_quote='声音是一条曲线。最后回到原问题。')
    raw=copy.deepcopy(audit)
    normalized=require_script_audit(audit,draft,phase='protocol',contract_only=True)['audit']
    checked=normalized['language_checks'][0]
    assert checked['first_quote']=='我们先从一个问题开始。'
    assert checked['last_quote']=='最后回到原问题。'
    assert checked['requested_first_quote']==item['first_quote']
    assert checked['requested_last_quote']==item['last_quote']
    assert audit==raw and normalized['evidence_checks']==raw['evidence_checks']
    require_script_audit(normalized,draft,phase='final')
    normalized['return_recommendation_if_needed']={'should_return':True}
    with pytest.raises(ValueError,match='return_recommended'):
        require_script_audit(normalized,draft,phase='final')


@pytest.mark.parametrize('quote',['不存在的引文','声音是一条曲线。','重复的开头。声音是一条曲线'])
def test_language_quote_resolution_rejects_fabricated_middle_and_ambiguous_spans(quote):
    draft=candidate()
    draft['segments'][0]['narration']='重复的开头。声音是一条曲线。重复的开头。声音是一条曲线。重复的结尾。'
    audit=audit_reply(draft)
    audit['language_checks'][0]['first_quote']=quote
    with pytest.raises(ValueError,match='language_consistency_blocked'):
        require_script_audit(audit,draft,phase='protocol',contract_only=True)


def test_edits_invalidate_the_previous_mathematical_and_editorial_receipt():
    draft=candidate()
    audit=audit_reply(draft)
    draft['segments'][1]['narration']='因此所有语音分类任务都能得到改善。'
    with pytest.raises(ValueError,match='audit_version_mismatch'):
        require_script_audit(audit,draft,phase='final')


def test_old_trial_cannot_satisfy_new_production_gate():
    with pytest.raises(ValueError,match='preproduction_required'):
        require_preproduction({'script_outline':candidate()['segments']})


def test_language_register_is_a_required_gate_with_bound_sentence_quotes():
    draft=candidate()
    draft['segments'][0]['narration']='先把两次采样排成一个点。您瞧这结果绝绝子！'
    audit=audit_reply(draft)
    audit['language_checks'][0].update(status='block',first_quote='先把两次采样',last_quote='绝绝子',
        evidence='客观讲解突然切换为敬称和夸张口号，须整稿统一语体。')
    with pytest.raises(ValueError,match='language_consistency_blocked'):
        require_script_audit(audit,draft,phase='final')
    audit['language_checks'][0]['status']='ok'
    audit['language_checks'][0]['last_quote']='先把两次采样'
    with pytest.raises(ValueError,match='language_consistency_blocked'):
        require_script_audit(audit,draft,phase='final')


def test_legacy_math_audit_is_not_a_new_language_approval():
    draft=candidate();audit=audit_reply(draft)
    audit['evidence_checks']=[c for c in audit['evidence_checks'] if c['name']!='language_consistency']
    audit.pop('language_checks')
    require_script_audit(audit,draft,phase='legacy',require_language=False)
    with pytest.raises(ValueError,match='audit_coverage_missing'):
        require_script_audit(audit,draft,phase='current')


def test_language_return_goes_to_editor_but_cannot_be_final_approval():
    draft=candidate();audit=audit_reply(draft)
    for check in audit['evidence_checks']:
        if check['name'] in {'spoken_language','language_consistency'}:
            check.update(status='block',evidence='制作指令混进了口播，需编辑。')
    audit['return_recommendation_if_needed']['should_return']=True
    receipt=require_script_audit(audit,draft,phase='mathematical_audit',mathematical_only=True)
    assert receipt['scope']=='mathematics_and_claim_scope' and receipt['editorial_pending']
    with pytest.raises(ValueError,match='audit_blocked'):
        require_script_audit(audit,draft,phase='final_audit')
    next(c for c in audit['evidence_checks'] if c['name']=='claim_scope')['status']='block'
    with pytest.raises(ValueError,match='audit_blocked:claim_scope'):
        require_script_audit(audit,draft,phase='mathematical_audit',mathematical_only=True)


def test_editor_spacing_change_keeps_audited_formula_exactly():
    from manimind.production_quality import preserve_formula_math
    formula=r'h_{\mathrm{joint}}=[h_{\mathrm{GRU}}\in\mathbb{R}^6;\ \operatorname{MP}\in\mathbb{R}]\in\mathbb{R}^7'
    proposed=formula.replace(r';\ ',r';\;')
    before=[{'segment_id':'s','formulas':[formula]}]
    edited=[{'segment_id':'s','formulas':[proposed],'narration':'新的口播。'}]
    preserve_formula_math(before,edited)
    assert edited[0]['formulas']==[formula] and edited[0]['narration']=='新的口播。'


@pytest.mark.parametrize('before,after',[
    (r'x^6',r'x^7'), (r'x-y',r'x+y'), (r'\alpha x',r'\alphax'),
    (r'\operatorname{foo bar}(x)',r'\operatorname{foobar}(x)'),
    (r'\text{a {b c}}',r'\text{a {bc}}'), (r'\text{a\{ b}',r'\text{a\{b}'),
])
def test_formula_spacing_compatibility_cannot_change_math_or_labels(before,after):
    from manimind.production_quality import preserve_formula_math
    original=[{'segment_id':'s','formulas':[before]}]
    edited=[{'segment_id':'s','formulas':[after]}]
    with pytest.raises(ValueError,match='changed_protected_formulas'):
        preserve_formula_math(original,edited)
    assert edited[0]['formulas']==[after]


def test_formula_spacing_compatibility_cannot_drop_or_reorder_formulas():
    from manimind.production_quality import preserve_formula_math
    original=[{'segment_id':'s','formulas':['x','y']}]
    for formulas in (['x'],['y','x'],['x','y','z']):
        with pytest.raises(ValueError,match='changed_protected_formulas'):
            preserve_formula_math(original,[{'segment_id':'s','formulas':formulas}])


def test_adjacent_loudness_jump_is_detected_from_waveform_not_receipt_scores(tmp_path):
    import numpy as np
    import wave
    original=Path(write_voice(tmp_path/'voice.wav','声音有结构。',duration=1.25))
    with wave.open(str(original),'rb') as stream:
        rate=stream.getframerate();raw=stream.readframes(stream.getnframes())
    low=(np.frombuffer(raw,dtype='<i2').astype(float)*.15).astype('<i2').tobytes()
    with wave.open(str(original),'wb') as stream:
        stream.setnchannels(1);stream.setsampwidth(2);stream.setframerate(rate);stream.writeframes(low+raw)
    report=inspect_wav(original,'声音有结构。声音有结构。',chunks=[
        {'text':'声音有结构。','duration_seconds':1.25,'quality':{'pitch_median_hz':220}},
        {'text':'声音有结构。','duration_seconds':1.25,'quality':{'pitch_median_hz':220}}])
    assert 'adjacent_loudness_drift' in report['issues']
    assert report['adjacent_checks'][0]['loudness_db']>10


def test_same_average_voice_cannot_hide_different_reference_identities(tmp_path):
    from manimind.audio_quality import check_production_audio
    segments={};outline=[]
    for sid,reference in [('a','speaker-one'),('b','speaker-two')]:
        path=Path(write_voice(tmp_path/f'{sid}.wav','声音有结构。',duration=1.25))
        path.with_suffix('.receipt.json').write_text(json.dumps({'provider':'pocket_tts',
            'inputs':{'reference_sha256':reference,'model_files':{'model':'fixed'}},
            'chunks':[{'text':'声音有结构。','duration_seconds':1.25}]}),encoding='utf-8')
        segments[sid]={'audio_path':str(path)};outline.append({'segment_id':sid,'narration':'声音有结构。'})
    report=check_production_audio(segments,outline)
    assert 'mixed_voice_identity' in report['issues'] and report['status']=='block'


def test_constant_gain_matches_level_without_changing_samples_or_pitch(tmp_path):
    import numpy as np
    import wave
    from manimind.audio_quality import match_wav_level
    voice=Path(write_voice(tmp_path/'voice.wav','声音有结构。',duration=1.25))
    with wave.open(str(voice),'rb') as stream:
        before=np.frombuffer(stream.readframes(stream.getnframes()),dtype='<i2').astype(float)
    original=inspect_wav(voice,'声音有结构。')
    target=original['active_rms_dbfs']-8
    adjustment=match_wav_level(voice,target)
    after=inspect_wav(voice,'声音有结构。')
    with wave.open(str(voice),'rb') as stream:
        values=np.frombuffer(stream.readframes(stream.getnframes()),dtype='<i2').astype(float)
    assert len(values)==len(before)
    assert np.max(np.abs(values-before*10**(-8/20)))<=.5
    assert after['active_rms_dbfs']==pytest.approx(target,abs=.01)
    assert after['duration_seconds']==original['duration_seconds']
    assert after['pitch_median_hz']==original['pitch_median_hz']
    assert adjustment['source_wav_sha256']==original['wav_sha256']


def test_level_matching_respects_gain_and_peak_limits_and_cannot_hide_clipping(tmp_path):
    import numpy as np
    import wave
    from manimind.audio_quality import match_wav_level
    voice=Path(write_voice(tmp_path/'voice.wav','声音有结构。',duration=1.25))
    adjustment=match_wav_level(voice,0)
    assert adjustment['applied_gain_db']<=12 and adjustment['limited']
    with wave.open(str(voice),'rb') as stream:
        params=stream.getparams()
        values=np.frombuffer(stream.readframes(stream.getnframes()),dtype='<i2')
    assert np.max(np.abs(values.astype(float)))/32768<=10**(-1/20)+1/32768
    with wave.open(str(voice),'wb') as stream:
        stream.setparams(params);stream.writeframes(b'\xff\x7f'*params.nframes)
    before=voice.read_bytes()
    with pytest.raises(ValueError,match='cannot_repair_clipping'):
        match_wav_level(voice,-18)
    assert voice.read_bytes()==before


def test_peak_limited_level_match_does_not_conceal_wrong_pitch(tmp_path):
    import numpy as np
    import wave
    from manimind.audio_quality import match_wav_level
    ref=Path(write_voice(tmp_path/'ref.wav','声音有结构。',pitch=220,duration=1.25))
    voice=Path(write_voice(tmp_path/'voice.wav','声音有结构。',pitch=440,duration=1.25))
    with wave.open(str(voice),'rb') as stream:
        params=stream.getparams()
        values=np.frombuffer(stream.readframes(stream.getnframes()),dtype='<i2').astype(float)*3
    with wave.open(str(voice),'wb') as stream:
        stream.setparams(params);stream.writeframes(values.astype('<i2').tobytes())
    adjustment=match_wav_level(voice,0)
    assert adjustment['applied_gain_db']<12 and adjustment['limited']
    with wave.open(str(voice),'rb') as stream:
        values=np.frombuffer(stream.readframes(stream.getnframes()),dtype='<i2').astype(float)
    assert np.max(np.abs(values))/32768==pytest.approx(10**(-1/20),abs=1/32768)
    assert 'reference_pitch_drift' in inspect_wav(voice,'声音有结构。',reference=ref)['issues']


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


@pytest.mark.parametrize('color,expected', [('F0E5C8', 'pass'), ('111133', 'block')])
def test_real_pixel_palette_check_rejects_an_unrelated_dark_theme(monkeypatch, color, expected):
    from types import SimpleNamespace
    from manimind.visual_quality import inspect_frame_palette
    profile = json.loads((Path(__file__).resolve().parents[1]/'configs/visual-style.json').read_text(encoding='utf-8'))
    pixels = bytes.fromhex(color) * (160 * 90)
    monkeypatch.setattr('manimind.visual_quality.subprocess.run', lambda *args, **kwargs: SimpleNamespace(stdout=pixels))
    report = inspect_frame_palette(Path('actual-frame.png'), 'ffmpeg', profile)
    assert report['status'] == expected
    assert report['profile_id'] == profile['id']
