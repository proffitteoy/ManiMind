"""Delivery selects the video already bound by its producer's quality receipt."""
import hashlib
import os
from pathlib import Path
import subprocess

import pytest

from manimind.artifact_store import write_output_key
from manimind import post_produce
from test_post_produce_segment_collection import _build_hybrid_plan
from test_execution_control import plan


def archive_inputs(tmp_path):
    import json
    plan=_build_hybrid_plan(tmp_path)
    output=Path(plan.runtime_layout.output_dir)
    project=Path(plan.runtime_layout.project_context_dir)
    output.mkdir(parents=True,exist_ok=True)
    Path(plan.source_bundle.paper_path).write_text('source paper',encoding='utf-8')
    for kind in ('narration.script','storyboard.master','review.report'):
        write_output_key(plan=plan,session_id='archive',key=f'{plan.project_id}.{kind}',payload={'kind':kind})
    project.joinpath('timing_manifest.json').write_text('{}',encoding='utf-8')
    scene=output/'manim/seg-1/scene.py'
    scene.parent.mkdir(parents=True)
    scene.write_text('original scene',encoding='utf-8')
    assets={name:output/name for name in ('final.mp4','captions.srt','narration.wav')}
    for name,path in assets.items():path.write_bytes(name.encode())
    manifest=write_output_key(plan=plan,session_id='archive',key=f'{plan.project_id}.asset.manifest',
        payload={'approved_records':[{'artifact_files':[str(scene)]}]})
    return plan,dict(manifest_path=manifest,final_video=str(assets['final.mp4']),
        subtitle_file=str(assets['captions.srt']),audio_path=str(assets['narration.wav'])),scene


def test_delivery_archive_verifies_relative_files_and_preserves_each_finished_version(tmp_path):
    import json
    plan,kwargs,scene=archive_inputs(tmp_path)
    for root in (Path(plan.runtime_layout.output_dir),Path(plan.runtime_layout.project_context_dir)):
        (root/'.env').write_text('SECRET=must-not-archive',encoding='utf-8')
    first=post_produce._archive_delivery(plan,'archive',**kwargs)
    root=Path(first['path'])
    manifest=json.loads(Path(first['manifest']).read_text(encoding='utf-8'))
    assert manifest['scope']=='finished product and production evidence; not a portable execution checkpoint'
    assert 'delivery/final.mp4' in {row['path'] for row in manifest['files']}
    assert 'shots/manim/seg-1/scene.py' in {row['path'] for row in manifest['files']}
    for row in manifest['files']:
        path=root/row['path']
        assert not Path(row['path']).is_absolute() and path.resolve().is_relative_to(root.resolve())
        assert hashlib.sha256(path.read_bytes()).hexdigest()==row['sha256']
        assert '.env' not in row['path']
    assert post_produce._archive_delivery(plan,'archive',**kwargs)==first
    previous={p:p.read_bytes() for p in root.rglob('*') if p.is_file()}
    scene.write_text('revised scene',encoding='utf-8')
    second=post_produce._archive_delivery(plan,'archive',**kwargs)
    assert second['path']!=first['path'] and all(p.read_bytes()==raw for p,raw in previous.items())


def test_delivery_archive_resumes_an_interrupted_copy_without_publishing_partial_output(tmp_path,monkeypatch):
    plan,kwargs,_=archive_inputs(tmp_path)
    copy=post_produce.shutil.copyfile
    interrupted=[]
    def fail_once(source,target,*args,**kwargs):
        if not interrupted:
            interrupted.append(target)
            Path(target).write_bytes(b'partial')
            raise OSError('fixture disk failure')
        return copy(source,target,*args,**kwargs)
    monkeypatch.setattr(post_produce.shutil,'copyfile',fail_once)
    with pytest.raises(OSError,match='fixture disk failure'):
        post_produce._archive_delivery(plan,'archive',**kwargs)
    archive_root=Path(plan.runtime_layout.output_dir).parent/'archives'/plan.project_id
    assert not list(archive_root.glob('*/manifest.json'))
    result=post_produce._archive_delivery(plan,'archive',**kwargs)
    assert Path(result['manifest']).is_file()


@pytest.mark.parametrize('changed',['delivery/final.mp4','manifest.json'])
def test_delivery_archive_rejects_changed_published_bytes(tmp_path,changed):
    plan,kwargs,_=archive_inputs(tmp_path)
    first=post_produce._archive_delivery(plan,'archive',**kwargs)
    (Path(first['path'])/changed).write_bytes(b'tampered')
    with pytest.raises(RuntimeError,match='delivery_archive_changed'):
        post_produce._archive_delivery(plan,'archive',**kwargs)


def test_delivery_archive_detects_source_changes_during_copy(tmp_path,monkeypatch):
    plan,kwargs,scene=archive_inputs(tmp_path)
    copy=post_produce.shutil.copyfile
    def mutate(source,target,*args,**kwargs):
        result=copy(source,target,*args,**kwargs)
        if Path(source)==scene:scene.write_text('changed while copying',encoding='utf-8')
        return result
    monkeypatch.setattr(post_produce.shutil,'copyfile',mutate)
    with pytest.raises(RuntimeError,match='delivery_archive_source_changed:shots/'):
        post_produce._archive_delivery(plan,'archive',**kwargs)


@pytest.mark.parametrize('medium', ['html', 'manim', 'svg'])
def test_collected_approved_video_uses_quality_binding_instead_of_mtime(tmp_path, medium):
    plan = _build_hybrid_plan(tmp_path)
    parent = Path(plan.runtime_layout.output_dir) / medium / 'seg-1/scene.mp4'
    child = parent.parent / 'child/scene.mp4'
    child.parent.mkdir(parents=True)
    parent.write_bytes(b'complete segment')
    child.write_bytes(b'one child shot')
    metadata = {'visual_quality': {'video_sha256': hashlib.sha256(parent.read_bytes()).hexdigest()}}
    write_output_key(plan=plan, session_id='session-1', key=f'{plan.project_id}.{medium}.seg-1.approved',
        payload={'output_key': f'{plan.project_id}.{medium}.seg-1.approved',
                 'artifact_files': [str(parent), str(child)], 'artifact_metadata': metadata})
    records = post_produce._collect_approved_records(plan)
    assert records[0]['artifact_metadata'] == metadata
    os.utime(parent, (1000000000, 1000000000))
    os.utime(child, (1000000010, 1000000010))
    assert post_produce._collect_segment_video_tracks(plan, records, session_id='session-1')['ordered'] == [str(parent)]


@pytest.mark.parametrize('present', [True, False])
def test_changed_bound_video_is_rejected_before_any_fallback_render(tmp_path, monkeypatch, present):
    plan = _build_hybrid_plan(tmp_path)
    video = tmp_path / 'scene.mp4'
    if present:
        video.write_bytes(b'changed after production')
    record = {'output_key': f'{plan.project_id}.html.seg-1.approved', 'artifact_files': [str(video)],
              'artifact_metadata': {'visual_quality': {'video_sha256': hashlib.sha256(b'approved').hexdigest()}}}
    monkeypatch.setattr(post_produce, '_render_html_segment_video',
                        lambda *_: pytest.fail('a stale bound video must not be rerendered during delivery'))
    with pytest.raises(ValueError, match='approved_video_binding_mismatch'):
        post_produce._collect_segment_video_tracks(plan, [record], session_id='session-1')


def test_legacy_record_with_multiple_videos_requires_an_explicit_binding(tmp_path):
    plan = _build_hybrid_plan(tmp_path)
    videos = [tmp_path / 'first.mp4', tmp_path / 'second.mp4']
    for index, video in enumerate(videos):
        video.write_bytes(str(index).encode())
    record = {'output_key': f'{plan.project_id}.html.seg-1.approved',
              'artifact_files': [str(video) for video in videos]}
    with pytest.raises(ValueError, match='approved_video_ambiguous'):
        post_produce._collect_segment_video_tracks(plan, [record], session_id='session-1')


def test_real_multi_shot_video_binding_survives_child_timestamp_changes(tmp_path):
    ffmpeg = post_produce._resolve_ffmpeg_path()
    if not ffmpeg:
        pytest.skip('FFmpeg integration dependency unavailable')
    plan = _build_hybrid_plan(tmp_path)
    parent, child = tmp_path / 'segment.mp4', tmp_path / 'child.mp4'
    for target, duration in [(parent, 30), (child, 15)]:
        subprocess.run([ffmpeg, '-y', '-v', 'error', '-f', 'lavfi', '-i',
            f'color=c=red:s=160x90:r=2:d={duration}', '-c:v', 'libx264', '-pix_fmt', 'yuv420p', str(target)],
            capture_output=True, check=True, timeout=30)
    record = {'output_key': f'{plan.project_id}.html.seg-1.approved',
              'artifact_files': [str(parent), str(child)],
              'artifact_metadata': {'visual_quality': {'video_sha256': hashlib.sha256(parent.read_bytes()).hexdigest()}}}
    os.utime(parent, (1000000000, 1000000000))
    os.utime(child, (1000000010, 1000000010))
    selected = post_produce._collect_segment_video_tracks(plan, [record], session_id='session-1')['ordered']
    assert len(selected) == 1
    assert post_produce._probe_video_duration(selected[0]) == pytest.approx(30, abs=.01)
def _measured_transition_inputs(tmp_path):
    import hashlib,json
    from test_caption_track import measured_inputs
    from manimind.artifact_store import read_project_output,write_project_output,write_json
    plan,script=measured_inputs(tmp_path,'one two',tokens=['one','two'])
    plan.project_id='transition-test'
    root=Path(plan.runtime_layout.project_context_dir)
    timing=json.loads((root/'timing_manifest.json').read_text(encoding='utf-8'))
    report=tmp_path/'sessions/asr.json'
    value=json.loads(report.read_text(encoding='utf-8'))
    value['transcript']['words'][1].update(start_seconds=1.2,end_seconds=1.3)
    write_json(report,value)
    timing['audio_quality']['complete_take_review']['report_sha256']=hashlib.sha256(report.read_bytes()).hexdigest()
    write_json(root/'timing_manifest.json',timing)
    write_project_output(plan,'narration.script',script)
    count=round(1.4*16000)
    write_project_output(plan,'storyboard.master',{'shots':[
        {'shot_id':'one','start_sample':0,'end_sample':19200},
        {'shot_id':'two','start_sample':19200,'end_sample':count}]})
    row={'start_sample':6400,'end_sample':19200,'next_shot_id':'two','style':'paper_cut','reason':'内容转折'}
    return plan,row


@pytest.mark.parametrize('change',[None,'outside_pause','wrong_boundary','xfade'])
def test_transition_edits_require_actual_pauses_and_preserve_shot_timing(tmp_path,change):
    from manimind.post_produce import transition_plan
    from manimind.artifact_store import write_project_output
    plan,row=_measured_transition_inputs(tmp_path)
    if change=='outside_pause':row['start_sample']=1600
    if change=='wrong_boundary':row['end_sample']=19000
    if change=='xfade':row['style']='xfade'
    if change:
        with pytest.raises(ValueError,match='transition_requires_measured_pause'):
            transition_plan(plan,[row])
    else:
        record=transition_plan(plan,[row],authority='human')
        write_project_output(plan,'visual.transitions',record)
        assert transition_plan(plan)['transitions']==[row]


def test_real_transition_filter_keeps_duration_and_only_fades_during_the_pause(tmp_path,monkeypatch):
    import subprocess
    from manimind.post_produce import transition_plan,_apply_transitions,_probe_video_duration,_resolve_ffmpeg_path
    from manimind.artifact_store import write_project_output
    ffmpeg=_resolve_ffmpeg_path()
    if not ffmpeg:pytest.skip('FFmpeg not installed')
    plan,row=_measured_transition_inputs(tmp_path)
    write_project_output(plan,'visual.transitions',transition_plan(plan,[row],authority='human'))
    source,out=tmp_path/'source.mp4',tmp_path/'edited.mp4'
    subprocess.run([ffmpeg,'-v','error','-y','-f','lavfi','-i','color=c=blue:s=32x32:r=20:d=1.4',str(source)],check=True,capture_output=True)
    _apply_transitions(plan,source,out)
    assert abs(_probe_video_duration(str(source))-_probe_video_duration(str(out)))<.001
    def rgb(t):
        return subprocess.run([ffmpeg,'-v','error','-ss',str(t),'-i',str(out),'-vf','crop=1:1:16:16,format=rgb24','-frames:v','1','-f','rawvideo','-'],check=True,capture_output=True).stdout
    assert rgb(.1)[2]>200 and rgb(1.3)[2]>200
    pixel=rgb(.85)
    assert pixel[0]>220 and pixel[1]>200 and 150<pixel[2]<220


def test_independent_clips_quantize_absolute_sample_boundaries_without_cumulative_drift(plan,tmp_path,monkeypatch):
    import json
    from types import SimpleNamespace
    from production_fixtures import write_voice
    from manimind.artifact_store import write_project_output,write_json
    root=Path(plan.runtime_layout.project_context_dir)
    audio=write_voice(tmp_path/'locked.wav','原录音',duration=.96)
    write_json(root/'timing_manifest.json',{'complete_audio_path':audio,'segments':{}})
    write_project_output(plan,'storyboard.master',{'shots':[
        {'shot_id':'s1','start_sample':0,'end_sample':7680},
        {'shot_id':'s2','start_sample':7680,'end_sample':15360}]})
    monkeypatch.setattr(post_produce,'_resolve_ffmpeg_path',lambda:'offline-ffmpeg')
    monkeypatch.setattr(post_produce,'_probe_video_duration',lambda _: .48)
    monkeypatch.setattr(post_produce,'_collect_segment_video_tracks',lambda *a,**k:{'ordered':['a.mp4','b.mp4'],'missing_segments':[],
        'html':[],'manim':[],'svg':[]})
    commands=[]
    def run(command,**kwargs):
        commands.append(command)
        Path(command[-1]).write_bytes(b'offline media')
        return SimpleNamespace(returncode=0,stderr='',stdout='')
    monkeypatch.setattr('manimind.execution_control.run_logged_process',run)
    post_produce._build_final_video(plan=plan,session_id='test',output_dir=tmp_path/'review',approved_records=[],tts_output=None)
    filters=[row[row.index('-vf')+1] for row in commands if '-vf' in row]
    assert 'trim=end_frame=14' in filters[0]
    assert 'trim=end_frame=15' in filters[1]
