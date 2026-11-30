"""post_produce 分段视频收集回归测试。"""

from pathlib import Path
import pytest

from manimind.artifact_store import write_output_key
from manimind.bootstrap import build_runtime_layout
from manimind.models import RuntimeLayout, SegmentModality, SegmentSpec, SourceBundle
from manimind.post_produce import _collect_segment_video_tracks, _collect_segment_videos
from manimind.workflow import build_project_plan


def _build_hybrid_plan(tmp_path: Path):
    plan = build_project_plan(
        project_id="demo-post",
        title="demo-post",
        source_bundle=SourceBundle(paper_path=str(tmp_path / "paper.md")),
        segments=[
            SegmentSpec(
                id="seg-1",
                title="hybrid",
                goal="goal",
                narration="narration",
                modality=SegmentModality.HYBRID,
                formulas=["x^2"],
            )
        ],
    )
    layout = build_runtime_layout("demo-post", root=tmp_path)
    plan.runtime_layout = RuntimeLayout(
        project_context_dir=layout.project_context_dir,
        session_context_root=layout.session_context_root,
        output_dir=layout.output_dir,
        bootstrap_report=layout.bootstrap_report,
        doctor_report=layout.doctor_report,
    )
    return plan


def test_collect_segment_videos_selects_single_video_per_segment(tmp_path: Path) -> None:
    plan = _build_hybrid_plan(tmp_path)
    output_root = Path(plan.runtime_layout.output_dir)
    manim_mp4 = output_root / "manim" / "seg-1" / "scene.mp4"
    html_mp4 = output_root / "html" / "seg-1" / "scene.mp4"
    manim_mp4.parent.mkdir(parents=True, exist_ok=True)
    html_mp4.parent.mkdir(parents=True, exist_ok=True)
    manim_mp4.write_bytes(b"manim")
    html_mp4.write_bytes(b"html")

    approved_records = [
        {
            "output_key": f"{plan.project_id}.manim.seg-1.approved",
            "artifact_files": [str(manim_mp4)],
        },
        {
            "output_key": f"{plan.project_id}.html.seg-1.approved",
            "artifact_files": [str(html_mp4)],
        },
    ]

    videos = _collect_segment_videos(plan, approved_records)
    assert videos == [str(manim_mp4)]


def test_collect_segment_videos_respects_planner_worker_route(tmp_path: Path) -> None:
    plan = _build_hybrid_plan(tmp_path)
    output_root = Path(plan.runtime_layout.output_dir)
    manim_mp4 = output_root / "manim" / "seg-1" / "scene.mp4"
    html_mp4 = output_root / "html" / "seg-1" / "scene.mp4"
    manim_mp4.parent.mkdir(parents=True, exist_ok=True)
    html_mp4.parent.mkdir(parents=True, exist_ok=True)
    manim_mp4.write_bytes(b"manim")
    html_mp4.write_bytes(b"html")

    write_output_key(
        plan=plan,
        session_id="session-1",
        key=f"{plan.project_id}.narration.script",
        payload={
            "planner_brief": {
                "segment_priorities": [
                    {
                        "segment_id": "seg-1",
                        "primary_worker_path": "html",
                    }
                ]
            }
        },
    )

    approved_records = [
        {
            "output_key": f"{plan.project_id}.manim.seg-1.approved",
            "artifact_files": [str(manim_mp4)],
        },
        {
            "output_key": f"{plan.project_id}.html.seg-1.approved",
            "artifact_files": [str(html_mp4)],
        },
    ]

    videos = _collect_segment_videos(
        plan,
        approved_records,
        session_id="session-1",
    )
    assert videos == [str(html_mp4)]


def test_collect_segment_video_tracks_marks_missing_segment_when_planned_route_absent(
    tmp_path: Path,
) -> None:
    plan = _build_hybrid_plan(tmp_path)
    write_output_key(
        plan=plan,
        session_id="session-1",
        key=f"{plan.project_id}.narration.script",
        payload={
            "planner_brief": {
                "segment_priorities": [
                    {
                        "segment_id": "seg-1",
                        "primary_worker_path": "html",
                    }
                ]
            }
        },
    )

    tracks = _collect_segment_video_tracks(
        plan,
        approved_records=[],
        session_id="session-1",
    )
    assert tracks["ordered"] == []
    assert tracks["missing_segments"] == ["seg-1:html"]


@pytest.mark.parametrize('with_audio_timing', [False, True])
def test_mixed_frame_rate_clips_keep_their_combined_real_duration(tmp_path,monkeypatch,with_audio_timing):
    import json
    import shutil
    import subprocess
    import pytest
    from manimind import post_produce
    ffmpeg=shutil.which('ffmpeg')
    if not ffmpeg and Path('D:/ffmpeg/bin/ffmpeg.exe').is_file():
        ffmpeg='D:/ffmpeg/bin/ffmpeg.exe'
    if not ffmpeg:
        pytest.skip('ffmpeg integration dependency unavailable')
    probe=str(Path(ffmpeg).with_name('ffprobe.exe' if ffmpeg.endswith('.exe') else 'ffprobe'))
    plan=_build_hybrid_plan(tmp_path)
    plan.segments.append(SegmentSpec(id='seg-2',title='second',goal='second',narration='second',modality=SegmentModality.HTML))
    records=[]
    for index,fps in enumerate([12,15],1):
        video=tmp_path/f'scene-{index}.mp4'
        duration = (1.4 if index==1 else .8) if with_audio_timing else 1
        subprocess.run([ffmpeg,'-y','-v','error','-f','lavfi','-i',f'color=c=0xF0E5C8:s=160x90:r={fps}:d={duration}',
                        '-c:v','libx264','-pix_fmt','yuv420p',str(video)],check=True,capture_output=True)
        medium='manim' if index==1 else 'html'
        records.append({'output_key':f'{plan.project_id}.{medium}.seg-{index}.approved','artifact_files':[str(video)]})
    if with_audio_timing:
        timing_path=Path(plan.runtime_layout.project_context_dir)/'timing_manifest.json'
        timing_path.parent.mkdir(parents=True,exist_ok=True)
        timing_path.write_text(json.dumps({'segments':{s.id:{'duration_seconds':1} for s in plan.segments}}),encoding='utf-8')
    monkeypatch.setattr(post_produce,'_resolve_ffmpeg_path',lambda:ffmpeg)
    target,error=post_produce._build_final_video(plan=plan,session_id='session-1',output_dir=tmp_path/'delivery',
                                               approved_records=records,tts_output=None)
    assert error is None
    result=subprocess.run([probe,'-v','error','-show_entries','format=duration','-of','json',target],
                          capture_output=True,text=True,check=True)
    assert float(json.loads(result.stdout)['format']['duration'])==pytest.approx(2,abs=.08)
    if with_audio_timing:
        for clip in (tmp_path/'delivery/video').glob('normalized-*.mp4'):
            checked=subprocess.run([probe,'-v','error','-show_entries','format=duration','-of','json',str(clip)],
                                   capture_output=True,text=True,check=True)
            assert float(json.loads(checked.stdout)['format']['duration'])==pytest.approx(1,abs=.04)


@pytest.mark.parametrize('targets,expected_start,expected_frames', [
    (['shot-1', 'shot-2'], 0, 20),
    (['shot-2'], 8, 12),
])
def test_locked_shot_audio_reuses_or_crops_original_samples_without_overwrite(
    tmp_path, monkeypatch, targets, expected_start, expected_frames,
):
    import hashlib
    import json
    import wave
    from manimind.artifact_store import write_project_output
    from manimind.post_produce import _join_locked_audio

    plan = _build_hybrid_plan(tmp_path)
    original = tmp_path / 'locked.wav'
    samples = b''.join(value.to_bytes(2, 'little', signed=True) for value in range(20))
    with wave.open(str(original), 'wb') as source:
        source.setnchannels(1)
        source.setsampwidth(2)
        source.setframerate(8000)
        source.writeframes(samples)
    original_bytes = original.read_bytes()
    timing = Path(plan.runtime_layout.project_context_dir) / 'timing_manifest.json'
    timing.parent.mkdir(parents=True, exist_ok=True)
    timing.write_text(json.dumps({'complete_audio_path': str(original),
        'complete_audio_sha256': hashlib.sha256(original_bytes).hexdigest()}), encoding='utf-8')
    write_project_output(plan, 'storyboard.master', {'shots': [
        {'shot_id': 'shot-1', 'start_sample': 0, 'end_sample': 8},
        {'shot_id': 'shot-2', 'start_sample': 8, 'end_sample': 20},
    ]})
    from unittest.mock import Mock
    # This fixture isolates PCM slicing; the full text/ASR gate is covered in
    # test_production_graph and must still be called before a preview is made.
    check_shots = Mock()
    monkeypatch.setattr('manimind.production_assets.shot_view', check_shots)

    target = tmp_path / 'preview.wav'
    result = Path(_join_locked_audio(plan, targets, target))
    check_shots.assert_called_once_with(plan, [
        {'shot_id': 'shot-1', 'start_sample': 0, 'end_sample': 8},
        {'shot_id': 'shot-2', 'start_sample': 8, 'end_sample': 20},
    ], require_complete=True)
    with wave.open(str(result), 'rb') as audio:
        assert audio.getnframes() == expected_frames
        assert audio.readframes(expected_frames) == samples[expected_start * 2:(expected_start + expected_frames) * 2]
    assert original.read_bytes() == original_bytes
    if len(targets) == 2:
        assert result == original and not target.exists()
    else:
        assert result == target
        with pytest.raises(ValueError, match='audio_would_overwrite_master'):
            _join_locked_audio(plan, targets, original)
        assert original.read_bytes() == original_bytes


def test_locked_shot_audio_refuses_changed_master_before_writing_preview(tmp_path):
    import hashlib
    import json
    from manimind.artifact_store import write_project_output
    from manimind.post_produce import _join_locked_audio

    plan = _build_hybrid_plan(tmp_path)
    original = tmp_path / 'locked.wav'
    original.write_bytes(b'changed recording')
    timing = Path(plan.runtime_layout.project_context_dir) / 'timing_manifest.json'
    timing.parent.mkdir(parents=True, exist_ok=True)
    timing.write_text(json.dumps({'complete_audio_path': str(original),
        'complete_audio_sha256': hashlib.sha256(b'approved recording').hexdigest()}), encoding='utf-8')
    write_project_output(plan, 'storyboard.master', {'shots': [
        {'shot_id': 'shot-1', 'start_sample': 0, 'end_sample': 8},
    ]})
    target = tmp_path / 'preview.wav'
    with pytest.raises(ValueError, match='complete_narration_waveform_changed'):
        _join_locked_audio(plan, ['shot-1'], target)
    assert not target.exists() and original.read_bytes() == b'changed recording'


def test_graph_delivery_stage_requires_actual_human_checkpoints_without_redispatch(tmp_path, monkeypatch):
    import json
    from manimind import production_control
    from manimind.production_graph import snapshot
    from manimind.stages.package import run_delivery_stage

    plan = _build_hybrid_plan(tmp_path)
    Path(plan.source_bundle.paper_path).write_text('fixture source', encoding='utf-8')
    timing = Path(plan.runtime_layout.project_context_dir) / 'timing_manifest.json'
    timing.parent.mkdir(parents=True, exist_ok=True)
    timing.write_text(json.dumps({'tts_provider': 'vibevoice'}), encoding='utf-8')
    production_control.ensure_control(plan)
    before = snapshot(plan)
    for name in ('command', 'advance'):
        monkeypatch.setattr(production_control, name,
            lambda *_, **__: pytest.fail('a delivery stage must not redispatch the production Graph'))
    monkeypatch.setattr('manimind.post_produce.build_tts_adapter',
        lambda *_: pytest.fail('unapproved delivery must not generate a new recording'))

    with pytest.raises(RuntimeError, match='production_checkpoints_required'):
        run_delivery_stage(plan, 'delivery-session')
    after = snapshot(plan)
    assert after.values == before.values and after.config == before.config
    assert not list(Path(plan.runtime_layout.output_dir).rglob('*.wav'))
