"""后处理与交付打包。"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Any

from .artifact_store import has_output_key, output_path_for_key, review_input_bindings, write_output_key
from .models import ProjectPlan, TaskStatus
from .runtime_store import load_execution_task_snapshot, persist_task_update
from .task_board import update_execution_task_status
from .tts import TTSJob, build_tts_adapter


def _task_by_id(plan: ProjectPlan, task_id: str):
    for task in plan.execution_tasks:
        if task.id == task_id:
            return task
    raise KeyError(f"unknown_task:{task_id}")


def _persist_mutation(plan: ProjectPlan, session_id: str, result) -> None:
    persist_task_update(
        plan=plan,
        session_id=session_id,
        mutation={
            "success": result.success,
            "task_id": result.task_id,
            "from_status": result.from_status,
            "to_status": result.to_status,
            "reason": result.reason,
            "verification_nudge_needed": result.verification_nudge_needed,
        },
    )


def _log_finalize(session_id: str, step: str, message: str) -> None:
    raw = os.environ.get("MANIMIND_PROGRESS_LOG", "1").strip().lower()
    if raw in {"0", "false", "off", "no"}:
        return
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(
        f"[manimind][{stamp}][session={session_id}][finalize-{step}] {message}",
        file=sys.stderr,
        flush=True,
    )


def _collect_approved_records(plan: ProjectPlan) -> list[dict[str, Any]]:
    root = Path(plan.runtime_layout.output_dir) / "artifacts"
    if not root.exists():
        return []
    records: list[dict[str, Any]] = []
    for path in sorted(root.glob("*.json")):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            continue
        if not isinstance(payload, dict):
            continue
        output_key = payload.get("output_key")
        if isinstance(output_key, str) and output_key.endswith(".approved"):
            records.append(
                {
                    "output_key": output_key,
                    "record_path": str(path),
                    "artifact_files": payload.get("artifact_files", []),
                    "artifact_metadata": payload.get("artifact_metadata", {}),
                    "summary": payload.get("render_summary"),
                }
            )
    return records


def _load_script_outline(plan: ProjectPlan, session_id: str) -> list[dict[str, Any]]:
    script_key = f"{plan.project_id}.narration.script"
    script_path = output_path_for_key(plan, session_id, script_key)
    if not script_path.exists():
        return []
    try:
        payload = json.loads(script_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return []
    if not isinstance(payload, dict):
        return []
    outline = payload.get("script_outline")
    if not isinstance(outline, list):
        return []
    return [item for item in outline if isinstance(item, dict)]


def _load_planner_routes(plan: ProjectPlan, session_id: str) -> dict[str, str]:
    script_key = f"{plan.project_id}.storyboard.master"
    script_path = output_path_for_key(plan, session_id, script_key)
    if not script_path.is_file():
        script_path=output_path_for_key(plan,session_id,f'{plan.project_id}.narration.script')
    if not script_path.exists():
        return {}
    try:
        payload = json.loads(script_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}
    if not isinstance(payload, dict):
        return {}
    planner_brief = payload.get("planner_brief")
    if not isinstance(planner_brief, dict):
        return {}
    priorities = planner_brief.get("segment_priorities")
    if not isinstance(priorities, list):
        return {}

    routes: dict[str, str] = {}
    for item in priorities:
        if not isinstance(item, dict):
            continue
        segment_id = item.get("segment_id")
        worker_path = item.get("primary_worker_path")
        if not isinstance(segment_id, str) or not segment_id.strip():
            continue
        if not isinstance(worker_path, str):
            continue
        normalized = worker_path.strip().lower()
        if normalized in {"html", "manim", "svg"}:
            routes[segment_id.strip()] = normalized
    return routes


def _read_narration_script(plan: ProjectPlan, session_id: str) -> str:
    outline = _load_script_outline(plan, session_id)
    lines: list[str] = []
    for item in outline:
        narration = item.get("narration")
        if isinstance(narration, str) and narration.strip():
            lines.append(narration.strip())
    return "\n".join(lines)


def _resolve_ffmpeg_path() -> str | None:
    from shutil import which

    direct = which("ffmpeg")
    if direct:
        return direct
    configured = os.environ.get("MANIMIND_FFMPEG_PATH")
    if configured and Path(configured).exists():
        return configured
    candidates = [
        r"D:\ffmpeg\bin\ffmpeg.exe",
        str(
            Path.home()
            / "scoop"
            / "apps"
            / "ffmpeg"
            / "current"
            / "bin"
            / "ffmpeg.exe"
        ),
    ]
    for item in candidates:
        if Path(item).exists():
            return item
    return None


def _resolve_manim_path() -> str | None:
    from shutil import which

    direct = which("manim")
    if direct:
        return direct
    configured = os.environ.get("MANIMIND_MANIM_PATH")
    if configured and Path(configured).exists():
        return configured
    return None


def _extract_artifact_files(record: dict[str, Any] | None) -> list[str]:
    if not isinstance(record, dict):
        return []
    files = record.get("artifact_files")
    if not isinstance(files, list):
        return []
    return [item for item in files if isinstance(item, str) and item.strip()]


def _first_existing_file(
    paths: list[str],
    suffixes: tuple[str, ...],
) -> Path | None:
    lowered = tuple(item.lower() for item in suffixes)
    for item in paths:
        path = Path(item)
        if path.exists() and path.suffix.lower() in lowered:
            return path
    return None


def _approved_video(record: dict[str, Any] | None) -> Path | None:
    """Choose the producer's measured video; filesystem timestamps have no authority."""
    videos = [Path(item) for item in _extract_artifact_files(record)
              if Path(item).is_file() and Path(item).suffix.lower() == ".mp4"]
    expected = (record or {}).get('artifact_metadata', {}).get('visual_quality', {}).get('video_sha256')
    if expected:
        for video in videos:
            if hashlib.sha256(video.read_bytes()).hexdigest() == expected:
                return video
        raise ValueError('approved_video_binding_mismatch:' + str(record.get('output_key')))
    if len(videos) > 1:
        raise ValueError('approved_video_ambiguous:' + str(record.get('output_key')))
    return videos[0] if videos else None


def _extract_scene_class_name(scene_file: Path) -> str | None:
    try:
        code = scene_file.read_text(encoding="utf-8")
    except OSError:
        return None
    class_defs = re.findall(
        r"^\s*class\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(",
        code,
        flags=re.MULTILINE,
    )
    if not class_defs:
        return None
    return class_defs[0]


from .worker_adapters import _locate_rendered_video as _locate_manim_rendered_video


def _render_manim_segment_video(
    session_id: str,
    segment_id: str,
    artifact_files: list[str],
) -> str | None:
    scene_candidates = [
        Path(item)
        for item in artifact_files
        if isinstance(item, str) and item.lower().endswith(".py") and Path(item).exists()
    ]
    if not scene_candidates:
        return None

    scene_file = next(
        (path for path in scene_candidates if path.name == "scene.py"),
        scene_candidates[0],
    )
    output_path = scene_file.parent / "scene.mp4"
    if output_path.exists():
        return str(output_path)

    scene_class = _extract_scene_class_name(scene_file)
    if not scene_class:
        _log_finalize(session_id, "manim-render", f"segment={segment_id} missing_scene_class")
        return None

    manim_bin = _resolve_manim_path()
    if not manim_bin:
        _log_finalize(session_id, "manim-render", f"segment={segment_id} missing_manim_executable")
        return None

    quality = os.environ.get("MANIMIND_MANIM_FINALIZE_QUALITY", "ql").strip() or "ql"
    if not quality.startswith("-"):
        quality = f"-{quality}"
    media_dir = scene_file.parent / "media_finalize"
    media_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        manim_bin,
        quality,
        str(scene_file),
        scene_class,
        "--media_dir",
        str(media_dir),
    ]
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=300,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        _log_finalize(session_id, "manim-render", f"segment={segment_id} failed: {exc}")
        return None

    if result.returncode != 0:
        stderr = result.stderr.strip() or result.stdout.strip() or "unknown"
        _log_finalize(
            session_id,
            "manim-render",
            f"segment={segment_id} failed: {stderr[:500]}",
        )
        return None

    rendered_mp4 = _locate_manim_rendered_video(media_dir, scene_class)
    if not rendered_mp4:
        _log_finalize(session_id, "manim-render", f"segment={segment_id} no_output")
        return None
    shutil.copyfile(rendered_mp4, output_path)
    return str(output_path)


def _collect_segment_video_tracks(
    plan: ProjectPlan,
    approved_records: list[dict[str, Any]],
    *,
    session_id: str,
) -> dict[str, list[str]]:
    planner_routes = _load_planner_routes(plan, session_id)
    record_by_key: dict[str, dict[str, Any]] = {}
    for record in approved_records:
        output_key = record.get("output_key")
        if isinstance(output_key, str):
            record_by_key[output_key] = record

    tracks: dict[str, list[str]] = {
        "html": [],
        "manim": [],
        "svg": [],
        "ordered": [],
        "missing_segments": [],
    }

    for segment in plan.segments:
        planned_medium = planner_routes.get(segment.id)
        segment_videos: list[str] = []

        ordered_media = ["manim", "html", "svg"]
        if planned_medium in {"html", "manim", "svg"}:
            ordered_media = [planned_medium]

        for medium in ordered_media:
            if medium == "manim":
                manim_key = f"{plan.project_id}.manim.{segment.id}.approved"
                manim_files = _extract_artifact_files(record_by_key.get(manim_key))
                video = _approved_video(record_by_key.get(manim_key))
                if not video and manim_files:
                    rerendered = _render_manim_segment_video(session_id, segment.id, manim_files)
                    if rerendered:
                        video = Path(rerendered)
            elif medium == "html":
                html_key = f"{plan.project_id}.html.{segment.id}.approved"
                html_files = _extract_artifact_files(record_by_key.get(html_key))
                video = _approved_video(record_by_key.get(html_key))
                if not video and html_files:
                    rerendered = _render_html_segment_video(session_id, segment.id, html_files)
                    if rerendered:
                        video = Path(rerendered)
            else:
                svg_key = f"{plan.project_id}.svg.{segment.id}.approved"
                video = _approved_video(record_by_key.get(svg_key))

            if video:
                path = str(video)
                tracks[medium].append(path)
                segment_videos.append(path)
                break

        if not segment_videos:
            if planned_medium in {"html", "manim", "svg"}:
                tracks["missing_segments"].append(f"{segment.id}:{planned_medium}")
            else:
                tracks["missing_segments"].append(segment.id)
        tracks["ordered"].extend(segment_videos)

    if tracks["ordered"]:
        return tracks

    fallback: list[str] = []
    for record in approved_records:
        video = _approved_video(record)
        if video:
            fallback.append(str(video))
    tracks["ordered"] = fallback
    return tracks


def _collect_segment_videos(
    plan: ProjectPlan,
    approved_records: list[dict[str, Any]],
    *,
    session_id: str = "",
) -> list[str]:
    tracks = _collect_segment_video_tracks(
        plan,
        approved_records,
        session_id=session_id,
    )
    return tracks.get("ordered", [])


def _render_html_segment_video(
    session_id: str,
    segment_id: str,
    artifact_files: list[str],
) -> str | None:
    """从 HTML artifact 渲染 mp4，返回路径或 None。"""
    html_file = _first_existing_file(artifact_files, (".html",))
    html_dir = html_file.parent if html_file else None
    if not html_dir:
        return None

    from .worker_adapters import render_html_to_video, WorkerExecutionError

    output_path = html_dir / "scene.mp4"
    try:
        render_html_to_video(html_dir, output_path)
        return str(output_path)
    except (WorkerExecutionError, Exception) as exc:
        _log_finalize(session_id, "html-render", f"segment={segment_id} failed: {exc}")
        return None


def _format_srt_time(seconds: float) -> str:
    milliseconds = max(0, round(seconds * 1000))
    total_seconds, ms = divmod(milliseconds, 1000)
    minutes, secs = divmod(total_seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{ms:03d}"


def _subtitle_chunks(text: str, max_chars: int = 34) -> list[str]:
    """按标点和软边界分句，保留小数点及全部字幕内容。"""
    text = " ".join(text.split())
    sentences: list[str] = []
    start = 0
    for index, char in enumerate(text):
        if char not in "。！？；.!?;":
            continue
        if char == "." and index > 0 and index + 1 < len(text) and text[index - 1].isdigit() and text[index + 1].isdigit():
            continue
        sentences.append(text[start:index + 1])
        start = index + 1
    sentences.append(text[start:])
    chunks: list[str] = []
    for sentence in sentences:
        sentence = sentence.strip()
        while sentence:
            end = min(max_chars, len(sentence))
            if end < len(sentence):
                soft = max(sentence.rfind(mark, 0, end) for mark in "，、, ")
                if soft > max_chars // 2:
                    end = soft + 1
            chunks.append(sentence[:end].strip())
            sentence = sentence[end:].strip()
    return chunks


def _probe_video_duration(video_path: str) -> float:
    ffmpeg = _resolve_ffmpeg_path()
    if not ffmpeg:
        raise RuntimeError("subtitle_duration_probe_failed:ffmpeg_not_found")
    ffprobe = str(Path(ffmpeg).with_name(Path(ffmpeg).name.replace("ffmpeg", "ffprobe", 1)))
    try:
        result = subprocess.run(
            [ffprobe, "-v", "error", "-show_entries", "format=duration",
             "-of", "default=nw=1:nk=1", video_path],
            capture_output=True, text=True, timeout=30, check=False,
        )
        duration = float(result.stdout.strip()) if result.returncode == 0 else 0.0
    except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
        raise RuntimeError(f"subtitle_duration_probe_failed:{video_path}") from exc
    if not math.isfinite(duration) or duration <= 0:
        raise RuntimeError(f"subtitle_duration_probe_failed:{video_path}")
    return duration


def _write_subtitle_file(
    *,
    output_dir: Path,
    outline: list[dict[str, Any]],
    segment_durations: dict[str, float] | None = None,
    timeline: dict | None = None,
) -> str | None:
    entries: list[str] = []
    cursor = 0.0
    index = 1
    if timeline is not None:
        from .caption_track import caption_entries
        from .manuscript import markdown_text
        measured, _, _ = caption_entries({'script_outline':outline}, timeline)
        for row in measured:
            text = markdown_text(row['text']).replace('\r\n', ' ').replace('\n', ' ').replace('\r', ' ')
            entries.append(f"{index}\n{_format_srt_time(row['start_seconds'])} --> {_format_srt_time(row['end_seconds'])}\n{text}\n")
            index += 1
    for item in (outline if timeline is None else []):
        duration = (segment_durations.get(item.get("segment_id"))
                    if segment_durations is not None else item.get("estimated_seconds"))
        if (isinstance(duration, bool) or not isinstance(duration, (int, float))
                or not math.isfinite(duration) or duration <= 0):
            if segment_durations is not None:
                raise RuntimeError(f"subtitle_duration_missing:{item.get('segment_id')}")
            duration = 20
        narration = item.get("narration")
        chunks = _subtitle_chunks(narration) if isinstance(narration, str) else []
        total = sum(len(chunk) for chunk in chunks)
        local_cursor = cursor
        for chunk_index, chunk in enumerate(chunks):
            end = (cursor + duration if chunk_index == len(chunks) - 1
                   else local_cursor + duration * len(chunk) / total)
            entries.append(f"{index}\n{_format_srt_time(local_cursor)} --> {_format_srt_time(end)}\n{chunk}\n")
            local_cursor = end
            index += 1
        cursor += duration

    if not entries:
        return None

    subtitle_dir = output_dir / "subtitles"
    subtitle_dir.mkdir(parents=True, exist_ok=True)
    subtitle_path = subtitle_dir / "narration.srt"
    subtitle_path.write_text("\n".join(entries), encoding="utf-8")
    return str(subtitle_path)


def _is_real_wav(path: str | None) -> bool:
    if not path:
        return False
    target = Path(path)
    if not target.exists() or target.suffix.lower() != ".wav":
        return False
    try:
        header = target.read_bytes()[:4]
    except OSError:
        return False
    return header == b"RIFF"




def transition_plan(plan, rows=None, *, shots=None, authority='planner') -> dict:
    """Validate optional visual edits against the unchanged WAV and measured pauses."""
    from .artifact_store import read_project_output
    from .audio_timeline import measured_audio_words, narration_identity
    from .execution_control import digest
    saved = read_project_output(plan, 'visual.transitions') if rows is None else None
    if rows is None:
        if not saved or not saved.get('transitions'):
            return {}
        rows = saved['transitions']
    if not isinstance(rows, list):
        raise ValueError('transition_list_required')
    timing=json.loads((Path(plan.runtime_layout.project_context_dir)/'timing_manifest.json').read_text(encoding='utf-8'))
    script=read_project_output(plan, 'narration.script')
    shots=read_project_output(plan, 'storyboard.master').get('shots', []) if shots is None else shots
    inputs={'waveform':timing['complete_audio_sha256'], 'narration':narration_identity(script),
            'asr':timing.get('audio_quality',{}).get('complete_take_review',{}).get('report_sha256'),
            'shots':digest([(s['shot_id'],s['start_sample'],s['end_sample']) for s in shots])}
    if saved and saved.get('inputs') != inputs:
        raise ValueError('transition_inputs_changed')
    words=measured_audio_words(plan) if rows else []
    pauses=[(a['end_sample'],b['start_sample']) for a,b in zip(words,words[1:]) if b['start_sample']>a['end_sample']]
    starts={s['shot_id']:s['start_sample'] for s in shots}
    previous=0
    for row in rows:
        if (not isinstance(row,dict) or set(row)!={'start_sample','end_sample','next_shot_id','style','reason'}
                or type(row['start_sample']) is not int or type(row['end_sample']) is not int
                or not previous<=row['start_sample']<row['end_sample']
                or starts.get(row['next_shot_id'])!=row['end_sample'] or row['style']!='paper_cut'
                or not isinstance(row['reason'],str) or not row['reason'].strip()
                or not any(a<=row['start_sample']<row['end_sample']<=b for a,b in pauses)):
            raise ValueError('transition_requires_measured_pause_before_next_shot')
        previous=row['end_sample']
    return {'inputs':inputs,'transitions':rows,'authority':saved.get('authority',authority) if saved else authority,
            'writer':'production_control / Graph storyboard commit',
            'consumers':['review and delivery video composition'],
            'lifecycle':'this unchanged narration, recording, ASR and shot sample ranges',
            'invalidation':'changed input binding; edits never shift or extend audio, captions or shots'}


def _apply_transitions(plan, source: Path, output: Path) -> Path:
    from .execution_control import run_ffmpeg
    edit=transition_plan(plan)
    if not edit:
        return source
    import wave
    timing=json.loads((Path(plan.runtime_layout.project_context_dir)/'timing_manifest.json').read_text(encoding='utf-8'))
    with wave.open(timing['complete_audio_path'],'rb') as audio: rate=audio.getframerate()
    color=json.loads((Path(__file__).resolve().parents[2]/'configs/visual-style.json').read_text(encoding='utf-8'))['colors']['paper']
    filters=[]
    for row in edit['transitions']:
        a,b=row['start_sample']/rate,row['end_sample']/rate
        # Fade out and hold paper until the existing next-shot boundary. Never
        # fade the outgoing image back in or use a duration-shortening xfade.
        filters.append(f"fade=t=out:st={a:.9f}:d={min(.3,(b-a)/2):.9f}:color=0x{color.lstrip('#')}:enable='gte(t,{a:.9f})*lt(t,{b:.9f})'")
    result=run_ffmpeg([_resolve_ffmpeg_path(),'-y','-i',str(source),'-vf',','.join(filters),
        '-an','-c:v','libx264','-crf','18','-preset','fast','-pix_fmt','yuv420p','-movflags','+faststart',str(output)],
        log_path=output.with_suffix('.log'), task='final.transitions', label='实测停顿转场',
        duration=_probe_video_duration(str(source)), stop_path=Path(plan.runtime_layout.project_context_dir)/'stop-requested')
    if result.returncode or not output.is_file():
        raise RuntimeError('transition_render_failed:'+str(output))
    if abs(_probe_video_duration(str(source))-_probe_video_duration(str(output)))>1/30:
        raise ValueError('transition_changed_video_duration')
    return output


def _build_final_video(
    *,
    plan: ProjectPlan,
    session_id: str,
    output_dir: Path,
    approved_records: list[dict[str, Any]],
    tts_output: str | None,
) -> tuple[str | None, str | None]:
    from .execution_control import run_ffmpeg
    ffmpeg = _resolve_ffmpeg_path()
    if not ffmpeg:
        return None, "ffmpeg_not_found"

    tracks = _collect_segment_video_tracks(
        plan,
        approved_records,
        session_id=session_id,
    )
    missing_segments = tracks.get("missing_segments", [])
    if missing_segments:
        return None, f"missing_segment_videos:{','.join(missing_segments)}"
    segment_videos = tracks.get("ordered", [])
    if not segment_videos:
        return None, "no_segment_mp4_found"

    video_dir = output_dir / "video"
    video_dir.mkdir(parents=True, exist_ok=True)
    # HTML and Manim can have different frame rates/time bases. Normalize the
    # actual clips before concat; stream-copy alone can change segment lengths.
    normalized: dict[str, str] = {}
    durations = {}
    profile = json.loads((Path(__file__).resolve().parents[2]/'configs/visual-style.json').read_text(encoding='utf-8'))
    timing_path = Path(plan.runtime_layout.project_context_dir)/'timing_manifest.json'
    timing_record = json.loads(timing_path.read_text(encoding='utf-8-sig')) if timing_path.is_file() else {}
    timing = timing_record.get('segments', {})
    from .artifact_store import read_project_output
    shots={row['shot_id']:row for row in read_project_output(plan,'storyboard.master').get('shots',[])}
    rate=None
    if shots and timing_record.get('complete_audio_path'):
        import wave
        with wave.open(timing_record['complete_audio_path'],'rb') as audio:rate=audio.getframerate()
    for index, source in enumerate(segment_videos):
        target = video_dir/f'normalized-{index:03d}.mp4'
        filters = f"scale={profile['canvas']['width']}:{profile['canvas']['height']}:force_original_aspect_ratio=decrease,pad={profile['canvas']['width']}:{profile['canvas']['height']}:(ow-iw)/2:(oh-ih)/2:color=0x{profile['colors']['paper'].lstrip('#')},fps=30"
        segment_id = plan.segments[index].id
        duration = None
        if rate and segment_id in shots:
            shot=shots[segment_id]
            first_frame=round(shot['start_sample']*30/rate)
            last_frame=round(shot['end_sample']*30/rate)
            frames=last_frame-first_frame
            duration=frames/30
            actual=_probe_video_duration(source)
            if frames<=0 or actual<=0 or abs(actual-(shot['end_sample']-shot['start_sample'])/rate)>1:
                return None,f'segment_timing_mismatch:{segment_id}:{actual}:{duration}'
            # Quantize absolute boundaries once. Per-clip rounding accumulates
            # drift and makes later shots miss their locked audio/subtitle times.
            filters+=f",tpad=stop_mode=clone:stop_duration={max(0,duration-actual)+1/30:.9f},trim=end_frame={frames},setpts=PTS-STARTPTS"
        elif segment_id in timing:
            duration = float(timing[segment_id]['duration_seconds'])
            actual = _probe_video_duration(source)
            if not math.isfinite(duration) or duration <= 0 or actual <= 0 or abs(actual-duration)>1.0:
                return None, f'segment_timing_mismatch:{segment_id}:{actual}:{duration}'
            # Individual Manim plays round to frames; avoid accumulating that
            # drift at every chapter boundary. Keep audio and earlier cues intact.
            filters += f",tpad=stop_mode=clone:stop_duration={max(0.0,duration-actual):.6f},trim=duration={duration:.6f},setpts=PTS-STARTPTS"
        process = run_ffmpeg([ffmpeg, '-y', '-i', source, '-an', '-vf',
            filters,
            '-c:v', 'libx264', '-preset', 'fast', '-crf', '20', '-pix_fmt', 'yuv420p',
            '-video_track_timescale', '90000', str(target)], task='final.normalize.'+segment_id,
            label='统一片段规格 · '+segment_id, duration=duration,
            log_path=target.with_suffix('.log'), timeout=600,
            stop_path=Path(plan.runtime_layout.project_context_dir)/'stop-requested')
        if process.returncode != 0:
            return None, f'ffmpeg_normalization_failed:{process.stderr[-800:]}'
        normalized[source] = str(target)
        durations[str(target)] = duration
    segment_videos = [normalized[source] for source in segment_videos]
    for medium in ('html','manim','svg'):
        tracks[medium] = [normalized[source] for source in tracks[medium]]

    def _concat_videos(clip_paths: list[str], output_file: Path, list_name: str) -> str | None:
        if not clip_paths:
            return None
        concat_file = video_dir / list_name
        concat_file.write_text(
            "\n".join(
                "file '{}'".format(item.replace("\\", "/"))
                for item in clip_paths
            ),
            encoding="utf-8",
        )
        merge_cmd = [
            ffmpeg,
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(concat_file),
            "-c",
            "copy",
            str(output_file),
        ]
        duration = sum(durations[p] for p in clip_paths) if all(durations[p] for p in clip_paths) else None
        merge_proc = run_ffmpeg(merge_cmd, task='final.concat.'+list_name, label='拼接画面 · '+list_name,
            duration=duration, log_path=output_file.with_suffix('.log'),
            stop_path=Path(plan.runtime_layout.project_context_dir)/'stop-requested')
        if merge_proc.returncode == 0:
            return None
        # copy codec 合并失败时回退到重编码，保证可以出片
        merge_cmd = [
            ffmpeg,
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(concat_file),
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            str(output_file),
        ]
        merge_proc = run_ffmpeg(merge_cmd, task='final.concat.'+list_name, label='重新编码拼接 · '+list_name,
            duration=duration, log_path=output_file.with_suffix('.log'),
            stop_path=Path(plan.runtime_layout.project_context_dir)/'stop-requested')
        if merge_proc.returncode == 0:
            return None
        return merge_proc.stderr.strip() or merge_proc.stdout.strip() or "unknown"

    if tracks["html"]:
        html_error = _concat_videos(
            tracks["html"],
            video_dir / "html-segments-merged.mp4",
            "concat-html.txt",
        )
        if html_error:
            _log_finalize(session_id, "video", f"html-track-merge failed: {html_error[:200]}")

    if tracks["manim"]:
        manim_error = _concat_videos(
            tracks["manim"],
            video_dir / "manim-segments-merged.mp4",
            "concat-manim.txt",
        )
        if manim_error:
            _log_finalize(session_id, "video", f"manim-track-merge failed: {manim_error[:200]}")

    merged_video = video_dir / "segments-merged.mp4"
    merge_error = _concat_videos(segment_videos, merged_video, "concat-all.txt")
    if merge_error:
        return None, f"ffmpeg_merge_failed:{merge_error}"

    merged_video = _apply_transitions(plan, merged_video, video_dir/'segments-with-transitions.mp4')

    if _is_real_wav(tts_output):
        final_video = video_dir / "final-with-audio.mp4"
        mux_cmd = [
            ffmpeg,
            "-y",
            "-i",
            str(merged_video),
            "-i",
            str(tts_output),
            "-c:v",
            "copy",
            "-c:a",
            "aac",
            "-shortest",
            str(final_video),
        ]
        duration = sum(durations[p] for p in segment_videos) if all(durations[p] for p in segment_videos) else None
        mux_proc = run_ffmpeg(mux_cmd, task='final.mux', label='音画封装', duration=duration,
            log_path=final_video.with_suffix('.log'), stop_path=Path(plan.runtime_layout.project_context_dir)/'stop-requested')
        if mux_proc.returncode == 0:
            return str(final_video), None
        return str(merged_video), (
            "ffmpeg_audio_mux_failed:"
            + (mux_proc.stderr.strip() or mux_proc.stdout.strip() or "unknown")
        )

    return str(merged_video), None


def _join_locked_audio(plan, targets: list[str], output: Path) -> str:
    import wave
    timing = json.loads((Path(plan.runtime_layout.project_context_dir)/'timing_manifest.json').read_text(encoding='utf-8'))
    from .artifact_store import read_project_output
    board=read_project_output(plan,'storyboard.master')
    master=Path(timing.get('complete_audio_path',''))
    if board.get('shots'):
        if hashlib.sha256(master.read_bytes()).hexdigest()!=timing['complete_audio_sha256']:
            raise ValueError('complete_narration_waveform_changed')
        from .production_assets import shot_view
        shot_view(plan,board['shots'],require_complete=True)
        chosen=[r for r in board['shots'] if r['shot_id'] in targets]
        if len(chosen)!=len(set(targets)):
            raise ValueError('unknown_shot_audio_target')
        with wave.open(str(master),'rb') as source:
            params=source.getparams()
            if (chosen[0]['start_sample']==0 and chosen[-1]['end_sample']==params.nframes
                    and all(a['end_sample']==b['start_sample'] for a,b in zip(chosen,chosen[1:]))):
                return str(master)
            if output.resolve()==master.resolve():raise ValueError('audio_would_overwrite_master')
            output.parent.mkdir(parents=True,exist_ok=True)
            with wave.open(str(output),'wb') as joined:
                joined.setparams(params)
                for row in chosen:
                    source.setpos(row['start_sample'])
                    joined.writeframes(source.readframes(row['end_sample']-row['start_sample']))
        return str(output)
    if timing.get('synthesis_scope') == 'complete_narration' and set(targets)==set(timing['segments']):
        if hashlib.sha256(master.read_bytes()).hexdigest()!=timing.get('complete_audio_sha256'):
            raise ValueError('complete_narration_waveform_changed')
        return str(master)
    paths = [Path(timing['segments'][sid]['audio_path']) for sid in targets if sid in timing['segments']]
    if not paths:
        raise RuntimeError('locked_audio_missing')
    if len(paths)==1:
        return str(paths[0])
    if output.resolve() in {p.resolve() for p in paths}:
        raise RuntimeError('joined_audio_would_overwrite_source')
    output.parent.mkdir(parents=True,exist_ok=True)
    expected = None
    with wave.open(str(output),'wb') as joined:
        for path in paths:
            with wave.open(str(path),'rb') as source:
                current = (source.getnchannels(),source.getsampwidth(),source.getframerate())
                if expected is None:
                    expected = current
                    joined.setnchannels(current[0]); joined.setsampwidth(current[1]); joined.setframerate(current[2])
                if current != expected:
                    raise RuntimeError('locked_audio_formats_differ')
                joined.writeframes(source.readframes(source.getnframes()))
    return str(output)


def export_batch_preview(plan, session_id: str, targets: list[str]) -> dict:
    from .execution_control import digest
    from .audio_timeline import validate_timeline
    from .production_quality import require_media_quality
    script = json.loads(output_path_for_key(plan,session_id,f'{plan.project_id}.narration.script').read_text(encoding='utf-8'))
    timeline = validate_timeline(plan,script,require_confirmed=False,allow_partial=True)
    evidence = json.loads(output_path_for_key(plan,session_id,f'{plan.project_id}.review.evidence').read_text(encoding='utf-8'))
    require_media_quality([e for e in evidence['render_evidence'] if e['segment_id'] in targets])
    output = Path(plan.runtime_layout.output_dir)/'rough-cuts'/digest(targets)[:16]
    audio = _join_locked_audio(plan,targets,output/'narration.wav')
    subset = replace(plan,segments=[s for s in plan.segments if s.id in targets])
    video, error = _build_final_video(plan=subset,session_id=session_id,output_dir=output,
        approved_records=_collect_approved_records(plan),tts_output=audio)
    if error or video is None:
        raise RuntimeError(error or 'batch_preview_missing')
    # A preview does not invent subtitle times when written sentence mapping
    # is incomplete. The full recording is still available for listening.
    subtitles=None
    from .artifact_store import read_project_output
    if not read_project_output(plan,'storyboard.master').get('shots'):
        try:
            validate_timeline(plan,script)
        except (ValueError,OSError):
            pass
        else:
            subtitles=_write_subtitle_file(output_dir=output,
                outline=[r for r in script['script_outline'] if r['segment_id'] in targets],
                segment_durations={sid:timeline['segments'][sid]['duration_seconds'] for sid in targets},timeline=timeline)
    return {'video':video,'subtitles':subtitles,'segments':targets,'human_review':'pending'}


def export_review_video(plan: ProjectPlan, session_id: str) -> dict[str, Any]:
    """Produce a playable review cut after AI gates, without human approval."""
    from .review_workflow import require_current_review_draft
    from .bootstrap import sanitize_identifier
    draft = require_current_review_draft(plan, session_id)
    output = Path(plan.runtime_layout.output_dir)/'review-cut'/sanitize_identifier(session_id)
    output.mkdir(parents=True, exist_ok=True)
    json.loads((Path(plan.runtime_layout.project_context_dir)/'timing_manifest.json').read_text(encoding='utf-8'))
    narration=_join_locked_audio(plan,[s.id for s in plan.segments],output/'narration.wav')
    records = _collect_approved_records(plan)
    video, error = _build_final_video(plan=plan,session_id=session_id,output_dir=output,
                                      approved_records=records,tts_output=str(narration))
    if error or video is None:
        raise RuntimeError(error or 'review_video_missing')
    from .caption_track import current_caption_track, overlay_captions
    captions = current_caption_track(plan)
    if captions:
        video = overlay_captions(video,captions,output/'review-with-captions.mp4')
    from .execution_control import progress_operation, progress_event
    with progress_operation('final.output-check', '检查成片输出', object_id='review.video', object_label='成片审阅文件'):
        if not Path(video).is_file() or _probe_video_duration(video) <= 0:
            raise RuntimeError('review_video_invalid')
    from .caption_track import caption_timeline
    script=json.loads(output_path_for_key(plan,session_id,f'{plan.project_id}.narration.script').read_text(encoding='utf-8'))
    subtitles=None
    try:
        timeline=caption_timeline(plan,script)
    except (ValueError,OSError):
        pass
    else:
        subtitles=_write_subtitle_file(output_dir=output,outline=script['script_outline'],
            segment_durations={sid:r['duration_seconds'] for sid,r in timeline['segments'].items()},timeline=timeline)
    result = {'status':'review_video','human_review':'pending','video':video,'subtitles':subtitles,
              'caption_track':captions,
              'input_bindings':draft['input_bindings'],'task_advancement':False}
    (output/'review-video.json').write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
    progress_event('artifact', 'final.review', '成片已提交，等待观看确认', state='completed', ready=True,
                   object_id='review.video', object_label='成片审阅文件', part='final')
    return result


def _file_sha256(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream,'sha256').hexdigest()


def _archive_delivery(plan, session_id, *, manifest_path, final_video, subtitle_file, audio_path):
    """Publish an immutable finished-product snapshot; partial copies remain resumable."""
    from .artifact_store import write_json
    from .bootstrap import sanitize_identifier
    from .execution_control import digest
    output=Path(plan.runtime_layout.output_dir).resolve()
    project=Path(plan.runtime_layout.project_context_dir).resolve()
    root=(output.parent/'archives'/sanitize_identifier(plan.project_id)).resolve()
    if not root.is_relative_to(output.parent):
        raise RuntimeError('delivery_archive_path_outside_outputs')
    sources={}
    for name,value in {'delivery/final.mp4':final_video,'delivery/captions.srt':subtitle_file,
                       'delivery/narration.wav':audio_path,'delivery/asset-manifest.json':manifest_path}.items():
        if not value or not Path(value).is_file():
            raise RuntimeError('delivery_archive_missing:'+name)
        sources[name]=Path(value).resolve()
    for kind in ('narration.script','storyboard.master','review.report'):
        path=output_path_for_key(plan,session_id,f'{plan.project_id}.{kind}')
        if not path.is_file():raise RuntimeError('delivery_archive_missing:'+kind)
    for path in sorted((project/'artifacts').glob('*.json')):
        sources['project/artifacts/'+path.name]=path
    for name in ('timing_manifest.json','audio-timeline.json','spoken-narration.json',
                 'narration-prosody.json','humanizer-evidence.json'):
        path=project/name
        if path.is_file():sources['project/'+name]=path
    timing=json.loads((project/'timing_manifest.json').read_text(encoding='utf-8')) if (project/'timing_manifest.json').is_file() else {}
    audio_report=timing.get('audio_quality',{}).get('complete_take_review',{}).get('report_path')
    if audio_report:sources['project/audio-analysis.json']=Path(audio_report).resolve()
    manifest=json.loads(Path(manifest_path).read_text(encoding='utf-8'))
    suffixes={'.py','.html','.svg','.json','.png','.mp4','.mov','.wav','.srt','.css','.js','.ttf','.woff','.woff2'}
    for record in manifest.get('approved_records',[]):
        for name in record.get('artifact_files',[]):
            path=Path(name).resolve()
            if path.suffix.lower() not in suffixes:continue
            if not path.is_relative_to(output):
                raise RuntimeError('delivery_archive_asset_outside_outputs:'+str(path))
            sources['shots/'+path.relative_to(output).as_posix()]=path
    caption=output/'subtitles/caption-track.json'
    if caption.is_file():
        sources['captions/caption-track.json']=caption
        for name in json.loads(caption.read_text(encoding='utf-8')).get('files',{}):
            path=Path(name).resolve()
            if path.suffix.lower() not in suffixes:continue
            if not path.is_relative_to(output):raise RuntimeError('delivery_archive_caption_outside_outputs')
            sources['captions/'+path.relative_to(output).as_posix()]=path
    for index,name in enumerate(plan.source_bundle.source_paths()):
        path=Path(name).resolve()
        if path.suffix.lower() in {'.pdf','.md','.txt','.tex','.json','.csv','.tsv'}:
            sources[f'sources/{index:03d}-'+path.name]=path
    repo=Path(__file__).resolve().parents[2]
    implementation=[*sorted((repo/'src/manimind').rglob('*.py')),*sorted((repo/'src/manimind/contracts').glob('*.json')),
                    *sorted((repo/'resources/skills').rglob('*')),*sorted((repo/'resources/prompts').rglob('*.md')),
                    *sorted((repo/'scripts').glob('*.py')),*sorted((repo/'scripts').glob('*.js')),*sorted((repo/'scripts').glob('*.ps1')),
                    repo/'pyproject.toml',repo/'configs/visual-style.json']
    code={path.relative_to(repo).as_posix():_file_sha256(path) for path in implementation if path.is_file()}
    try:
        revision=subprocess.run(['git','-C',str(repo),'rev-parse','HEAD'],capture_output=True,text=True,timeout=5,check=True).stdout.strip()
    except (OSError,subprocess.SubprocessError):
        revision=None  # Actual file hashes remain authoritative for an installed/dirty checkout.
    context=plan.production_context or {}
    generated={'project/decisions.json':{'approvals':context.get('approvals',[]),'versions':context.get('versions',{})},
        'project/configuration.json':{'project_id':plan.project_id,'title':plan.title,
            'math_language':plan.speech_policy.get('math_language'),
            'scope':'allowlisted project settings; no environment or provider credentials'},
        'implementation.json':{'git_revision':revision,'files':code,'source_tree_sha256':digest(code),
            'scope':'actual production implementation fingerprints; git revision alone may not describe dirty files'}}
    data={name:json.dumps(value,ensure_ascii=False,indent=2).encode('utf-8') for name,value in generated.items()}
    inventory=[]
    for name,path in sorted(sources.items()):
        if not path.is_file():raise RuntimeError('delivery_archive_missing:'+str(path))
        inventory.append({'path':name,'sha256':_file_sha256(path),'bytes':path.stat().st_size})
    inventory.extend({'path':name,'sha256':hashlib.sha256(raw).hexdigest(),'bytes':len(raw)} for name,raw in sorted(data.items()))
    scope='finished product and production evidence; not a portable execution checkpoint'
    identity=digest({'project_id':plan.project_id,'files':inventory,'scope':scope})
    record={'version':1,'archive_id':identity,'project_id':plan.project_id,'scope':scope,'files':inventory}
    target=root/identity
    pending=root/('.'+identity+'.pending')
    from .execution_control import progress_event
    progress_event('operation', 'delivery.copy', '复制交付清单', state='started', part='delivery',
        object_id='delivery.archive', object_label='正式交付包', completed=0, total=len(inventory), unit='文件')
    if target.exists():
        try:
            intact=(json.loads((target/'manifest.json').read_text(encoding='utf-8'))==record
                and all((target/row['path']).resolve().is_relative_to(target.resolve())
                        and (target/row['path']).is_file() and _file_sha256(target/row['path'])==row['sha256']
                        and (target/row['path']).stat().st_size==row['bytes'] for row in inventory))
        except (OSError,ValueError):
            intact=False
        if not intact:
            raise RuntimeError('delivery_archive_changed:'+str(target))
    else:
        pending.mkdir(parents=True,exist_ok=True)
        for index, row in enumerate(inventory):
            destination=pending/row['path']
            if not destination.resolve().is_relative_to(pending.resolve()):
                raise RuntimeError('delivery_archive_path_outside_staging')
            destination.parent.mkdir(parents=True,exist_ok=True)
            if not destination.is_file() or _file_sha256(destination)!=row['sha256']:
                if row['path'] in sources:shutil.copyfile(sources[row['path']],destination)
                else:destination.write_bytes(data[row['path']])
            progress_event('operation', 'delivery.copy', '复制交付清单', part='delivery',
                object_id='delivery.archive', completed=index+1, total=len(inventory), unit='文件', detail=row['path'])
            if (_file_sha256(destination)!=row['sha256'] or destination.stat().st_size!=row['bytes'] or
                    row['path'] in sources and _file_sha256(sources[row['path']])!=row['sha256']):
                raise RuntimeError('delivery_archive_source_changed:'+row['path'])
            progress_event('operation', 'delivery.verify', '校验交付清单', part='delivery',
                object_id='delivery.archive', completed=index+1, total=len(inventory), unit='文件', detail=row['path'])
        write_json(pending/'manifest.json',record)
        os.rename(pending,target)
    progress_event('operation', 'delivery.copy', '复制交付清单', state='completed', part='delivery',
        object_id='delivery.archive', completed=len(inventory), total=len(inventory), unit='文件')
    progress_event('operation', 'delivery.verify', '校验交付清单', state='completed', part='delivery',
        object_id='delivery.archive', completed=len(inventory), total=len(inventory), unit='文件')
    reference={'archive_id':identity,'path':str(target),'manifest':str(target/'manifest.json'),
               'manifest_sha256':_file_sha256(target/'manifest.json')}
    write_json(output/'artifacts'/(plan.project_id+'.delivery.archive.json'),reference)
    progress_event('artifact', 'delivery.commit', '归档已提交', state='completed', part='delivery', ready=True,
        object_id='delivery.archive', object_label='正式交付包', version=identity)
    return reference


def _finalize_delivery(
    plan: ProjectPlan,
    session_id: str,
    *,
    tts_provider: str = "powershell_sapi",
) -> dict[str, Any]:
    """在审核通过后执行 post_produce 与 package。"""
    from .production_control import require_delivery_approval
    from .production_graph import database_path
    managed=database_path(plan).exists()
    if managed:
        require_delivery_approval(plan)
        from .caption_track import current_caption_track
        current_caption_track(plan,required=True)
        from .caption_track import caption_timeline
        script=json.loads(output_path_for_key(plan,session_id,f'{plan.project_id}.narration.script').read_text(encoding='utf-8'))
        caption_timeline(plan,script)
        from .artifact_store import read_project_output
        shots=read_project_output(plan,'storyboard.master').get('shots',[])
        if shots:
            import wave
            timing=json.loads((Path(plan.runtime_layout.project_context_dir)/'timing_manifest.json').read_text(encoding='utf-8'))
            with wave.open(timing['complete_audio_path'],'rb') as audio:count=audio.getnframes()
            if (shots[0]['start_sample']!=0 or shots[-1]['end_sample']!=count
                    or any(a['end_sample']!=b['start_sample'] for a,b in zip(shots,shots[1:]))):
                raise ValueError('delivery_shot_audio_coverage_incomplete')
    _log_finalize(
        session_id,
        "start",
        f"project={plan.project_id} tts_provider={tts_provider}",
    )
    load_execution_task_snapshot(plan)
    review_task = _task_by_id(plan, "review.outputs")
    if review_task.status != TaskStatus.COMPLETED:
        _log_finalize(session_id, "start", "blocked: review_not_completed")
        raise RuntimeError("review_not_completed")

    report_path = output_path_for_key(plan, session_id, f"{plan.project_id}.review.report")
    if not report_path.is_file():
        raise RuntimeError("review_report_required:rerun_review")
    report = json.loads(report_path.read_text(encoding="utf-8"))
    review_session = report.get("review_session_id")
    if (report.get("decision") != "approved" or report.get("check_result") != "pass"
            or not isinstance(review_session, str) or not report.get("input_bindings")):
        raise RuntimeError("review_binding_required:rerun_review")
    if report["input_bindings"] != review_input_bindings(plan, review_session):
        raise RuntimeError("review_inputs_changed:rerun_review")

    post_task = _task_by_id(plan, "post_produce.outputs")
    if post_task.status != TaskStatus.COMPLETED:
        _log_finalize(session_id, "post", "mark post_produce.outputs in_progress")
        post_result = update_execution_task_status(
            plan=plan,
            task_id=post_task.id,
            new_status=TaskStatus.IN_PROGRESS,
            actor_role="lead",
        )
        _persist_mutation(plan, session_id, post_result)
        if not post_result.success:
            raise RuntimeError(f"post_produce_start_failed:{post_result.reason}")

    from .production_quality import require_current_production
    require_current_production(plan,session_id)
    approved_records = _collect_approved_records(plan)
    script_outline = _load_script_outline(plan, session_id)
    narration_text = _read_narration_script(plan, session_id)
    _log_finalize(
        session_id,
        "collect",
        (
            "approved_records="
            f"{len(approved_records)} script_segments={len(script_outline)} "
            f"narration_chars={len(narration_text)}"
        ),
    )
    subtitle_path = None
    tts_output: str | None = None
    tts_error: str | None = None

    # 优先从 timing_manifest 读取已有的 TTS 音频（TTS 已前移到 run_to_review）
    timing_manifest_path = Path(plan.runtime_layout.project_context_dir) / "timing_manifest.json"
    managed = database_path(plan).exists()
    if managed:
        tts_output = _join_locked_audio(plan,[s.id for s in plan.segments],Path(plan.runtime_layout.output_dir)/'audio/locked-master/narration.wav')
    elif timing_manifest_path.exists():
        try:
            timing_data = json.loads(timing_manifest_path.read_text(encoding="utf-8"))
            audio_files = [
                seg["audio_path"]
                for seg in timing_data.get("segments", {}).values()
                if isinstance(seg.get("audio_path"), str) and Path(seg["audio_path"]).exists()
            ]
            if audio_files:
                # 拼接所有 segment 音频为一个完整音频
                ffmpeg = _resolve_ffmpeg_path()
                if ffmpeg and len(audio_files) > 1:
                    audio_dir = Path(plan.runtime_layout.output_dir) / "audio"
                    audio_dir.mkdir(parents=True, exist_ok=True)
                    concat_audio = audio_dir / "narration-concat.txt"
                    concat_audio.write_text(
                        "\n".join(f"file '{p.replace(chr(92), '/')}'" for p in audio_files),
                        encoding="utf-8",
                    )
                    merged_audio = audio_dir / "narration.wav"
                    subprocess.run(
                        [ffmpeg, "-y", "-f", "concat", "-safe", "0", "-i", str(concat_audio), "-c", "copy", str(merged_audio)],
                        capture_output=True, text=True,
                    )
                    if merged_audio.exists():
                        tts_output = str(merged_audio)
                elif audio_files:
                    tts_output = audio_files[0]
                _log_finalize(session_id, "tts", f"using timing_manifest audio: {tts_output}")
        except (json.JSONDecodeError, KeyError) as exc:
            _log_finalize(session_id, "tts", f"timing_manifest read failed: {exc}")

    # 降级：如果 timing_manifest 不存在或无音频，走原有 TTS 合成
    if not tts_output and narration_text.strip():
        audio_dir = Path(plan.runtime_layout.output_dir) / "audio"
        audio_dir.mkdir(parents=True, exist_ok=True)
        target_audio = audio_dir / "narration.wav"
        try:
            _log_finalize(session_id, "tts", "synthesize narration start")
            adapter = build_tts_adapter(tts_provider)
            tts_output = adapter.synthesize(
                TTSJob(
                    project_id=plan.project_id,
                    script_text=narration_text,
                    output_path=str(target_audio),
                    voice="neutral",
                    language="zh-CN",
                )
            )
            _log_finalize(
                session_id,
                "tts",
                f"synthesize done output={tts_output}",
            )
        except Exception as exc:
            tts_error = str(exc)
            if tts_provider.strip().lower() in {"remote_speech", "elevenlabs", "pocket_tts"}:
                label = "pocket_tts_failed" if tts_provider.strip().lower() == "pocket_tts" else "remote_tts_failed"
                raise RuntimeError(f"{label}:{type(exc).__name__}") from exc
            _log_finalize(
                session_id,
                "tts",
                f"synthesize failed error={tts_error}",
            )

    _log_finalize(session_id, "video", "building final video")
    prior_path=output_path_for_key(plan,session_id,f'{plan.project_id}.asset.manifest')
    try:
        prior=json.loads(prior_path.read_text(encoding='utf-8')) if prior_path.is_file() else {}
    except (OSError,ValueError):
        prior={}
    reusable=(prior.get('delivery_input_bindings')==report['input_bindings'] and isinstance(prior.get('delivery_bindings'),dict)
              and all(prior.get(key) and prior[key] in prior['delivery_bindings'] for key in ('final_video','subtitle_file','tts_output'))
              and all(Path(name).is_file() and _file_sha256(name)==sha for name,sha in prior['delivery_bindings'].items()))
    if reusable:
        final_video,final_video_error=prior['final_video'],None
    else:
        final_video, final_video_error = _build_final_video(
            plan=plan, session_id=session_id, output_dir=Path(plan.runtime_layout.output_dir),
            approved_records=approved_records, tts_output=tts_output)
    if final_video and not final_video_error and managed and not reusable:
        from .caption_track import current_caption_track, overlay_captions
        final_video = overlay_captions(final_video,current_caption_track(plan,required=True),
                                      Path(plan.runtime_layout.output_dir)/'final-with-captions.mp4')
    segment_durations: dict[str, float] = {}
    subtitle_timing = (json.loads(timing_manifest_path.read_text(encoding='utf-8-sig')).get('segments', {})
                       if timing_manifest_path.is_file() else {})
    if final_video and not final_video_error:
        for segment in plan.segments:
            keys = {f"{plan.project_id}.{kind}.{segment.id}.approved"
                    for kind in ("html", "manim", "svg")}
            records = [record for record in approved_records if record.get("output_key") in keys]
            clips = _collect_segment_videos(replace(plan, segments=[segment]), records)
            if not clips:
                raise RuntimeError(f"subtitle_segment_video_missing:{segment.id}")
            segment_durations[segment.id] = (float(subtitle_timing[segment.id]['duration_seconds'])
                if segment.id in subtitle_timing else sum(_probe_video_duration(clip) for clip in clips))
        subtitle_path = _write_subtitle_file(
            output_dir=Path(plan.runtime_layout.output_dir),
            outline=script_outline,
            segment_durations=({sid:r['duration_seconds'] for sid,r in subtitle_timing.items()} if managed else segment_durations),
            timeline=(__import__('manimind.caption_track',fromlist=['caption_timeline']).caption_timeline(
                plan,json.loads(output_path_for_key(plan,session_id,f'{plan.project_id}.narration.script').read_text(encoding='utf-8'))) if managed else None),
        )
    video_tracks = _collect_segment_video_tracks(
        plan,
        approved_records,
        session_id=session_id,
    )
    _log_finalize(
        session_id,
        "video",
        (
            "final_video="
            f"{final_video or 'none'} final_video_error={final_video_error or 'none'}"
        ),
    )

    manifest_path = write_output_key(
        plan=plan,
        session_id=session_id,
        key=f"{plan.project_id}.asset.manifest",
        payload={
            "project_id": plan.project_id,
            "session_id": session_id,
            "approved_records": approved_records,
            "tts_output": tts_output,
            "tts_error": tts_error,
            "subtitle_file": subtitle_path,
            "subtitle_timing": {"source": "measured_audio_with_video_fallback" if subtitle_timing else "rendered_segment_durations",
                                "segments": segment_durations},
            "final_video": final_video,
            "final_video_error": final_video_error,
            "video_tracks": video_tracks,
            "delivery_input_bindings":report['input_bindings'],
            "archive_reference_file":str(Path(plan.runtime_layout.output_dir)/'artifacts'/(plan.project_id+'.delivery.archive.json')),
            "delivery_bindings":{str(path):_file_sha256(path) for path in (final_video,subtitle_path,tts_output)
                                 if path and Path(path).is_file()},
            "summary": {
                "approved_count": len(approved_records),
                "has_audio": tts_output is not None,
                "has_subtitles": subtitle_path is not None,
                "has_final_video": final_video is not None,
            },
        },
    )
    _log_finalize(session_id, "manifest", f"asset_manifest={manifest_path}")

    if final_video_error or not final_video:
        raise RuntimeError(f"final_video_failed:{final_video_error or 'output_missing'}")
    if report['input_bindings'] != review_input_bindings(plan,review_session):
        raise RuntimeError('review_inputs_changed_during_finalize')

    post_complete = update_execution_task_status(
        plan=plan,
        task_id="post_produce.outputs",
        new_status=TaskStatus.COMPLETED,
        actor_role="lead",
        output_checker=lambda key: has_output_key(plan, session_id, key),
    )
    _persist_mutation(plan, session_id, post_complete)
    if not post_complete.success:
        raise RuntimeError(f"post_produce_complete_failed:{post_complete.reason}")
    _log_finalize(session_id, "post", "post_produce.outputs completed")

    package_start = update_execution_task_status(
        plan=plan,
        task_id="package.delivery",
        new_status=TaskStatus.IN_PROGRESS,
        actor_role="lead",
    )
    _persist_mutation(plan, session_id, package_start)
    if not package_start.success:
        raise RuntimeError(f"package_start_failed:{package_start.reason}")
    _log_finalize(session_id, "package", "package.delivery in_progress")

    from .execution_control import progress_operation
    with progress_operation('delivery.archive', '复制、校验并提交归档', part='delivery',
                            object_id='delivery.archive', object_label='正式交付包'):
        archive=_archive_delivery(plan,session_id,manifest_path=manifest_path,final_video=final_video,
                                  subtitle_file=subtitle_path,audio_path=tts_output)
    _log_finalize(session_id,'archive','archive='+archive['path'])
    if report['input_bindings'] != review_input_bindings(plan,review_session):
        raise RuntimeError('review_inputs_changed_during_archive')

    package_complete = update_execution_task_status(
        plan=plan,
        task_id="package.delivery",
        new_status=TaskStatus.COMPLETED,
        actor_role="lead",
        output_checker=lambda key: has_output_key(plan, session_id, key),
    )
    _persist_mutation(plan, session_id, package_complete)
    if not package_complete.success:
        raise RuntimeError(f"package_complete_failed:{package_complete.reason}")
    _log_finalize(session_id, "package", "package.delivery completed")

    _log_finalize(session_id, "done", "finalize completed")
    return {
        "project_id": plan.project_id,
        "asset_manifest": str(manifest_path),
        "archive":archive,
        "tts_output": tts_output,
        "tts_error": tts_error,
        "subtitle_file": subtitle_path,
        "final_video": final_video,
        "final_video_error": final_video_error,
        "current_stage": plan.current_stage.value,
    }


def finalize_delivery(plan, session_id, *, tts_provider=None):
    """Legacy public entry forwards to the same current graph command."""
    if tts_provider is not None:
        raise ValueError('finalize_tts_provider_retired:交付复用锁定音轨；请在音频阶段前配置 MANIMIND_TTS_PROVIDER')
    from .production_control import load_control,advance,ensure_control,require_delivery_approval
    ensure_control(plan)
    state=load_control(plan)
    if state['status']=='complete':return state['delivery']
    require_delivery_approval(plan)
    result=advance(plan,session_id,'finalize')
    return result['delivery']
