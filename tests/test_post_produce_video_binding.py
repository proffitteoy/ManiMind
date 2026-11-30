"""Delivery selects the video already bound by its producer's quality receipt."""
import hashlib
import os
from pathlib import Path
import subprocess

import pytest

from manimind.artifact_store import write_output_key
from manimind import post_produce
from test_post_produce_segment_collection import _build_hybrid_plan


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
