"""Written-source, measured-time and immutable-caption regression checks."""
import ast
from copy import deepcopy
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from manimind import caption_track as captions


def inputs():
    script = {'script_outline':[{'segment_id':'s1','narration':'在 R⁹ 中使用 GRU。'},
                                {'segment_id':'s2','narration':'保留 $x^2$。'}],
              'spoken_text':'在九维实数空间中使用吉阿尔优。'}
    timeline = {'segments':{
        's1':{'sample_rate':100,'source_start_sample':0,'duration_seconds':3.,'confirmed':True,
              'sentences':[{'text':'在 R⁹ 中使用 GRU。','start_seconds':.2,'end_seconds':2.8}]},
        's2':{'sample_rate':100,'source_start_sample':300,'duration_seconds':2.,'confirmed':True,
              'sentences':[{'text':'保留 $x^2$。','start_seconds':.5,'end_seconds':1.8}]}}}
    style = json.loads((captions.ROOT/'configs/visual-style.json').read_text(encoding='utf-8'))
    return script,timeline,style


def test_caption_plan_keeps_written_letters_math_and_actual_silence():
    script,timeline,style = inputs()
    before = deepcopy((script,timeline))
    data = captions.caption_plan(script,timeline,style)
    assert [r['text'] for r in data['entries']] == ['在 R⁹ 中使用 GRU。','保留 $x^2$。']
    assert [(r['start_seconds'],r['end_seconds']) for r in data['entries']] == [(.2,2.8),(3.5,4.8)]
    assert data['duration_seconds']==5.
    assert (script,timeline)==before


def test_caption_wrap_keeps_words_numbers_and_prefers_phrase_boundary():
    import re
    text='用 Transformer 比较 3.14% 和 STFT–CNN-16'
    atoms=re.findall(captions._WORD_PATTERN,text,re.S)
    assert ''.join(atoms)==text
    assert all(word in atoms for word in ('Transformer','3.14%','STFT–CNN-16'))
    widths=[.1 if word.isspace() else len(word)*.1 for word in atoms]
    rows=captions._caption_wrap(atoms,widths,1.7)
    assert ''.join(atoms[i] for row in rows for i in row).replace(' ','')==text.replace(' ','')
    atoms=list('增大阈值，点云形成连边')
    rows=captions._caption_wrap(atoms,[1]*len(atoms),8)
    assert ''.join(atoms[i] for i in rows[0])=='增大阈值，'


def test_caption_wrap_keeps_explicit_formula_atom_and_rejects_unfit_word():
    rows=captions._caption_wrap(['观察','$x^2$','变化'],[1,2.5,1],4)
    assert sum(1 for row in rows if 1 in row)==1
    with pytest.raises(ValueError,match='caption_atom_too_wide'):
        captions._caption_wrap(['Transformer'],[10],5)


def test_caption_appearance_reads_shared_configuration_without_retiming():
    script,timeline,style=inputs()
    before=captions.caption_plan(script,timeline,style)
    style['captions']={'font_size':28,'text_color':'#211F1C','reveal_seconds':.15}
    after=captions.caption_plan(script,timeline,style)
    assert (after['font_size'],after['ink'],after['reveal_seconds'])==(28,'#211F1C',.15)
    assert after['entries']==before['entries'] and after['duration_seconds']==before['duration_seconds']


@pytest.mark.parametrize('change,error',[
    ('phonetic','written_timing_required'),('unconfirmed','written_timing_required'),
    ('overlap','segment_overlap'),('estimated','sentence_interval_invalid'),
    ('reversed','sentence_interval_invalid')])
def test_caption_part_rejects_unsafe_source_and_time_mapping(change,error):
    script,timeline,style = inputs()
    span = timeline['segments']['s1']
    if change=='phonetic':span['sentences'][0]['text']='在九维实数空间中使用吉阿尔优。'
    if change=='unconfirmed':span['confirmed']=False
    if change=='overlap':timeline['segments']['s2']['source_start_sample']=250
    if change=='estimated':span['sentences'][0]['end_seconds']=float('nan')
    if change=='reversed':span['sentences'][0].update(start_seconds=2.,end_seconds=1.)
    with pytest.raises(ValueError,match=error):captions.caption_plan(script,timeline,style)


def test_generated_scene_keeps_prose_as_data():
    data=captions.caption_plan(*inputs())
    text='\"\n__import__(\"os\").system(\"should never run\")'
    data['entries'][0]['text']=text
    source=captions.caption_scene_source(data)
    compile(source,'captions.py','exec')
    tree=ast.parse(source)
    assignment=next(n for n in tree.body if isinstance(n,ast.Assign) and n.targets[0].id=='DATA')
    assert json.loads(ast.literal_eval(assignment.value.args[0]))['entries'][0]['text']==text


def test_real_manim_sentence_switch_leaves_no_previous_glyphs(tmp_path):
    manim = pytest.importorskip('manim')
    data = captions.caption_plan(*inputs())
    data['entries'] = [
        {'text': '左边填入两个三角面，洞消失了。', 'start_seconds': 0., 'end_seconds': 1.},
        {'text': '右边增加一条边，新的环形成了。', 'start_seconds': 1., 'end_seconds': 2.},
    ]
    data['duration_seconds'] = 2.
    with manim.tempconfig({'media_dir': str(tmp_path/'media'), 'dry_run': True, 'disable_caching': True,
                           'frame_rate': 5, 'pixel_width': 640, 'pixel_height': 64,
                           'verbosity': 'ERROR'}):
        namespace = {}
        exec(captions.caption_scene_source(data), namespace)
        scene = namespace['NarrationCaptions']()
        scene.render()
        assert not any(member.has_points() for mob in scene.mobjects for member in mob.get_family())


@pytest.mark.parametrize('success', [False, True])
def test_caption_overlay_publishes_only_completed_output(tmp_path, monkeypatch, success):
    output = tmp_path/'final.mp4'
    output.write_bytes(b'previous playable video')
    monkeypatch.setattr('manimind.post_produce._resolve_ffmpeg_path', lambda: 'ffmpeg')
    def render(command, **kwargs):
        if kwargs['task']=='final.captions.decode':
            return SimpleNamespace(returncode=0)
        assert Path(command[-1]) != output
        Path(command[-1]).write_bytes(b'completed' if success else b'partial')
        assert output.read_bytes() == b'previous playable video'
        return SimpleNamespace(returncode=0 if success else 1)
    monkeypatch.setattr('manimind.execution_control.run_ffmpeg', render)
    receipt = {'track_path': str(tmp_path/'captions.mov'), 'bottom_margin': 48}
    if success:
        assert captions.overlay_captions(str(tmp_path/'source.mp4'), receipt, output) == str(output)
        assert output.read_bytes() == b'completed'
    else:
        with pytest.raises(RuntimeError, match='caption_overlay_failed'):
            captions.overlay_captions(str(tmp_path/'source.mp4'), receipt, output)
        assert output.read_bytes() == b'previous playable video'
    assert not list(tmp_path.glob('*.rendering-*'))


@pytest.mark.parametrize('decode_ok,actual_duration,error',[
    (False,1.,'caption_composite_decode_failed'),
    (True,.2,'caption_composite_duration_mismatch'),
])
def test_caption_overlay_rejects_broken_or_short_composite_before_publication(tmp_path,monkeypatch,decode_ok,actual_duration,error):
    output=tmp_path/'final.mp4';output.write_bytes(b'previous playable version')
    monkeypatch.setattr('manimind.post_produce._resolve_ffmpeg_path',lambda:'ffmpeg')
    monkeypatch.setattr('manimind.post_produce._probe_video_duration',lambda p:actual_duration)
    def ffmpeg(command,**kwargs):
        if kwargs['task']=='final.captions':Path(command[-1]).write_bytes(b'encoded candidate')
        return SimpleNamespace(returncode=0 if kwargs['task']=='final.captions' or decode_ok else 1)
    monkeypatch.setattr('manimind.execution_control.run_ffmpeg',ffmpeg)
    with pytest.raises(RuntimeError,match=error):
        captions.overlay_captions('source.mp4',{'track_path':'captions.mov','bottom_margin':48,'duration_seconds':1.},output)
    assert output.read_bytes()==b'previous playable version'
    assert not list(tmp_path.glob('*.rendering-*'))


@pytest.mark.parametrize('text',['   ','\n\n','\t \n'])
def test_generated_scene_keeps_whitespace_runs_as_layout_without_shaping_empty_text(text):
    import re
    tree=ast.parse(captions.caption_scene_source(captions.caption_plan(*inputs())))
    scene=next(node for node in tree.body if isinstance(node,ast.ClassDef))
    construct=next(node for node in scene.body if isinstance(node,ast.FunctionDef) and node.name=='construct')
    make=next(node for node in construct.body if isinstance(node,ast.FunctionDef) and node.name=='make_caption')
    def reject_empty_shaping(*args,**kwargs):
        pytest.fail('whitespace-only text must remain layout advances, without calling Manim Text')
    namespace={'re':re,'DATA':captions.caption_plan(*inputs()),'WORD_PATTERN':captions._WORD_PATTERN,
        '_caption_wrap':captions._caption_wrap,'config':SimpleNamespace(frame_width=16,frame_height=2.4),
        'VGroup':lambda *items:list(items),'Text':reject_empty_shaping}
    exec(compile(ast.Module(body=[make],type_ignores=[]),'caption-make-test','exec'),namespace)
    assert namespace['make_caption'](text,[{'text':text}])==[]


def test_changed_track_bytes_or_inputs_cannot_reuse_receipt(tmp_path,monkeypatch):
    root=tmp_path/'outputs';root.mkdir()
    track=root/'captions.mov';track.write_bytes(b'original caption movie')
    receipt={'input_sha256':'current','files':{str(track):hashlib.sha256(track.read_bytes()).hexdigest()}}
    path=root/'subtitles/caption-track.json';path.parent.mkdir()
    path.write_text(json.dumps(receipt),encoding='utf-8')
    plan=SimpleNamespace(runtime_layout=SimpleNamespace(output_dir=str(root)))
    monkeypatch.setattr(captions,'_inputs',lambda p:({},'current'))
    assert captions.current_caption_track(plan)==receipt
    track.write_bytes(b'changed after review')
    with pytest.raises(ValueError,match='artifact_changed'):captions.current_caption_track(plan)
    monkeypatch.setattr(captions,'_inputs',lambda p:({},'new timing'))
    with pytest.raises(ValueError,match='track_stale'):captions.current_caption_track(plan)


def test_audio_contract_reaches_both_api_instructions_and_changes_identity(monkeypatch):
    from manimind import prompt_system
    from manimind.execution_control import digest
    original = prompt_system.spoken_reading_instructions()
    contracts = [json.loads(value) for value in original]
    assert [value['operation'] for value in contracts] == ['spoken-reading','spoken-reading-audit']
    schema = prompt_system.audio_output_contract
    def changed(operation):
        result = schema(operation)
        result['properties']['contract_revision'] = {'type':'integer'}
        return result
    monkeypatch.setattr(prompt_system,'audio_output_contract',changed)
    assert digest(original) != digest(prompt_system.spoken_reading_instructions())


def test_real_ffmpeg_review_frame_at_non_frame_boundary_has_caption(tmp_path):
    from manimind.post_produce import _resolve_ffmpeg_path
    import subprocess
    ffmpeg=_resolve_ffmpeg_path()
    if not ffmpeg:
        pytest.skip('optional real FFmpeg check')
    frame,track,output=tmp_path/'base.png',tmp_path/'caption.mov',tmp_path/'review.png'
    subprocess.run([ffmpeg,'-v','error','-y','-f','lavfi','-i','color=c=blue:s=128x72',
                    '-frames:v','1',str(frame)],check=True,capture_output=True)
    subprocess.run([ffmpeg,'-v','error','-y','-f','lavfi','-i',
                    'color=c=red:s=128x16:r=15:d=1,format=argb','-c:v','qtrle',str(track)],
                   check=True,capture_output=True)
    captions.caption_review_frame(frame,.5,{'track_path':str(track),'bottom_margin':4},output)
    pixel=subprocess.run([ffmpeg,'-v','error','-i',str(output),'-vf','crop=1:1:64:60,format=rgb24',
                          '-f','rawvideo','-'],check=True,capture_output=True).stdout
    assert len(pixel)==3 and pixel[0]>200 and pixel[1]<20 and pixel[2]<20


def measured_inputs(tmp_path, text, *, replacements=None, tokens=None):
    from production_fixtures import write_voice
    from manimind.audio_timeline import build_timeline
    from manimind.artifact_store import write_json
    root, sessions = tmp_path/'project', tmp_path/'sessions'
    root.mkdir(); sessions.mkdir()
    plan = SimpleNamespace(runtime_layout=SimpleNamespace(project_context_dir=str(root),
        session_context_root=str(sessions), output_dir=str(tmp_path/'outputs')))
    script = {'script_outline':[{'segment_id':'s1','narration':text}]}
    replacements = replacements or []
    spoken = text
    for item in reversed(replacements):
        spoken = spoken[:item['start_char']]+item['spoken']+spoken[item['end_char']:]
    tokens = tokens if tokens is not None else list(spoken.replace('，','').replace('。',''))
    audio = Path(write_voice(tmp_path/'voice.wav', spoken, duration=len(tokens)*.2+1))
    sha = hashlib.sha256(audio.read_bytes()).hexdigest()
    words = [{'text':token,'start_seconds':index*.2+.1,'end_seconds':index*.2+.2}
             for index,token in enumerate(tokens) if token.strip()]
    report = sessions/'asr.json'
    write_json(report, {'wav_sha256':sha,'transcript':{'source':'asr','wav_sha256':sha,'words':words}})
    timing = {'synthesis_scope':'complete_narration','complete_audio_path':str(audio),
        'complete_audio_sha256':sha,'segments':{'s1':{'audio_path':str(audio),'start_sample':0,
        'end_sample':round((len(tokens)*.2+1)*16000)}},
        'audio_quality':{'complete_take_review':{'report_path':str(report),
            'report_sha256':hashlib.sha256(report.read_bytes()).hexdigest()}}}
    write_json(root/'timing_manifest.json', timing)
    write_json(root/'spoken-narration.json', {'candidate':{'full_spoken_text':spoken,'replacements':replacements}})
    build_timeline(plan,script,timing)
    return plan, script


def test_asr_caption_mapping_preserves_prose_gaps_and_unconfirmed_state(tmp_path):
    text = '先观察点云的形状，再比较不同尺度的连边，最后保留原始讲稿。'
    plan, script = measured_inputs(tmp_path,text)
    root = Path(plan.runtime_layout.project_context_dir)
    before = {p:p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()}
    timeline = captions.caption_timeline(plan,script)
    span = timeline['segments']['s1']
    assert span['confirmed'] is False and span['timing_authority']=='verified_asr'
    assert ''.join(s['text'] for s in span['sentences'])==text
    assert len(span['sentences'])==3
    assert span['sentences'][0]['start_seconds']==.1
    assert span['sentences'][0]['end_seconds'] < span['sentences'][1]['start_seconds']
    assert json.loads((root/'audio-timeline.json').read_text(encoding='utf-8'))['segments']['s1']['sentences']==[]
    assert {p:p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()}==before
    style = json.loads((captions.ROOT/'configs/visual-style.json').read_text(encoding='utf-8'))
    data = captions.caption_plan(script,timeline,style)
    assert data['timing_source']=='verified_asr_word_boundaries'
    assert data['asr_evidence']['report_sha256']


def test_asr_captions_keep_written_math_and_english_tokens_whole(tmp_path):
    text = '先观察点云中的 $x^2$，然后保留 Transformer 和 3.14% 的完整写法，再比较相邻尺度的结构。'
    start = text.index('$x^2$')
    replacement = {'start_char':start,'end_char':start+5,'written':'$x^2$','spoken':'x squared'}
    plan,script = measured_inputs(tmp_path,text,replacements=[replacement])
    span = captions.caption_timeline(plan,script)['segments']['s1']
    chunks = [s['text'] for s in span['sentences']]
    assert ''.join(chunks)==text
    assert all(any(token in chunk for chunk in chunks) for token in ('$x^2$','Transformer','3.14%'))
    assert all('squared' not in chunk for chunk in chunks)


def test_markdown_spacing_does_not_exhaust_the_measured_caption_cut_budget(tmp_path):
    from manimind.manuscript import math_spans
    formula='$$\n'+r'\boxed{\dim\ker\Delta_k=\beta_k.}'+'\n$$'
    text='\n\n'+formula+'\n\n'+r'其中，$\beta_k$ 是第 $k$ 阶 Betti 数。按照惯例，零阶 Betti 数记录连通分支的数量，一阶 Betti 数记录独立的一维洞的数量。'
    readings=['拉普拉斯算子下标 k 的核的维数等于贝塔下标 k。','贝塔下标 k','k']
    replacements=[{'start_char':span['start_char'],'end_char':span['end_char'],
        'written':text[span['start_char']:span['end_char']],'spoken':reading,'kind':'mathematics'}
        for span,reading in zip(math_spans(text,strict=True),readings)]
    actual='拉普拉斯算子下标k的上标ij的核的为数等于β下标k其中β下标k是dk接Betty数按照惯例临阶拜提树记录联通分支的数量一阶拜提树记录独立的一维洞的数量'
    plan,script=measured_inputs(tmp_path,text,replacements=replacements,tokens=list(actual))
    before={p:p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()}
    view=captions.caption_timeline(plan,script)
    span=view['segments']['s1']
    assert not span['confirmed'] and span['timing_authority']=='verified_asr'
    assert ''.join(row['text'] for row in span['sentences'])==text
    assert len(span['sentences'])>1 and any(formula in row['text'] for row in span['sentences'])
    assert all(row['source']=='asr_boundary' for row in span['sentences'])
    for row in span['sentences']:
        assert any(abs(row['start_seconds']-(i*.2+.1))<1/16000 for i in range(len(actual)))
        assert any(abs(row['end_seconds']-(i*.2+.2))<1/16000 for i in range(len(actual)))
    assert {p:p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()}==before


def test_dense_multiline_formula_uses_its_measured_reading_without_a_source_length_cut(tmp_path):
    from manimind.manuscript import markdown_replacements
    formula = '$$\n'+r'\begin{aligned}'+'\n'+r'x &= \frac{a+b+c+d+e+f}{g+h+i+j+k+l}\\'+'\n\n'+r'y &= 2\quad\text{米}\end{aligned}'+'\n$$'
    text = '**观察** '+formula+'，然后比较结果。'
    first = text.index(formula)
    edits = [*markdown_replacements(text),{'start_char':first,'end_char':first+len(formula),
             'written':formula,'spoken':'点 x 等于这个分数，点 y 等于二米','kind':'mathematics'}]
    plan,script = measured_inputs(tmp_path,text,replacements=sorted(edits,key=lambda r:r['start_char']))
    timeline = captions.caption_timeline(plan,script)
    assert ''.join(s['text'] for s in timeline['segments']['s1']['sentences']) == text
    style = json.loads((captions.ROOT/'configs/visual-style.json').read_text(encoding='utf-8'))
    data = captions.caption_plan(script,timeline,style)
    runs = [run for entry in data['entries'] for run in entry['runs']]
    assert [run['text'] for run in runs if 'formula' in run] == [formula]
    assert '**' not in ''.join(run['text'] for run in runs)
    assert all(row['end_seconds'] > row['start_seconds'] for row in data['entries'])


def test_asr_caption_cuts_cannot_split_a_recognized_word(tmp_path):
    text = '先观察点云的形状，再比较不同尺度的连边，最后保留原始讲稿。'
    tokens = list('先观察点云的形')+['状再']+list('比较不同尺度的连边最后保留原始讲稿')
    plan,script = measured_inputs(tmp_path,text,tokens=tokens)
    sentences = captions.caption_timeline(plan,script)['segments']['s1']['sentences']
    assert all(not s['text'].endswith('形状，') for s in sentences)
    assert ''.join(s['text'] for s in sentences)==text


def test_complete_asr_captions_do_not_require_paragraph_slices_or_cut_inside_words(tmp_path):
    from manimind.audio_timeline import build_timeline
    from manimind.artifact_store import write_json
    text = '先观察点云的形状，\n\n再比较不同尺度的连边，最后保留原始讲稿。'
    tokens = list('先观察点云的形')+['状再']+list('比较不同尺度的连边最后保留原始讲稿')
    plan, script = measured_inputs(tmp_path, text, tokens=tokens)
    split = text.index('再比较')
    script['script_outline'] = [{'segment_id':'s1', 'narration':text[:split]},
                                {'segment_id':'s2', 'narration':text[split:]}]
    root = Path(plan.runtime_layout.project_context_dir)
    timing = json.loads((root/'timing_manifest.json').read_text(encoding='utf-8'))
    timing['segments'] = {}
    write_json(root/'timing_manifest.json', timing)
    build_timeline(plan, script, timing)
    before = {p:p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()}
    timeline = captions.caption_timeline(plan, script)
    style = json.loads((captions.ROOT/'configs/visual-style.json').read_text(encoding='utf-8'))
    data = captions.caption_plan(script, timeline, style)
    assert ''.join(entry['text'] for entry in data['entries']) == text
    assert not any(entry['text'].endswith('形状，') for entry in data['entries'])
    assert timeline['segments'] == {} and timeline['gaps'] == ['s1', 's2']
    assert data['timing_source'] == 'verified_asr_word_boundaries'
    assert {p:p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()} == before
    from manimind.post_produce import _write_subtitle_file, _format_srt_time
    srt = Path(_write_subtitle_file(output_dir=tmp_path/'export', outline=script['script_outline'], timeline=timeline)).read_text(encoding='utf-8')
    for entry in data['entries']:
        assert _format_srt_time(entry['start_seconds'])+' --> '+_format_srt_time(entry['end_seconds']) in srt
    assert len(srt.strip().split('\n\n')) == len(data['entries'])


def test_complete_asr_caption_view_keeps_manual_sentence_times_and_silence(tmp_path):
    from manimind.audio_timeline import build_timeline, update_ranges, update_timeline
    from manimind.artifact_store import write_json
    text = '人工已标时间，随后继续观察，最后保留原始讲稿。'
    plan, script = measured_inputs(tmp_path, text)
    split = text.index('随后')
    script['script_outline'] = [{'segment_id':'s1', 'narration':text[:split]},
                                {'segment_id':'s2', 'narration':text[split:]}]
    root = Path(plan.runtime_layout.project_context_dir)
    timing = json.loads((root/'timing_manifest.json').read_text(encoding='utf-8'))
    timing['segments'] = {}
    write_json(root/'timing_manifest.json', timing)
    build_timeline(plan, script, timing)
    update_ranges(plan, script, [{'segment_id':'s1', 'start_sample':0, 'end_sample':20800, 'source':'human'}])
    manual = [{'text':text[:split], 'start_seconds':.3, 'end_seconds':1.15, 'source':'human'}]
    update_timeline(plan, script, 's1', sentences=manual, bookmarks=[], confirmed=True)
    before = (root/'audio-timeline.json').read_bytes()
    view = captions.caption_timeline(plan, script)
    assert view['caption_entries'][0]['text'] == text[:split]
    assert view['caption_entries'][0]['start_seconds'] == .3
    assert view['caption_entries'][0]['end_seconds'] == 1.15
    assert view['caption_entries'][1]['start_seconds'] > 1.15
    assert view['segments']['s1']['confirmed'] is True
    assert (root/'audio-timeline.json').read_bytes() == before


@pytest.mark.parametrize('change', ['report', 'waveform', 'missing', 'omission', 'ambiguous'])
def test_partial_paragraphs_cannot_bypass_caption_evidence_checks(tmp_path, change):
    from manimind.audio_timeline import build_timeline
    from manimind.artifact_store import write_json
    text = '先观察点云的形状，再比较不同尺度的连边，最后保留原始讲稿。'
    if change == 'ambiguous': text = '同样内容反复出现并缺少唯一定位，'*16
    plan, script = measured_inputs(tmp_path, text, tokens=list('无关的识别内容') if change == 'omission' else None)
    root = Path(plan.runtime_layout.project_context_dir)
    timing = json.loads((root/'timing_manifest.json').read_text(encoding='utf-8'))
    timing['segments'] = {}
    if change == 'missing': timing['audio_quality'] = {}
    write_json(root/'timing_manifest.json', timing)
    build_timeline(plan, script, timing)
    if change == 'report': (tmp_path/'sessions/asr.json').write_text('{}', encoding='utf-8')
    if change == 'waveform': (tmp_path/'voice.wav').write_bytes((tmp_path/'voice.wav').read_bytes()+b'changed')
    before = (root/'audio-timeline.json').read_bytes()
    with pytest.raises(ValueError): captions.caption_timeline(plan, script)
    assert (root/'audio-timeline.json').read_bytes() == before


@pytest.mark.parametrize('change',['report','waveform','omission','ambiguous','missing'])
def test_asr_caption_derivation_rejects_stale_missing_and_ambiguous_evidence(tmp_path,change):
    text = '先观察点云的形状，再比较不同尺度的连边，最后保留原始讲稿。'
    if change=='ambiguous':text = '同样内容反复出现并缺少唯一定位，'*16
    tokens = list('不支持当前讲稿的其他声音') if change=='omission' else None
    plan,script = measured_inputs(tmp_path,text,tokens=tokens)
    root = Path(plan.runtime_layout.project_context_dir)
    if change=='report':(tmp_path/'sessions/asr.json').write_text('{}',encoding='utf-8')
    if change=='waveform':(tmp_path/'voice.wav').write_bytes((tmp_path/'voice.wav').read_bytes()+b'changed')
    if change=='missing':
        timing=json.loads((root/'timing_manifest.json').read_text(encoding='utf-8'))
        timing['audio_quality']={}
        (root/'timing_manifest.json').write_text(json.dumps(timing),encoding='utf-8')
    before=(root/'audio-timeline.json').read_bytes()
    with pytest.raises(ValueError):captions.caption_timeline(plan,script)
    assert (root/'audio-timeline.json').read_bytes()==before


def test_manual_caption_marks_do_not_require_asr_or_change_confirmation(tmp_path):
    from manimind.audio_timeline import update_timeline
    plan,script=measured_inputs(tmp_path,'人工实测时间。')
    root=Path(plan.runtime_layout.project_context_dir)
    manual=[{'text':'人工实测时间。','start_seconds':.1,'end_seconds':1.,'source':'human'}]
    update_timeline(plan,script,'s1',sentences=manual,bookmarks=[],confirmed=True)
    (tmp_path/'sessions/asr.json').write_text('{}',encoding='utf-8')
    span=captions.caption_timeline(plan,script)['segments']['s1']
    assert span['confirmed'] is True and span['sentences']==manual
    assert 'timing_authority' not in span


def test_removed_ai_review_images_do_not_block_a_valid_caption_track(tmp_path,monkeypatch):
    root=tmp_path/'outputs'
    track=root/'subtitles'/'captions.mov'
    track.parent.mkdir(parents=True)
    track.write_bytes(b'bound caption track')
    missing=root/'subtitles/review-frames/unused.png'
    receipt={'input_sha256':'current','files':{str(track):hashlib.sha256(track.read_bytes()).hexdigest(),str(missing):'old-image'}}
    (root/'subtitles/caption-track.json').write_text(json.dumps(receipt),encoding='utf-8')
    plan=SimpleNamespace(runtime_layout=SimpleNamespace(output_dir=str(root)))
    monkeypatch.setattr(captions,'_inputs',lambda _:({},'current'))
    result=captions.current_caption_track(plan)
    assert result['files']=={str(track):receipt['files'][str(track)]}


def test_caption_render_reuses_track_without_automatic_picture_review_frames(tmp_path,monkeypatch):
    data=captions.caption_plan(*inputs())
    plan=SimpleNamespace(runtime_layout=SimpleNamespace(output_dir=str(tmp_path/'outputs'),
                                                      session_context_root=str(tmp_path/'sessions'),
                                                      project_context_dir=str(tmp_path/'project')))
    monkeypatch.setattr(captions,'_inputs',lambda _: (data,'caption-input-identity'))
    monkeypatch.setattr('manimind.worker_adapters._find_tool',lambda *args:'offline-manim')
    calls=[]
    def render(command,**kwargs):
        calls.append(command)
        media=Path(command[command.index('--media_dir')+1]);media.mkdir(parents=True)
        (media/'captions.mov').write_bytes(b'offline caption strip')
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(captions,'run_logged_process',render)
    monkeypatch.setattr('manimind.post_produce._probe_video_duration',lambda _:data['duration_seconds'])
    frames=[]
    monkeypatch.setattr(captions,'_prepare_review_frames',lambda p,r:frames.append(r) or r)
    early=captions.render_caption_track(plan,'early',prepare_review_frames=False)
    assert not frames and Path(early['track_path']).read_bytes()==b'offline caption strip'
    final=captions.render_caption_track(plan,'final')
    assert len(calls)==1 and not frames and final==early


def test_unchanged_caption_source_and_plan_migrate_without_rerender(tmp_path,monkeypatch):
    root=tmp_path/'outputs'
    folder=root/'subtitles'/'old'
    folder.mkdir(parents=True)
    data={'exact':'measured plan'}
    source=folder/'captions.py';source.write_text('same renderer',encoding='utf-8')
    manifest=folder/'plan.json';manifest.write_text(json.dumps(data),encoding='utf-8')
    track=folder/'captions.mov';track.write_bytes(b'existing track')
    receipt={'input_sha256':'old module hash identity','files':{
        str(p):hashlib.sha256(p.read_bytes()).hexdigest() for p in (source,manifest,track)}}
    path=root/'subtitles/caption-track.json'
    path.write_text(json.dumps(receipt),encoding='utf-8')
    plan=SimpleNamespace(runtime_layout=SimpleNamespace(output_dir=str(root)))
    monkeypatch.setattr(captions,'_inputs',lambda _:(data,'new renderer identity'))
    monkeypatch.setattr(captions,'caption_scene_source',lambda _:'same renderer')
    monkeypatch.setattr(captions,'run_logged_process',lambda *a,**k:pytest.fail('identical track must not rerender'))
    result=captions.render_caption_track(plan,'same')
    assert result['input_sha256']=='new renderer identity'
    assert json.loads(path.read_text(encoding='utf-8'))['input_sha256']==result['input_sha256']
    assert track.read_bytes()==b'existing track'
    manifest.write_text(json.dumps({'changed':'plan'}),encoding='utf-8')
    monkeypatch.setattr(captions,'_inputs',lambda _:({'exact':'different'},'other identity'))
    with pytest.raises(ValueError,match='caption_track_stale'):
        captions.current_caption_track(plan)
