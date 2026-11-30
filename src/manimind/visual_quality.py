"""Sample actual rendered frames with local OCR, independent of worker claims."""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import subprocess

from .production_quality import MAX_SCREEN_UNITS, PRODUCTION_VERSION, text_units


def inspect_frame_palette(frame: Path, ffmpeg: str, profile: dict) -> dict:
    """Measure palette adherence, not composition or perceived beauty."""
    import numpy as np

    raw = subprocess.run([ffmpeg, '-v', 'error', '-i', str(frame), '-vf', 'scale=160:90',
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


def inspect_video(video: Path, *, key_times: list[float] | None = None) -> dict:
    ffmpeg = os.environ.get('MANIMIND_FFMPEG_PATH') or shutil.which('ffmpeg')
    probe = str(Path(ffmpeg).with_name('ffprobe.exe' if os.name=='nt' else 'ffprobe')) if ffmpeg else None
    if not ffmpeg or not probe:
        raise RuntimeError('visual_quality_ffmpeg_required')
    process = subprocess.run([probe,'-v','error','-show_entries','format=duration:stream=codec_type,r_frame_rate,nb_frames','-of','json',str(video)],
                             capture_output=True,text=True,check=True,timeout=20)
    media=json.loads(process.stdout)
    duration=float(media['format']['duration'])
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
    for index,time in enumerate(times):
        path=(folder/f'frame-{index:04d}.png').resolve()
        path.unlink(missing_ok=True)
        subprocess.run([ffmpeg,'-y','-ss',str(max(0,time-.0001)),'-i',str(video),'-frames:v','1',str(path),'-loglevel','error'],
                       capture_output=True,check=True,timeout=30)
        if not path.is_file():
            raise RuntimeError(f'visual_quality_frame_missing:{time}:{path}')
        frames.append({'path':str(path),'time_seconds':time})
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
    profile = json.loads((Path(__file__).resolve().parents[2]/'configs/visual-style.json').read_text(encoding='utf-8'))
    issues=[]
    for sample,frame in zip(samples,frames):
        if Path(sample['path']).resolve()!=Path(frame['path']).resolve():
            raise RuntimeError('visual_quality_ocr_frame_mismatch')
        sample['frame_sha256']=hashlib.sha256(Path(sample['path']).read_bytes()).hexdigest()
        sample['palette'] = inspect_frame_palette(Path(sample['path']), ffmpeg, profile)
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
    report={'version':PRODUCTION_VERSION,'status':'block' if issues else 'pass','issues':issues,'samples':samples,
            'fps':fps,'duration_seconds':duration,
            'video_sha256':hashlib.sha256(video.read_bytes()).hexdigest(), 'style_profile':profile['id'],
            'method':'actual video frames, approximately 1 second cadence, local OCR',
            'limitations':'OCR can miss glyphs and sampling misses short events; no claim of visual style or human perception approval.'}
    path=video.with_suffix('.visual-quality.json')
    report['report_path']=str(path.resolve())
    path.write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    if issues:
        # The structured diagnostic retains frames and OCR. Keep exception
        # messages short so wrapper exceptions do not recursively embed JSON.
        summary='; '.join(f"{item['reason']}@{item['time_seconds']:.3f}s: "+', '.join(
            f"{metric['metric']}={metric['actual']}, expected{metric['comparison']}{metric['threshold']}"
            for metric in item['metrics']) for item in issues[:3])
        error=RuntimeError(f'visual_quality_failed:{path}:{len(issues)} issues:{summary}')
        error.quality_diagnostic={'stage':'visual_quality','status':'block',
            'video_path':str(video.resolve()),'video_sha256':report['video_sha256'],
            'report_path':str(path.resolve()),'report_sha256':hashlib.sha256(path.read_bytes()).hexdigest(),
            'issue_count':len(issues),'issues':issues[:5]}
        raise error
    return report
