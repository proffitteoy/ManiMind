"""Sample actual rendered frames with local OCR, independent of worker claims."""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import time

from .production_quality import MAX_SCREEN_UNITS, PRODUCTION_VERSION, text_units


def require_layout_quality(report: dict) -> None:
    """Reject sustained severe text collisions/clipping, not visual taste.

    Smaller intersections and brief transitions remain visible diagnostics.
    Intentional shared typography must be grouped explicitly by the renderer.
    """
    scope = report.get('layout_scope', {})
    samples = report.get('layout_samples')
    if (scope.get('policy_version')!=1 or not isinstance(samples, list) or not samples or scope.get('scope') != 'every_exported_frame'
            or not scope.get('frames_scanned') or any(r.get('scan_truncated') for r in samples)):
        raise ValueError('layout_evidence_incomplete')
    script={'manim_ce':'manim_layout.py','html_svg':'html_to_video.js'}.get(scope.get('instrumentation_kind'))
    if (not script or scope.get('instrumentation_sha256')!=hashlib.sha256(
            (Path(__file__).resolve().parents[2]/'scripts'/script).read_bytes()).hexdigest()):
        raise ValueError('layout_instrumentation_changed:revalidate')
    duration = report.get('duration_seconds', report.get('source_duration_seconds', 0))
    fps = report.get('fps', 30)
    if (type(duration) not in (int,float) or not math.isfinite(duration) or duration<=0
            or type(fps) not in (int,float) or not math.isfinite(fps) or fps<=0):
        raise ValueError('layout_evidence_incomplete')
    frames=scope['frames_scanned']
    if (type(frames) is not int or abs(frames-duration*fps)>1.01
            or sum(r.get('frames_scanned',0) for r in samples)!=frames):
        raise ValueError('layout_frame_coverage_incomplete')
    issues, intervals = [], {}
    for row in samples:
        start, end=row['time_seconds'],row.get('end_seconds',row['time_seconds'])+1/fps
        if (not all(type(t) in (int,float) and math.isfinite(t) for t in (start,end))
                or not 0<=start<end<=duration+1/fps+.001):
            raise ValueError('layout_interval_invalid')
        severe = [p for p in row.get('text_overlap_warnings', []) if p.get('overlap_fraction', 0) > .25]
        severe += [p for p in row.get('text_visibility_warnings', []) if p.get('visible_fraction', 1) < .98]
        for p in severe:
            key=(p.get('a_selector'),p.get('b_selector'),p.get('selector'),p.get('reason'))
            prior=intervals.get(key)
            if prior and start<=prior['end_seconds']+1e-6:
                prior['end_seconds']=end
            else:
                prior={**p,'time_seconds':start,'end_seconds':end}
                intervals[key]=prior
                issues.append(prior)
    issues=[p for p in issues if p['end_seconds']-p['time_seconds']+1e-6>=min(.3,duration*.5)]
    if issues:
        error=ValueError('layout_geometry_blocked')
        error.quality_diagnostic={'stage':'visual_layout','issues':issues[:40],
            'next_step':'按具体对象、边界和时刻修复持续重叠、裁切或字幕区侵入。公式上下标优先使用同一 MathTex；'
                        '确属有意叠放的独立文字须在同一明确命名的 overlap group 中，不得隐藏正文来绕过检查。'}
        raise error


def _quality_environment_key() -> str:
    """Bind all QA inputs, including callers which reuse whole worker results."""
    from .execution_control import digest
    repo = Path(__file__).resolve().parents[2]
    configured = os.environ.get('MANIMIND_FRAME_OCR_COMMAND')
    command = json.loads(configured) if configured else [str(repo/'scripts/frame-ocr.ps1')]
    if not isinstance(command,list) or not command or any(not isinstance(s,str) for s in command):
        raise ValueError('frame_ocr_command_requires_json_argv')
    paths = [Path(__file__), repo/'src/manimind/production_quality.py', repo/'configs/visual-style.json']
    paths += [Path(value) for value in command if '{' not in value and Path(value).is_file()]
    tools = [shutil.which(command[0]), os.environ.get('MANIMIND_FFMPEG_PATH') or shutil.which('ffmpeg')]
    return digest({'files':{str(p):hashlib.sha256(p.read_bytes()).hexdigest() for p in paths},
        'command':command, 'screen_unit_limit':MAX_SCREEN_UNITS, 'production_version':PRODUCTION_VERSION,
        'tools':{str(p):[Path(p).stat().st_size,Path(p).stat().st_mtime_ns] for p in tools if p and Path(p).is_file()}})


def inspect_frame_palette(frame: Path, ffmpeg: str, profile: dict, *, pixels_rgb: bytes | None = None) -> dict:
    """Measure palette adherence, not composition or perceived beauty."""
    import numpy as np

    raw = pixels_rgb if pixels_rgb is not None else subprocess.run([ffmpeg, '-v', 'error', '-i', str(frame), '-vf', 'scale=160:90',
                          '-frames:v', '1', '-f', 'rawvideo', '-pix_fmt', 'rgb24', 'pipe:1'],
                         capture_output=True, check=True, timeout=20).stdout
    pixels = np.frombuffer(raw, dtype=np.uint8).reshape(-1, 3).astype(np.int16)
    palette = np.array([[int(color[i:i+2], 16) for i in (1, 3, 5)]
                        for color in profile['colors'].values()], dtype=np.int16)
    tolerance = profile['frame_checks']['rgb_tolerance']
    distance = np.max(np.abs(pixels[:, None, :] - palette[None, :, :]), axis=2)
    paper = palette[list(profile['colors']).index('paper')]
    paper_fraction = float(np.mean(np.max(np.abs(pixels-paper), axis=1) <= tolerance))
    off_fraction = float(np.mean(np.min(distance, axis=1) > tolerance))
    checks = profile['frame_checks']
    return {'profile_id': profile['id'], 'paper_fraction': paper_fraction,
            'off_palette_fraction': off_fraction,
            'checks': {'minimum_paper_fraction': checks['minimum_paper_fraction'],
                       'maximum_off_palette_fraction': checks['maximum_off_palette_fraction']},
            'status': 'pass' if paper_fraction >= checks['minimum_paper_fraction']
                and off_fraction <= checks['maximum_off_palette_fraction'] else 'block'}


def feedback_frames(quality: dict) -> list[dict]:
    """Select registered frames across the shot and its explicit event times."""
    samples = [s for s in quality.get('samples', []) if s.get('frame_sha256')]
    if not samples:
        return []
    duration = quality.get('duration_seconds', max(s['time_seconds'] for s in samples))
    targets = quality.get('feedback_times') or [duration*f for f in (.02, .5, .75, .96)]
    selected = []
    for target in targets:
        sample = min(samples, key=lambda s:abs(s['time_seconds']-target))
        if sample not in selected:
            selected.append(sample)
    return sorted(selected, key=lambda s:s['time_seconds'])


def inspect_video(video: Path, *, key_times: list[float] | None = None) -> dict:
    started = time.perf_counter()
    ffmpeg = os.environ.get('MANIMIND_FFMPEG_PATH') or shutil.which('ffmpeg')
    probe = str(Path(ffmpeg).with_name('ffprobe.exe' if os.name=='nt' else 'ffprobe')) if ffmpeg else None
    if not ffmpeg or not probe:
        raise RuntimeError('visual_quality_ffmpeg_required')
    process = subprocess.run([probe,'-v','error','-show_entries','format=duration:stream=codec_type,r_frame_rate,nb_frames','-of','json',str(video)],
                             capture_output=True,text=True,check=True,timeout=20)
    media=json.loads(process.stdout)
    duration=float(media['format']['duration'])
    feedback_times = sorted(set([duration*.02, duration*.96, *(key_times or [duration*.5, duration*.75])]))
    if len(feedback_times)>6:
        feedback_times = [feedback_times[0], *feedback_times[1:-1][:4], feedback_times[-1]]
    stream=next(s for s in media['streams'] if s.get('codec_type')=='video')
    numerator,denominator=map(int,stream['r_frame_rate'].split('/'))
    fps=numerator/denominator
    if duration<=0:
        raise RuntimeError('visual_quality_invalid_duration')
    folder=video.parent/'qa'
    folder.mkdir(exist_ok=True)
    frames=[]
    times=sorted(set([round(min(duration-.02, .25+i),3) for i in range(max(1,int(duration)))]+[round(duration*.95,3)]))
    times = sorted(set(times + [round(max(0, min(duration-.02, t)), 3) for t in key_times or []]))
    # 按实际帧格取样，避免低帧率片尾时刻在最后一帧之后，ffmpeg成功却没产PNG。
    last_index=int(stream.get('nb_frames') or math.ceil(duration*fps))-1
    times=sorted({min(last_index,math.floor(t*fps+1e-6))/fps for t in times})
    indices = sorted({max(0, min(last_index, round(t*fps))) for t in times})
    times = [index/fps for index in indices]
    from .execution_control import digest
    repo = Path(__file__).resolve().parents[2]
    profile = json.loads((repo/'configs/visual-style.json').read_text(encoding='utf-8'))
    video_sha = hashlib.sha256(video.read_bytes()).hexdigest()
    qa_key = digest({'video_sha256': video_sha, 'frame_indices': indices,
        'environment': _quality_environment_key()})
    from .performance import cache_observation
    cache_root = folder
    dependencies = {'source':video_sha, 'qa_rules':_quality_environment_key(), 'parameters':indices}
    folder = folder/qa_key
    folder.mkdir(exist_ok=True)
    report_path = folder/'report.json'
    if report_path.is_file():
        try:
            cached = json.loads(report_path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            cached = {}
        if cached.get('qa_key') == qa_key and cached.get('evidence_bindings') and all(
                Path(name).is_file() and hashlib.sha256(Path(name).read_bytes()).hexdigest() == sha
                for name, sha in cached['evidence_bindings'].items()):
            _require_quality(cached)
            return {**cached, 'reused': True, 'technical_status':'pass',
                    'cache':cache_observation(cache_root, dependencies, layer='qa', hit=True,
                        artifact_sha256=hashlib.sha256(report_path.read_bytes()).hexdigest()),
                    'status':'warn' if cached.get('issues') else 'pass'}
    cache = cache_observation(cache_root, dependencies, layer='qa', hit=False)
    palette_path = folder/'palette.rgb'
    for index in range(len(indices)):
        (folder/f'frame-{index:04d}.png').unlink(missing_ok=True)
    palette_path.unlink(missing_ok=True)
    selected = '+'.join(f'eq(n\\,{index})' for index in indices)
    # Convert at full resolution before splitting: the old palette path scaled
    # RGB PNGs, so scaling YUV first would subtly change the measured colors.
    graph = f'[0:v]select={selected},format=rgb24,split=2[full][small];[small]scale=160:90[palette]'
    decoded_at = time.perf_counter()
    subprocess.run([ffmpeg, '-y', '-v', 'error', '-threads', '1', '-i', str(video),
        '-filter_complex_threads', '1', '-filter_complex', graph,
        '-map', '[full]', '-fps_mode', 'passthrough', '-threads', '1', '-start_number', '0',
        str(folder/'frame-%04d.png'), '-map', '[palette]', '-fps_mode', 'passthrough',
        '-threads', '1', '-f', 'rawvideo', '-pix_fmt', 'rgb24', str(palette_path)],
        capture_output=True, check=True, timeout=max(60, math.ceil(duration)*3))
    decode_seconds = time.perf_counter()-decoded_at
    raw_palette = palette_path.read_bytes()
    frame_bytes = 160*90*3
    if len(raw_palette) != len(indices)*frame_bytes:
        raise RuntimeError('visual_quality_palette_coverage_missing')
    for index,sample_time in enumerate(times):
        path=(folder/f'frame-{index:04d}.png').resolve()
        if not path.is_file():
            raise RuntimeError(f'visual_quality_frame_missing:{sample_time}:{path}')
        frames.append({'path':str(path),'time_seconds':sample_time})
    request=folder/'ocr-input.json'
    result=folder/'ocr-output.json'
    result.unlink(missing_ok=True)
    request.write_text(json.dumps(frames,ensure_ascii=False),encoding='utf-8')
    configured=os.environ.get('MANIMIND_FRAME_OCR_COMMAND')
    if configured:
        command=json.loads(configured)
        if not isinstance(command,list) or not command or any(not isinstance(s,str) for s in command):
            raise ValueError('frame_ocr_command_requires_json_argv')
        command=[s.replace('{input}',str(request.resolve())).replace('{output}',str(result.resolve())) for s in command]
    elif os.name=='nt':
        command=[str(Path(os.environ.get('SystemRoot','C:/Windows'))/'System32/WindowsPowerShell/v1.0/powershell.exe'),
                 '-NoProfile','-ExecutionPolicy','Bypass','-File',str(Path(__file__).resolve().parents[2]/'scripts/frame-ocr.ps1'),
                 '-InputFile',str(request.resolve()),'-OutputFile',str(result.resolve())]
    else:
        raise RuntimeError('local_frame_ocr_required:configure_MANIMIND_FRAME_OCR_COMMAND')
    ocr=subprocess.run(command,capture_output=True,text=True,encoding='utf-8',errors='replace',timeout=max(60,len(frames)*5))
    if ocr.returncode:
        raise RuntimeError(f'local_frame_ocr_failed:{ocr.stderr[-2000:]}')
    samples=json.loads(result.read_text(encoding='utf-8-sig'))
    if not isinstance(samples,list) or len(samples)!=len(frames):
        raise RuntimeError('visual_quality_ocr_coverage_missing')
    issues=[]
    for index,(sample,frame) in enumerate(zip(samples,frames)):
        if Path(sample['path']).resolve()!=Path(frame['path']).resolve():
            raise RuntimeError('visual_quality_ocr_frame_mismatch')
        sample['frame_sha256']=hashlib.sha256(Path(sample['path']).read_bytes()).hexdigest()
        sample['palette'] = inspect_frame_palette(Path(sample['path']), ffmpeg, profile,
            pixels_rgb=raw_palette[index*frame_bytes:(index+1)*frame_bytes])
        evidence={'time_seconds':sample['time_seconds'],'frame_path':sample['path'],
                  'frame_sha256':sample['frame_sha256']}
        if sample['palette']['status'] != 'pass':
            metrics=[]
            for metric,threshold,comparison in (
                    ('paper_fraction','minimum_paper_fraction','>='),
                    ('off_palette_fraction','maximum_off_palette_fraction','<=')):
                actual=sample['palette'][metric]
                limit=profile['frame_checks'][threshold]
                if (comparison=='>=' and actual<limit) or (comparison=='<=' and actual>limit):
                    metrics.append({'metric':metric,'actual':actual,'threshold':limit,'comparison':comparison})
            issues.append({**evidence,'reason':'visual_style_palette_mismatch','metrics':metrics})
        units=sum(text_units(line['text']) for line in sample['lines'])
        words=[w for line in sample['lines'] for w in line['words'] if text_units(w['text'])]
        sample['text_units']=units
        # Bounding glyph height is an observed pixel quantity, not CSS font size.
        tiny=[w for w in words if w['height']<14 and text_units(w['text'])>=2]
        sample['small_word_count']=len(tiny)
        if units>MAX_SCREEN_UNITS:
            issues.append({**evidence,'reason':'too_much_screen_text','units':units,
                           'excess_units':units-MAX_SCREEN_UNITS,
                           'ocr_lines':[{'text':line['text'],'units':text_units(line['text'])}
                                        for line in sample['lines']],
                           'metrics':[{'metric':'text_units','actual':units,
                                       'threshold':MAX_SCREEN_UNITS,'comparison':'<='}]})
        if len(tiny)>3:
            issues.append({**evidence,'reason':'too_many_small_labels','count':len(tiny),
                           'metrics':[{'metric':'small_word_count','actual':len(tiny),
                                       'threshold':3,'comparison':'<=','minimum_height_pixels':14}]})
    report={'version':PRODUCTION_VERSION,'status':'warn' if issues else 'pass',
            'cache':cache,
            'feedback_times': feedback_times,
            'technical_status':'pass','issues':issues,'samples':samples,
            'fps':fps,'duration_seconds':duration,
            'video_sha256':video_sha, 'video_path':str(video.resolve()), 'style_profile':profile['id'], 'qa_key':qa_key,
            'sample_frame_indices':indices, 'reused':False,
            'timing':{'decode_seconds':decode_seconds,'total_seconds':time.perf_counter()-started},
            'ffmpeg_processes':1,
            'evidence_bindings':{str(path.resolve()):hashlib.sha256(path.read_bytes()).hexdigest()
                for path in [*[Path(frame['path']) for frame in frames], request, result, palette_path]},
            'method':'actual video frames, approximately 1 second cadence, local OCR',
            'limitations':'OCR can miss glyphs and sampling misses short events; no claim of visual style or human perception approval.'}
    path=report_path
    report['report_path']=str(path.resolve())
    path.write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    # Keep the discoverable view; bound evidence uses the versioned report.
    video.with_suffix('.visual-quality.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    _require_quality(report)
    return report


def _require_quality(report):
    # Palette, text density and label size are observations, not a veto over
    # the user's visual decisions. Decode/extraction failures still raise at
    # their actual execution point, and an incomplete render receipt is invalid.
    if (not report.get('samples') or not report.get('video_sha256')
            or report.get('technical_status') not in (None, 'pass')):
        raise RuntimeError('render_evidence_incomplete')
