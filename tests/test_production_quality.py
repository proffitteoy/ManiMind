"""Regression cases for the failures observed in the first real trial."""
import copy
import json
from pathlib import Path

import pytest

from manimind.audio_quality import inspect_wav
from manimind.production_quality import (fingerprint, validate_script, require_script_audit,
                                         require_preproduction, PRODUCTION_VERSION, policy_fingerprint, text_units)
from production_fixtures import coordinator_reply,audit_reply,write_voice


def test_layout_gate_rejects_persistent_collision_even_when_other_warnings_change():
    from manimind.visual_quality import require_layout_quality
    from production_fixtures import layout_report
    report=layout_report(1)
    collision={'a_selector':'#a','b_selector':'#b','overlap_fraction':.8,'a':'one','b':'two'}
    report['layout_samples']=[{'time_seconds':i/30,'end_seconds':i/30,'frames_scanned':1,
        'text_overlap_warnings':[collision,{'a_selector':'#changing','b_selector':str(i),'overlap_fraction':.4}],
        'text_visibility_warnings':[]} for i in range(30)]
    with pytest.raises(ValueError,match='layout_geometry_blocked') as caught:
        require_layout_quality(report)
    assert caught.value.quality_diagnostic['issues'][0]['end_seconds']==pytest.approx(1)


def test_layout_gate_keeps_brief_transition_and_minor_intersection_as_diagnostics():
    from manimind.visual_quality import require_layout_quality
    from production_fixtures import layout_report
    report=layout_report(1)
    clean=report['layout_samples'][0]
    report['layout_samples']=[{**clean,'end_seconds':4/30,'frames_scanned':5,
        'text_overlap_warnings':[{'a_selector':'#a','b_selector':'#b','overlap_fraction':.8}]},
        {**clean,'time_seconds':5/30,'frames_scanned':25,
         'text_overlap_warnings':[{'a_selector':'#a','b_selector':'#b','overlap_fraction':.2}]}]
    require_layout_quality(report)


@pytest.mark.parametrize('mutation,error',[
    (lambda r:r.pop('layout_scope'),'layout_evidence_incomplete'),
    (lambda r:r['layout_scope'].update(frames_scanned=29),'layout_frame_coverage_incomplete'),
    (lambda r:r['layout_samples'][0].update(scan_truncated=True),'layout_evidence_incomplete'),
    (lambda r:r.update(fps=float('nan')),'layout_evidence_incomplete'),
    (lambda r:r['layout_scope'].pop('instrumentation_sha256'),'layout_instrumentation_changed'),
    (lambda r:r['layout_scope'].update(instrumentation_sha256='old exporter'),'layout_instrumentation_changed'),
])
def test_layout_gate_cannot_accept_missing_or_partial_evidence(mutation,error):
    from manimind.visual_quality import require_layout_quality
    from production_fixtures import layout_report
    report=layout_report(1);mutation(report)
    with pytest.raises(ValueError,match=error):require_layout_quality(report)


@pytest.mark.parametrize('kind,script',[('html_svg','html_to_video.js'),('manim_ce','manim_layout.py')])
def test_layout_gate_rejects_receipts_after_instrumentation_changes(monkeypatch,kind,script):
    import hashlib
    from manimind.visual_quality import require_layout_quality
    from production_fixtures import layout_report
    path=Path(__file__).resolve().parents[1]/'scripts'/script
    report=layout_report()
    report['layout_scope'].update(instrumentation_kind=kind,
        instrumentation_sha256=hashlib.sha256(path.read_bytes()).hexdigest())
    require_layout_quality(report)
    read=Path.read_bytes
    monkeypatch.setattr(Path,'read_bytes',lambda p:read(p)+(b' changed instrumentation' if p==path else b''))
    with pytest.raises(ValueError,match='layout_instrumentation_changed'):
        require_layout_quality(report)


def test_media_commit_rechecks_bound_layout_report(tmp_path):
    import hashlib
    from manimind.production_quality import require_media_quality
    from production_fixtures import layout_report
    video=tmp_path/'scene.mp4';video.write_bytes(b'video')
    frame=tmp_path/'frame.png';frame.write_bytes(b'frame')
    report=tmp_path/'layout.json';report.write_text(json.dumps(layout_report()),encoding='utf-8')
    sha=lambda p:hashlib.sha256(p.read_bytes()).hexdigest()
    quality={'samples':[{'path':str(frame),'frame_sha256':sha(frame)}],'video_sha256':sha(video),
        'technical_status':'pass','layout_gate_version':1,'layout_report_path':str(report),'layout_report_sha256':sha(report)}
    entry={'segment_id':'s1','worker_role':'manim_worker','artifact_files':[str(video)],'metadata':{'visual_quality':quality}}
    require_media_quality([entry])
    quality.pop('layout_gate_version')
    with pytest.raises(ValueError,match='layout_revalidation_required'):require_media_quality([entry])
    quality['layout_gate_version']=1
    report.write_text('{}',encoding='utf-8')
    with pytest.raises(ValueError,match='layout_report_changed'):require_media_quality([entry])
    quality['layout_report_sha256']=sha(report)
    with pytest.raises(ValueError,match='layout_evidence_incomplete'):require_media_quality([entry])


def test_media_commit_cannot_skip_aggregate_layout_evidence_when_role_is_omitted():
    from manimind.production_quality import require_media_quality
    with pytest.raises(ValueError,match='card_wall_style_receipt_required'):
        require_media_quality([{'metadata':{'swiss_production':{'version':1}}}])


def test_harness_evaluation_requires_human_evidence_and_complete_criteria(tmp_path):
    import hashlib
    import runpy
    module=runpy.run_path(str(Path(__file__).resolve().parents[1]/'scripts/evaluate-harness.py'))
    source=tmp_path/'source.py'
    source.write_bytes(b'complete source')
    sha=hashlib.sha256(source.read_bytes()).hexdigest()
    corpus={'entries':[{'id':'shot-01','source_file':str(source),'source_sha256':sha}]}
    review={'shot_id':'shot-01','source_sha256':sha,'authority':'advisory','status':'pass'}
    report=module['evaluate'](corpus,acceptance={'reviews':[review]})
    assert report['content_success']['accepted_unique_shots']==0
    assert all(r['content_status']=='unverified' for r in report['candidates'])
    assert report['cost_per_accepted_shot'] is None
    review['authority']='human'
    with pytest.raises(ValueError,match='requires_all_criteria'):
        module['evaluate'](corpus,acceptance={'reviews':[review]})
    review['checks']={key:'pass' for key in module['CRITERIA']}
    assert module['evaluate'](corpus,acceptance={'reviews':[review]})['content_success']['accepted_unique_shots']==1
    review.update(status='fail',issues=[{}])
    with pytest.raises(ValueError,match='time_or_object'):
        module['evaluate'](corpus,acceptance={'reviews':[review]})
    assert list(tmp_path.iterdir())==[source]


def candidate():
    reply=coordinator_reply({'script_outline':[
        {'segment_id':'a','narration':'把同一时刻的两次采样排成一个点。','formulas':['(x(t),x(t+tau))']},
        {'segment_id':'b','narration':'这些点组成点云，接着比较它在不同距离下的连接关系。','formulas':[]} ]},{})
    return {'segments':reply['script_outline'],'narrative_contract':reply['narrative_contract']}


def test_segmented_waveforms_cannot_be_reused_as_complete_narration(tmp_path):
    from types import SimpleNamespace
    from manimind.production_quality import require_audio_timing
    (tmp_path/'timing_manifest.json').write_text(json.dumps({'segments':{},'audio_quality':{'status':'pass'}}),encoding='utf-8')
    plan=SimpleNamespace(runtime_layout=SimpleNamespace(project_context_dir=str(tmp_path)))
    with pytest.raises(ValueError,match='complete_narration_required'):
        require_audio_timing(plan,{'script_outline':[]})


def _take_transcript(tmp_path,text,step=.25):
    import hashlib
    path=Path(write_voice(tmp_path/'whole.wav',text,duration=max(4,len(text)*step)))
    return path,{'source':'asr','wav_sha256':hashlib.sha256(path.read_bytes()).hexdigest(),
        'words':[{'text':char,'start_seconds':i*step,'end_seconds':(i+1)*step} for i,char in enumerate(text)]}


def test_english_take_ignores_asr_capitalization_and_measures_sentences(tmp_path,monkeypatch):
    import hashlib
    from manimind.audio_quality import check_complete_take
    path=Path(write_voice(tmp_path/'english.wav','We read x. Then we stop.',duration=4))
    transcript={'source':'asr','wav_sha256':hashlib.sha256(path.read_bytes()).hexdigest(),'words':[
        {'text':'WE READ X.','start_seconds':0,'end_seconds':1.8},
        {'text':'THEN WE STOP.','start_seconds':1.85,'end_seconds':3.8}]}
    monkeypatch.setattr('manimind.audio_quality.measure_loudness',lambda *a,**k:{
        'integrated_lufs':-18.,'true_peak_dbtp':-3.})
    report=check_complete_take(path,'We read x. Then we stop.',transcript=transcript)
    assert not {'transcript_coverage_unreliable','suspected_speech_omission'} & set(report['issues'])
    assert [(b['start_seconds'],b['end_seconds']) for b in report['local_loudness']]==[(0,1.8),(1.85,3.8)]


def test_complete_take_detects_asr_repetition_without_treating_homophones_as_wrong_pronunciation(tmp_path,monkeypatch):
    from manimind.audio_quality import check_complete_take
    monkeypatch.setattr('manimind.audio_quality.measure_loudness',lambda *a,**k:{'integrated_lufs':-18.,'true_peak_dbtp':-3.})
    spoken='我们看几何对象，现在解释恩大于等于迪减一乘陶。'
    actual=spoken.replace('几何','几盒').replace('等于','等于等于等于')
    path,transcript=_take_transcript(tmp_path,actual)
    before=path.read_bytes()
    report=check_complete_take(path,spoken,transcript=transcript)
    repeat=next(item for item in report['findings'] if item['issue']=='suspected_speech_repetition')
    # A periodic sequence can start one character before the lexical boundary.
    assert repeat['text'] in {'等于','于等'} and repeat['repetitions']==3 and repeat['end_seconds']>repeat['start_seconds']
    assert 'pronunciation_error' not in report['issues'] and path.read_bytes()==before
    assert report['human_listening']=='pending'


def test_complete_take_measures_local_lufs_and_true_peak_without_applying_gain(tmp_path,monkeypatch):
    from manimind.audio_quality import check_complete_take
    path,transcript=_take_transcript(tmp_path,'我们先从一个问题开始。然后继续解释声音的形状。')
    def measure(path,start=0,end=None):
        return {'integrated_lufs':-22. if start>1 else -18.,'true_peak_dbtp':-.2 if end is None else -3.}
    monkeypatch.setattr('manimind.audio_quality.measure_loudness',measure)
    before=path.read_bytes();report=check_complete_take(path,''.join(w['text'] for w in transcript['words']),transcript=transcript)
    assert {'local_loudness_jump','insufficient_true_peak_headroom'}<=set(report['issues'])
    assert next(f for f in report['findings'] if f['issue']=='local_loudness_jump')['difference_lu']==4
    assert path.read_bytes()==before


@pytest.mark.parametrize('workers',[1,2])
def test_audio_analysis_overlaps_asr_and_loudness_with_ordered_local_results(tmp_path,monkeypatch,workers):
    import threading,time
    from types import SimpleNamespace
    from manimind.audio_quality import check_complete_take
    text='第一段说明。第二段解释。第三段结尾。'
    path,transcript=_take_transcript(tmp_path,text,step=.3)
    original=path.read_bytes()
    monkeypatch.setenv('MANIMIND_AUDIO_ANALYSIS_MAX_WORKERS',str(workers))
    monkeypatch.setenv('MANIMIND_AUDIO_TRANSCRIPT_COMMAND','["offline-asr","{audio}","{output}"]')
    initial=threading.Barrier(2,timeout=3)
    local=threading.Barrier(2,timeout=3)
    lock=threading.Lock()
    active=peak=count=0
    def transcribe(command,**kwargs):
        if workers==2:initial.wait()
        Path(command[-1]).write_text(json.dumps(transcript),encoding='utf-8')
        return SimpleNamespace(returncode=0)
    def measure(path,start=0,end=None):
        nonlocal active,peak,count
        if end is None:
            if workers==2:initial.wait()
        else:
            with lock:
                index=count;count+=1;active+=1;peak=max(peak,active)
            if workers==2 and index<2:local.wait()
            time.sleep(.005)
            with lock:active-=1
        return {'integrated_lufs':-18.,'true_peak_dbtp':-3.}
    monkeypatch.setattr('manimind.execution_control.run_logged_process',transcribe)
    monkeypatch.setattr('manimind.audio_quality.measure_loudness',measure)
    report=check_complete_take(path,text)
    assert peak==workers and count==3
    assert [r['start_seconds'] for r in report['local_loudness']]==sorted(r['start_seconds'] for r in report['local_loudness'])
    assert report['transcript']==transcript and path.read_bytes()==original


def test_complete_take_detects_local_rush_instead_of_changing_playback_speed(tmp_path,monkeypatch):
    from manimind.audio_quality import check_complete_take
    monkeypatch.setattr('manimind.audio_quality.measure_loudness',lambda *a,**k:{'integrated_lufs':-18.,'true_peak_dbtp':-3.})
    text='声音在空气里是压力随时间变化的波形，我们能不能像看几何对象那样看见声音的形状。'
    path,transcript=_take_transcript(tmp_path,text,step=.14)
    report=check_complete_take(path,text,transcript=transcript)
    assert 'dense_explanation_pace' in report['issues']


def test_tts_alignment_is_not_accepted_as_an_actual_audio_transcript(tmp_path):
    from manimind.audio_quality import check_complete_take
    path,transcript=_take_transcript(tmp_path,'声音有形状。')
    transcript['source']='provider_alignment'
    with pytest.raises(ValueError,match='actual_transcript_mismatch'):
        check_complete_take(path,'声音有形状。',transcript=transcript)


def test_real_ffmpeg_measures_two_local_levels_without_modifying_audio(tmp_path,monkeypatch):
    import numpy as np
    import wave
    from manimind.audio_quality import measure_loudness
    ffmpeg=Path('D:/ffmpeg/bin/ffmpeg.exe')
    if not ffmpeg.is_file():pytest.skip('local FFmpeg unavailable')
    monkeypatch.setenv('MANIMIND_FFMPEG_PATH',str(ffmpeg))
    rate=24000;t=np.arange(rate*8)/rate
    values=np.sin(2*np.pi*220*t)*np.where(t<4,.18,.06)
    path=tmp_path/'levels.wav'
    with wave.open(str(path),'wb') as audio:
        audio.setnchannels(1);audio.setsampwidth(2);audio.setframerate(rate)
        audio.writeframes(np.rint(values*32768).astype('<i2').tobytes())
    before=path.read_bytes()
    first=measure_loudness(path,0,3);second=measure_loudness(path,4,7)
    assert first['integrated_lufs']-second['integrated_lufs']==pytest.approx(20*np.log10(3),abs=.15)
    assert first['true_peak_dbtp']<0 and path.read_bytes()==before


@pytest.mark.parametrize('inside_formula',[False,True])
def test_formula_pause_is_separated_from_an_ordinary_transition(tmp_path,monkeypatch,inside_formula):
    import hashlib
    import wave
    from manimind.audio_quality import check_complete_take
    monkeypatch.setattr('manimind.audio_quality.measure_loudness',lambda *a,**k:{'integrated_lufs':-18.,'true_peak_dbtp':-3.})
    formula='恩大于等于迪减一乘陶'
    text='下面读一个不等式。'+formula+'。接着解释。'
    path,transcript=_take_transcript(tmp_path,text)
    index=text.index(formula)+(4 if inside_formula else 0)
    for word in transcript['words'][index:]:
        word['start_seconds']+=1.5;word['end_seconds']+=1.5
    with wave.open(str(path),'rb') as audio:
        params=audio.getparams();pcm=audio.readframes(audio.getnframes())
    cut=round(index*.25*params.framerate)*2
    with wave.open(str(path),'wb') as audio:
        audio.setparams(params);audio.writeframes(pcm[:cut]+b'\0'*(round(1.5*params.framerate)*2)+pcm[cut:])
    transcript['wav_sha256']=hashlib.sha256(path.read_bytes()).hexdigest()
    report=check_complete_take(path,text,transcript=transcript,formula_readings=[formula])
    assert ('fragmented_formula_speech' in report['issues'])==inside_formula
    assert report['pauses']


def test_normalized_flat_top_is_detected_below_digital_clipping_threshold(tmp_path,monkeypatch):
    import hashlib
    import numpy as np
    import wave
    from manimind.audio_quality import check_complete_take
    monkeypatch.setattr('manimind.audio_quality.measure_loudness',lambda *a,**k:{'integrated_lufs':-18.,'true_peak_dbtp':-3.})
    text='我们先从一个问题开始，然后解释声音的形状。'
    path,transcript=_take_transcript(tmp_path,text)
    with wave.open(str(path),'rb') as audio:
        params=audio.getparams();samples=np.frombuffer(audio.readframes(audio.getnframes()),dtype='<i2').copy()
    patch=np.clip(.8*np.sin(2*np.pi*220*np.arange(round(.05*params.framerate))/params.framerate),-.35,.35)
    samples[params.framerate:params.framerate+len(patch)]=np.rint(patch*32768).astype('<i2')
    with wave.open(str(path),'wb') as audio:
        audio.setparams(params);audio.writeframes(samples.tobytes())
    transcript['wav_sha256']=hashlib.sha256(path.read_bytes()).hexdigest()
    assert inspect_wav(path)['clipped_fraction']==0
    report=check_complete_take(path,text,transcript=transcript)
    assert 'flat_top_waveform_suspect' in report['issues']


def test_presence_of_bridge_fields_cannot_mask_broken_state_handoff():
    draft=candidate()
    draft['segments'][1]['input_from']='unrelated-segment'
    draft['segments'][0]['bridge_to_next']='接下来'
    assert any(i['reason']=='broken_handoff' for i in validate_script(draft['segments'],draft['narrative_contract']))


@pytest.mark.parametrize('labels', [['标签'] * 5, ['很长的解释' * 20], ['文字' * 12] * 3])
def test_screen_text_density_does_not_veto_script(labels):
    draft=candidate()
    draft['segments'][0]['visual_beats'][0]['on_screen_text']=labels
    assert validate_script(draft['segments'],draft['narrative_contract']) == []


def test_screen_text_still_requires_a_string_list():
    draft=candidate()
    draft['segments'][0]['visual_beats'][0]['on_screen_text']=[None]
    assert any(i['reason']=='invalid_screen_text' for i in validate_script(draft['segments'],draft['narrative_contract']))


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


def test_audit_protocol_feedback_names_the_missing_fields_without_accepting_a_return():
    draft=candidate()
    audit=audit_reply(draft)
    audit['audit_scope']='narration'
    audit['evidence_checks']=[{'type':'cognitive_continuity','status':'block','evidence':'Needs revision.'}]
    audit['return_recommendation_if_needed']['should_return']=True
    with pytest.raises(ValueError,match='audit_unique_typed_checks_required') as error:
        require_script_audit(audit,draft,phase='protocol',contract_only=True,narration_only=True)
    assert 'name:string' in str(error.value) and 'status:ok|block|missing' in str(error.value)
    assert 'mathematics' in str(error.value) and 'language_consistency' in str(error.value)
    assert audit['evidence_checks'][0]['status']=='block'
    audit['evidence_checks']=[{'name':'continuity','status':'block','evidence':'Needs revision.'}]
    with pytest.raises(ValueError,match='audit_coverage_missing:claim_scope,language_consistency,mathematics,spoken_language'):
        require_script_audit(audit,draft,phase='protocol',contract_only=True,narration_only=True)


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


def test_natural_pace_is_measured_without_forcing_a_reference_or_formula_target(tmp_path):
    import hashlib
    ref=Path(write_voice(tmp_path/'ref.wav','声音有结构。',duration=1))
    ref.with_suffix('.receipt.json').write_text(json.dumps({'inputs':{'text':'声音有结构。'},
        'wav_sha256':hashlib.sha256(ref.read_bytes()).hexdigest()}),encoding='utf-8')
    voice=Path(write_voice(tmp_path/'formula.wav','声音有结构。',duration=1.38))
    report=inspect_wav(voice,'声音有结构。',reference=ref)
    assert report['status']=='pass' and 'calibrated_speaking_rate_drift' in report['observations']
    measured=inspect_wav(voice,'声音有结构。',reference=ref,speech_kind='formula_list')
    assert measured['status']=='pass'
    assert measured['target_rate_scale']==1
    assert measured['duration_seconds']==report['duration_seconds']


def test_short_formula_does_not_change_the_entire_prose_target(tmp_path):
    import hashlib
    text = '三圆模型的贝塔一等于五和克莱因瓶模型不是同一组贝蒂数。'
    units = text_units(text)
    ref = Path(write_voice(tmp_path/'ref.wav', text, duration=units/5))
    ref.with_suffix('.receipt.json').write_text(json.dumps({'inputs':{'text':text},
        'wav_sha256':hashlib.sha256(ref.read_bytes()).hexdigest()}), encoding='utf-8')
    voice = Path(write_voice(tmp_path/'mixed.wav', text, duration=units/5.5))
    assert inspect_wav(voice, text, reference=ref, speech_kind='formula_list')['status'] == 'pass'
    report = inspect_wav(voice, text, reference=ref, speech_kind='mixed_formula', formula_units=3)
    assert report['status'] == 'pass'
    assert report['target_rate_scale']==1
    with pytest.raises(ValueError, match='invalid_formula_units'):
        inspect_wav(voice, text, formula_units=units+1)


def test_local_rate_jump_is_not_hidden_by_a_correct_total_duration(tmp_path):
    voice=Path(write_voice(tmp_path/'voice.wav','声音有结构。声音有结构。',duration=2.5))
    result=inspect_wav(voice,'声音有结构。声音有结构。',
        chunks=[{'text':'声音有结构。','duration_seconds':2.0},
                {'text':'声音有结构。','duration_seconds':.5}])
    assert 'unstable_speaking_rate' in result['observations']
    assert result['status']=='pass'


def test_chunk_measurements_do_not_change_when_another_chunk_is_prepended(tmp_path):
    import wave
    first=Path(write_voice(tmp_path/'first.wav','前一句。',duration=1.273))
    second=Path(write_voice(tmp_path/'second.wav','后一句。',duration=1.347))
    chunks=[];pcm=[]
    for path,text in [(first,'前一句。'),(second,'后一句。')]:
        with wave.open(str(path),'rb') as stream:
            pcm.append(stream.readframes(stream.getnframes()))
            rate=stream.getframerate()
        chunks.append({'text':text,'sample_count':len(pcm[-1])//2,'duration_seconds':len(pcm[-1])/2/rate})
    joined=tmp_path/'joined.wav'
    with wave.open(str(joined),'wb') as stream:
        stream.setnchannels(1);stream.setsampwidth(2);stream.setframerate(rate);stream.writeframes(b''.join(pcm))
    alone=inspect_wav(second,'后一句。',chunks=[chunks[1]])['delivery_units'][0]
    combined=inspect_wav(joined,'前一句。后一句。',chunks=chunks)['delivery_units'][1]
    for key in ('pitch_median_hz','active_rms_dbfs','normalized_articulation_rate'):
        assert combined[key]==pytest.approx(alone[key],abs=1e-9)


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


def _video_quality_fixture(tmp_path,monkeypatch,pixels,lines=None):
    from types import SimpleNamespace
    video=tmp_path/'scene.mp4'
    video.write_bytes(b'offline rendered media fixture')
    monkeypatch.setenv('MANIMIND_FFMPEG_PATH','fixture-ffmpeg.exe')
    monkeypatch.setenv('MANIMIND_FRAME_OCR_COMMAND',json.dumps(['fixture-ocr','{input}','{output}']))
    def run(command,**kwargs):
        if '-show_entries' in command:
            return SimpleNamespace(stdout=json.dumps({'format':{'duration':'1.0'},
                'streams':[{'codec_type':'video','r_frame_rate':'2/1','nb_frames':'2'}]}))
        if '-filter_complex' in command:
            pattern = command[command.index('-start_number')+2]
            selected = command[command.index('-filter_complex')+1].count('eq(n')
            for index in range(selected):
                Path(pattern.replace('%04d',f'{index:04d}')).write_bytes(b'offline actual frame fixture')
            Path(command[-1]).write_bytes(pixels*selected)
            return SimpleNamespace(returncode=0)
        if command[0]=='fixture-ocr':
            frames=json.loads(Path(command[1]).read_text(encoding='utf-8'))
            Path(command[2]).write_text(json.dumps([{**frame,'lines':lines or []} for frame in frames]),encoding='utf-8')
            return SimpleNamespace(returncode=0,stderr='')
        frame=Path(command[command.index('-loglevel')-1])
        frame.write_bytes(b'offline actual frame fixture')
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr('manimind.visual_quality.subprocess.run',run)
    return video


def test_quality_diagnostics_survive_wrapped_errors_with_nested_redaction(tmp_path,monkeypatch):
    from manimind.failure import failure_feedback
    secret='fixture-private-token-value'
    monkeypatch.setenv('MANIMIND_WORKER_API_KEY',secret)
    diagnostic={'stage':'visual_quality','report_path':str(tmp_path/'never-read-report.json'),
        'issues':[{'frame_path':secret,'metrics':[{'metric':'paper_fraction','actual':.149,'threshold':.3}],
                   'detail':{'provider_message':'Bearer '+secret}}]}
    original=RuntimeError('visual_quality_failed')
    original.quality_diagnostic=diagnostic
    wrapper=RuntimeError('manim_render_failed')
    wrapper.__cause__=original
    wrapper.quality_diagnostic=diagnostic
    def no_report_read(*args,**kwargs):
        raise AssertionError('failure feedback must consume bound diagnostics, not read paths')
    monkeypatch.setattr(Path,'read_text',no_report_read)
    feedback=failure_feedback(wrapper)
    assert len(feedback['quality_diagnostics'])==1
    saved=feedback['quality_diagnostics'][0]
    assert saved['issues'][0]['metrics'][0]['actual']==.149
    assert saved['issues'][0]['frame_path']=='<redacted>'
    assert saved['issues'][0]['detail']['provider_message']=='Bearer <redacted>'
    assert secret not in json.dumps(feedback)


def test_batch_qa_uses_one_decode_and_reuses_only_bound_evidence(tmp_path, monkeypatch):
    from manimind.visual_quality import inspect_video
    profile=json.loads((Path(__file__).resolve().parents[1]/'configs/visual-style.json').read_text(encoding='utf-8'))
    video=_video_quality_fixture(tmp_path,monkeypatch,bytes.fromhex(profile['colors']['paper'].lstrip('#'))*14400)
    import manimind.visual_quality as quality
    fixture_run = quality.subprocess.run
    commands = []
    def recorded(command, **kwargs):
        commands.append(command)
        return fixture_run(command, **kwargs)
    monkeypatch.setattr(quality.subprocess, 'run', recorded)
    first = inspect_video(video)
    assert first['sample_frame_indices'] == [0,1]
    assert sum('-filter_complex' in cmd for cmd in commands) == 1
    assert len(commands) == 3  # ffprobe, one FFmpeg, one batch OCR
    second = inspect_video(video)
    assert second['reused'] and second['qa_key'] == first['qa_key'] and len(commands) == 4
    Path(first['samples'][0]['path']).write_bytes(b'tampered evidence')
    third = inspect_video(video)
    assert not third['reused'] and sum('-filter_complex' in cmd for cmd in commands) == 2


@pytest.mark.parametrize('background,expected_metrics', [
    ('card',{'paper_fraction'}),
    ('off_palette',{'paper_fraction','off_palette_fraction'}),
])
def test_palette_diagnostics_keep_metrics_without_vetoing_render(tmp_path,monkeypatch,background,expected_metrics):
    import hashlib
    from manimind.visual_quality import inspect_video
    profile=json.loads((Path(__file__).resolve().parents[1]/'configs/visual-style.json').read_text(encoding='utf-8'))
    if background=='card':
        paper=bytes.fromhex(profile['colors']['paper'].lstrip('#'))
        card=bytes.fromhex(profile['colors']['card'].lstrip('#'))
        pixels=paper*2160+card*(14400-2160)
    else:
        pixels=bytes.fromhex('00FFFF')*14400
    video=_video_quality_fixture(tmp_path,monkeypatch,pixels)
    report=inspect_video(video)
    assert report['technical_status']=='pass' and report['status']=='warn'
    assert report['video_sha256']==hashlib.sha256(video.read_bytes()).hexdigest()
    issue=report['issues'][0]
    assert issue['reason']=='visual_style_palette_mismatch'
    assert {metric['metric'] for metric in issue['metrics']}==expected_metrics
    paper_metric=next(metric for metric in issue['metrics'] if metric['metric']=='paper_fraction')
    assert paper_metric['threshold']==profile['frame_checks']['minimum_paper_fraction']
    assert paper_metric['comparison']=='>='
    assert paper_metric['actual']==pytest.approx(.15 if background=='card' else 0)
    assert issue['frame_sha256']==hashlib.sha256(Path(issue['frame_path']).read_bytes()).hexdigest()
    assert issue['time_seconds']==report['samples'][0]['time_seconds']


@pytest.mark.parametrize('kind', ['screen_text','small_labels'])
def test_text_diagnostics_record_limits_without_triggering_repair(tmp_path,monkeypatch,kind):
    from manimind.production_quality import MAX_SCREEN_UNITS
    from manimind.visual_quality import inspect_video
    profile=json.loads((Path(__file__).resolve().parents[1]/'configs/visual-style.json').read_text(encoding='utf-8'))
    if kind=='screen_text':
        lines=[{'text':'字'*(MAX_SCREEN_UNITS+1),'words':[]}]
        metric,actual,threshold='text_units',MAX_SCREEN_UNITS+1,MAX_SCREEN_UNITS
    else:
        lines=[{'text':'标签','words':[{'text':'标签','height':10} for _ in range(4)]}]
        metric,actual,threshold='small_word_count',4,3
    video=_video_quality_fixture(tmp_path,monkeypatch,bytes.fromhex(profile['colors']['paper'].lstrip('#'))*14400,lines)
    report=inspect_video(video)
    assert report['technical_status']=='pass' and report['status']=='warn'
    issue=report['issues'][0]
    observed=issue['metrics'][0]
    assert observed['metric']==metric
    assert observed['actual']==actual and observed['threshold']==threshold
    assert observed['comparison']=='<='
    if kind=='screen_text':
        assert issue['excess_units']==1
        assert issue['ocr_lines']==[{'text':lines[0]['text'],'units':actual}]
