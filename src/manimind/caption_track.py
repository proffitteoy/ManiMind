"""Independent Manim CE captions from written prose and measured sentence times.

The graph writes a derived track, never narration, audio, timing or approvals.
Its receipt binds all inputs; changed prose/timing/style/code invalidates reuse.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import os
from pathlib import Path
import subprocess
from uuid import uuid4

from .execution_control import digest, run_logged_process
from .runtime_store import _write_json

ROOT = Path(__file__).resolve().parents[2]
_WORD_PATTERN = (r"\s+|[A-Za-z0-9_\u0370-\u03ff][A-Za-z0-9_\u0370-\u03ff⁰¹²³⁴⁵⁶⁷⁸⁹₀₁₂₃₄₅₆₇₈₉]*"
                 r"(?:[.\-–·'’][A-Za-z0-9_\u0370-\u03ff⁰¹²³⁴⁵⁶⁷⁸⁹₀₁₂₃₄₅₆₇₈₉]+)*%?|.")


def caption_entries(script: dict, timeline: dict) -> tuple[list[dict], float, int]:
    """Share original text and absolute measured ranges with rendering and SRT."""
    if 'caption_entries' in timeline:
        entries = timeline['caption_entries']
        duration, rate = timeline['duration_seconds'], timeline['sample_rate']
        previous = 0.0
        for row in entries:
            a, b = row['start_seconds'], row['end_seconds']
            if (any(type(t) not in (int, float) or not math.isfinite(t) for t in (a, b))
                    or not previous <= a < b <= duration):
                raise ValueError('caption_sentence_interval_invalid:complete_narration')
            previous = b
        if (not entries or ''.join(row['text'] for row in entries)
                != ''.join(row['narration'] for row in script['script_outline'])):
            raise ValueError('caption_written_timing_required:complete_narration')
        return entries, duration, rate
    entries, cursor = [], 0.0
    for block in script['script_outline']:
        sid = block['segment_id']
        span = timeline['segments'][sid]
        sentences = span.get('sentences', [])
        if ((not span.get('confirmed') and span.get('timing_authority') != 'verified_asr')
                or ''.join(s['text'] for s in sentences) != block['narration']):
            raise ValueError('caption_written_timing_required:'+sid)
        rate = span.get('sample_rate')
        origin = (span['source_start_sample']/rate if rate and 'source_start_sample' in span else cursor)
        if origin < cursor-1e-6:
            raise ValueError('caption_segment_overlap:'+sid)
        last = 0.0
        for sentence in sentences:
            start, end = sentence['start_seconds'], sentence['end_seconds']
            if (any(type(t) not in (int, float) or not math.isfinite(t) for t in (start, end))
                    or start < last-1e-6 or end <= start or end > span['duration_seconds']+1e-6):
                raise ValueError('caption_sentence_interval_invalid:'+sid)
            entries.append({'segment_id':sid, 'text':sentence['text'],
                            'start_seconds':origin+start, 'end_seconds':origin+end})
            last = end
        cursor = origin+span['duration_seconds']
    if not entries:
        raise ValueError('caption_sentences_required')
    return entries, cursor, next(iter(timeline['segments'].values()))['sample_rate']


def caption_plan(script: dict, timeline: dict, style: dict) -> dict:
    """Keep original spelling and real sentence boundaries, including silence."""
    entries, duration, rate = caption_entries(script, timeline)
    from .manuscript import written_runs
    entries = [{**entry, 'runs': written_runs(entry['text'])} for entry in entries]
    captions = style.get('captions', {})
    return {'entries':entries, 'duration_seconds':duration,
            'sample_rate':rate,
            'width':style['canvas']['width'], 'height':192, 'fps':30,
            'font':style['fonts']['chinese'], 'ink':captions.get('text_color',style['colors']['ink']),
            'font_size':captions.get('font_size',24),
            'reveal_seconds':captions.get('reveal_seconds',.5), 'bottom_margin':48,
            'text_source':'approved_written_narration',
            'timing_source':'verified_asr_word_boundaries' if timeline.get('asr_evidence') else 'confirmed_sentence_boundaries',
            **({'asr_evidence':timeline['asr_evidence']} if timeline.get('asr_evidence') else {})}


def _caption_wrap(atoms, widths, max_width):
    """Wrap at spaces/pauses when possible, keeping word and formula atoms whole."""
    rows, first = [], 0
    while first < len(atoms):
        if atoms[first].isspace():
            first += 1
            continue
        end, used = first, 0.0
        while end < len(atoms) and used+widths[end] <= max_width:
            used += widths[end]
            end += 1
        if end == first:
            raise ValueError('caption_atom_too_wide: need shorter measured sentence')
        if end < len(atoms):
            boundaries = [i for i in range(first+1,end+1)
                          if (atoms[i-1].isspace() or atoms[i-1][-1] in '，。！？；：、,!?;:')
                          and sum(widths[first:i]) >= max_width*.45]
            if boundaries:
                end = boundaries[-1]
            # Keep opening marks with their following text and closing marks
            # with their preceding text. Original source text stays untouched.
            while end > first and atoms[end-1][-1] in '（([“‘《「『【{':
                end -= 1
            while first < end < len(atoms) and atoms[end][0] in '，。！？；：、,.!?;:%)]}）》」』】”’':
                end -= 1
            if end == first:
                raise ValueError('caption_line_break_unavailable')
        last = end
        while last > first and atoms[last-1].isspace():
            last -= 1
        rows.append(list(range(first,last)))
        first = end
    return rows


def caption_scene_source(data: dict) -> str:
    # Data is a Python string literal, never interpolated as executable prose.
    from inspect import getsource
    return ('import json, re\nfrom manim import *\n'+getsource(_caption_wrap)+'\nDATA = json.loads('
            +repr(json.dumps(data, ensure_ascii=False))+')\n'
            +'WORD_PATTERN = '+repr(_WORD_PATTERN)+'\n'
            +"config.frame_width = 16\nconfig.frame_height = 16*DATA['height']/DATA['width']\n")+r'''

class NarrationCaptions(Scene):
    def construct(self):
        def make_caption(text, runs):
            # Pango shapes each text run once. Explicit LaTeX stays MathTex;
            # bare Unicode/Latin notation retains the approved written spelling.
            tokens, atoms = [], []
            for run in runs:
                value = run['text']
                if not value:
                    continue
                if 'formula' in run:
                    formula = re.sub(r'\r?\n[ \t]*(?:\r?\n)+', '\n', run['formula']).strip()
                    template = None
                    if re.search(r'[\u3400-\u9fff]', formula):
                        template = TexTemplate(tex_compiler='xelatex', output_format='.xdv')
                        template.add_to_preamble(r'\usepackage{xeCJK}'+'\n'+r'\setCJKmainfont{'+DATA['font']+'}')
                    mob = MathTex(formula, tex_template=template, font_size=DATA['font_size'], color=DATA['ink'])
                    if mob.width > config.frame_width-1.25:
                        mob.scale_to_fit_width(config.frame_width-1.25)
                    if mob.height > config.frame_height-.9:
                        mob.scale_to_fit_height(config.frame_height-.9)
                    tokens.append(mob)
                    atoms.append(value)
                else:
                    # Spaces remain as layout advances; empty glyphs are not
                    # animations. English ligatures are disabled for the reveal.
                    run = re.sub(r'\s', ' ', value)
                    shaped = None if run.isspace() else Text(run, font=DATA['font'], font_size=DATA['font_size'],
                                                           color=DATA['ink'], disable_ligatures=True)
                    if shaped is not None and len(shaped)!=len(run):
                        raise ValueError('caption_glyph_mapping_failed')
                    for match in re.finditer(WORD_PATTERN, run, re.S):
                        atom = match[0]
                        atoms.append(atom)
                        if atom.isspace():
                            tokens.append(None)
                        else:
                            tokens.append(VGroup(*shaped[match.start():match.end()]))
            max_width = config.frame_width-1.2
            gap = .025
            widths = [.14*len(atom) if token is None else token.width+gap for atom,token in zip(atoms,tokens)]
            lines = _caption_wrap(atoms,widths,max_width)
            if len(lines)>2:
                raise ValueError('caption_too_long: supply shorter measured sentence boundaries')
            glyphs = VGroup()
            for line_index, line in enumerate(lines):
                visible, x = [], 0.0
                for index in line:
                    if tokens[index] is not None:
                        visible.append((tokens[index],x))
                    x += widths[index]
                if not visible:
                    continue
                width = max(x+mob.width for mob,x in visible)
                for mob,x in visible:
                    mob.move_to([x+mob.width/2-width/2, mob.get_y()+(len(lines)-1)/2*.62-line_index*.62, 0])
                    glyphs.add(mob)
            if not len(glyphs):
                return VGroup()
            if glyphs.height>config.frame_height-.25:
                raise ValueError('caption_vertical_overflow')
            return glyphs

        # The animation reveals a sentence for readability. It does not invent
        # word times or claim the left-to-right fade is a karaoke alignment.
        for row in DATA['entries']:
            start, end = row['start_seconds'], row['end_seconds']
            if start>self.time:
                self.wait(start-self.time, frozen_frame=True)
            glyphs = make_caption(row['text'], row.get('runs', [{'text':row['text']}]))
            if not len(glyphs):
                continue
            duration = min(DATA['reveal_seconds'], (end-start)*.25)
            self.play(LaggedStart(*[FadeIn(glyph) for glyph in glyphs], lag_ratio=.12), run_time=duration)
            if end>self.time:
                self.wait(end-self.time, frozen_frame=True)
            # LaggedStart also adds its own Group to the scene. Removing only
            # the token VGroups leaves that wrapper (and its glyph copies)
            # behind, so subsequent sentences accumulate on the same baseline.
            # This scene owns only the independent caption layer.
            self.clear()
        if DATA['duration_seconds']>self.time:
            self.wait(DATA['duration_seconds']-self.time, frozen_frame=True)
'''


def _inputs(plan):
    from .production_control import _read
    script = _read(plan, 'narration.script')
    timeline = caption_timeline(plan, script)
    style = json.loads((ROOT/'configs/visual-style.json').read_text(encoding='utf-8'))
    data = caption_plan(script, timeline, style)
    identity = digest([data, timeline, caption_scene_source(data)])
    return data, identity


def current_caption_track(plan, *, required=False) -> dict | None:
    path = Path(plan.runtime_layout.output_dir)/'subtitles/caption-track.json'
    if not path.is_file():
        if required:
            raise ValueError('caption_part_required')
        return None
    receipt = json.loads(path.read_text(encoding='utf-8'))
    data, identity = _inputs(plan)
    if receipt.get('input_sha256') != identity:
        # Old identities included unrelated review/overlay implementation bytes.
        # Reuse only an exactly identical renderer source and measured plan;
        # the bound movie/source hashes are still checked below.
        source = next((Path(name) for name in receipt.get('files', {}) if Path(name).name=='captions.py'), None)
        manifest = next((Path(name) for name in receipt.get('files', {}) if Path(name).name=='plan.json'), None)
        try:
            equivalent = (source is not None and manifest is not None
                and json.loads(manifest.read_text(encoding='utf-8'))==data
                and source.read_text(encoding='utf-8')==caption_scene_source(data))
        except (OSError, ValueError):
            equivalent = False
        if not equivalent:
            raise ValueError('caption_track_stale: rerun captions part')
        receipt = {**receipt, 'input_sha256':identity}
    root = Path(plan.runtime_layout.output_dir).resolve()
    files = {name:sha for name,sha in receipt['files'].items()
             if not Path(name).resolve().is_relative_to(root/'subtitles/review-frames')}
    for name, expected in files.items():
        target = Path(name).resolve()
        if (not target.is_relative_to(root) or not target.is_file()
                or hashlib.sha256(target.read_bytes()).hexdigest()!=expected):
            raise ValueError('caption_artifact_changed:'+name)
    return {**receipt, 'files':files}


def render_caption_track(plan, session_id: str, *, prepare_review_frames: bool = False, scheduler=None) -> dict:
    """Render a silent alpha strip; the complete locked WAV is never rewritten."""
    data, identity = _inputs(plan)
    from .execution_control import progress_event, progress_operation
    try:
        prior = current_caption_track(plan)
    except ValueError:
        prior = None
    if prior:
        path = Path(plan.runtime_layout.output_dir)/'subtitles/caption-track.json'
        if json.loads(path.read_text(encoding='utf-8')) != prior:
            _write_json(path, prior)
        progress_event('artifact', 'captions.track', '复用有效字幕轨', part='captions',
            object_id='caption.track', object_label='书面稿字幕轨', state='completed', ready=True, reused=True, version=identity)
        return _prepare_review_frames(plan, prior) if prepare_review_frames else prior
    from .worker_adapters import _find_tool
    manim = _find_tool('manim', 'MANIMIND_MANIM_PATH')
    if not manim:
        raise RuntimeError('caption_manim_ce_required: set MANIMIND_MANIM_PATH')
    output = Path(plan.runtime_layout.output_dir)/'subtitles'/identity[:20]
    output.mkdir(parents=True, exist_ok=True)
    source, manifest, movie = output/'captions.py', output/'plan.json', output/'captions.mov'
    source.write_text(caption_scene_source(data), encoding='utf-8')
    manifest.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
    env = os.environ.copy()
    env.update(PYTHONUTF8='1', PYTHONIOENCODING='utf-8')
    command = [manim, 'render', str(source.resolve()), 'NarrationCaptions', '--renderer=cairo',
               '--transparent', '--format=mov', '--disable_caching', '--fps', str(data['fps']),
               '-r', f"{data['width']},{data['height']}", '--media_dir', str((output/'media').resolve()),
               '-o', 'captions']
    from .bootstrap import sanitize_identifier
    log = Path(plan.runtime_layout.session_context_root)/sanitize_identifier(session_id)/'captions'/identity/'render.log'
    from contextlib import nullcontext
    from .performance import render_environment, render_allocation
    slot = scheduler.slot('captions','captions.render') if scheduler else nullcontext(render_allocation(1)['threads_per_worker'])
    with progress_operation('captions.render', '渲染透明字幕轨', part='captions',
                            object_id='caption.track', object_label='书面稿字幕轨'):
        with slot as threads:
            env.update(render_environment(threads))
            result = run_logged_process(command, log_path=log, env=env, timeout=7200,
                progress_label='字幕渲染', progress_task='captions.render',
                stop_path=Path(plan.runtime_layout.project_context_dir)/'stop-requested')
            if scheduler:scheduler.observe(result,kind='captions',frames=round(data['fps']*data['duration_seconds']))
        if result.returncode:
            raise RuntimeError('caption_render_failed:'+str(log))
    if result.returncode:
        raise RuntimeError('caption_render_failed:'+str(log))
    candidates = list((output/'media').rglob('captions.mov'))
    if len(candidates)!=1:
        raise RuntimeError('caption_render_output_missing')
    import shutil
    shutil.copyfile(candidates[0], movie)
    from .post_produce import _probe_video_duration
    if abs(_probe_video_duration(str(movie))-data['duration_seconds'])>2/data['fps']:
        raise ValueError('caption_render_duration_mismatch')
    receipt = {'input_sha256':identity, 'track_path':str(movie.resolve()), 'sample_rate':data['sample_rate'],
               'bottom_margin':data['bottom_margin'], 'duration_seconds':data['duration_seconds'],
               'text_source':data['text_source'], 'timing_source':data['timing_source'],
               'files':{str(p.resolve()):hashlib.sha256(p.read_bytes()).hexdigest()
                        for p in (source, manifest, movie)}}
    _write_json(output.parent/'caption-track.json', receipt)
    progress_event('artifact', 'captions.track', '字幕轨校验并提交', part='captions',
        object_id='caption.track', object_label='书面稿字幕轨', state='completed', ready=True, version=identity)
    return _prepare_review_frames(plan, receipt) if prepare_review_frames else receipt


def _prepare_review_frames(plan, receipt):
    """Only the caption part writes frames; status and packet measurement read."""
    from .production_control import _read
    from .review_evidence import review_units
    evidence = _read(plan,'review.evidence').get('render_evidence',[])
    script = _read(plan,'narration.script')
    try:
        review_units(plan,evidence,script)
        return receipt
    except ValueError as exc:
        if str(exc)!='caption_review_frame_required':
            raise
    units = review_units(plan,evidence,script,compose_captions=True)
    receipt['files'] = {name:sha for name,sha in receipt['files'].items()
                        if Path(name).name in {'captions.py','plan.json','captions.mov'}}
    receipt['files'].update({str(Path(frame['path']).resolve()):frame['sha256']
                             for unit in units for frame in unit['frames']})
    path = Path(plan.runtime_layout.output_dir)/'subtitles/caption-track.json'
    _write_json(path, receipt)
    return receipt


def overlay_captions(video: str, receipt: dict, output: Path) -> str:
    from .post_produce import _resolve_ffmpeg_path
    ffmpeg = _resolve_ffmpeg_path()
    if not ffmpeg:
        raise RuntimeError('caption_ffmpeg_required')
    if Path(video).resolve()==output.resolve():
        raise ValueError('caption_would_overwrite_video')
    output.parent.mkdir(parents=True, exist_ok=True)
    candidate = output.with_name(output.stem+'.rendering-'+uuid4().hex+output.suffix)
    command = [ffmpeg,'-y','-i',video,'-i',receipt['track_path'],'-filter_complex',
               f"[0:v][1:v]overlay=0:H-h-{receipt['bottom_margin']}:eof_action=pass:format=auto[v]",
               '-map','[v]','-map','0:a?','-c:v','libx264','-crf','18','-preset','fast',
               '-pix_fmt','yuv420p','-c:a','copy','-movflags','+faststart',str(candidate)]
    from .execution_control import run_ffmpeg
    try:
        result = run_ffmpeg(command, log_path=output.with_suffix('.log'), task='final.captions',
                            label='叠加字幕', duration=receipt.get('duration_seconds'))
        if result.returncode or not candidate.is_file() or not candidate.stat().st_size:
            raise RuntimeError('caption_overlay_failed:'+str(output))
        decoded = run_ffmpeg([ffmpeg,'-v','error','-xerror','-i',str(candidate),'-f','null','-'],
            log_path=output.with_suffix('.decode.log'),task='final.captions.decode',
            label='完整解码合成视频',duration=receipt.get('duration_seconds'))
        if decoded.returncode:
            raise RuntimeError('caption_composite_decode_failed:'+str(output))
        if receipt.get('duration_seconds'):
            from .post_produce import _probe_video_duration
            if abs(_probe_video_duration(str(candidate))-receipt['duration_seconds'])>.25:
                raise RuntimeError('caption_composite_duration_mismatch:'+str(output))
        candidate.replace(output)
    finally:
        candidate.unlink(missing_ok=True)
    return str(output)


def caption_review_frame(frame: Path, time_seconds: float, receipt: dict, output: Path) -> Path:
    """Show the independent reviewer the actual composited frame."""
    from .post_produce import _resolve_ffmpeg_path
    ffmpeg = _resolve_ffmpeg_path()
    if not ffmpeg:
        raise RuntimeError('caption_ffmpeg_required')
    output.parent.mkdir(parents=True, exist_ok=True)
    result = subprocess.run([ffmpeg,'-y','-ss',str(time_seconds),'-i',receipt['track_path'],
        '-i',str(frame),'-filter_complex',
        f"[0:v]setpts=PTS-STARTPTS[caption];[1:v][caption]overlay=0:H-h-{receipt['bottom_margin']}:format=auto[v]",
        '-map','[v]','-frames:v','1',str(output)],capture_output=True,timeout=60)
    if result.returncode or not output.is_file():
        raise RuntimeError('caption_review_frame_failed:'+str(output))
    return output


def caption_timeline(plan, script: dict) -> dict:
    """Derive caption ranges from verified ASR; never write human confirmation.

    Manual sentence marks take precedence. Other paragraphs use unique exact
    context on both sides of real ASR word boundaries, with written formula
    replacements kept whole. Unresolved positions are merged, never timed by
    text length. This view and its report binding live only in caption inputs.
    """
    from copy import deepcopy
    import unicodedata
    from .audio_timeline import validate_timeline, measured_audio_words
    from .production_assets import spoken_record, require_audio_text_correspondence
    from .manuscript import math_spans, markdown_replacements

    timeline = validate_timeline(plan, script, require_confirmed=False, allow_partial=True)
    complete = set(timeline['segments']) == {row['segment_id'] for row in script['script_outline']}
    if complete and all(span.get('confirmed') for span in timeline['segments'].values()):
        return validate_timeline(plan, script, timeline=timeline)

    def unresolved(sid, text):
        error = ValueError('caption_measured_timing_required:'+sid)
        error.audio_diagnostic = {'segment_id':sid, 'unresolved_text':text,
            'detail':'缺少可核验的字幕词边界；请补入实测句级时间。已有录音、画面和试听批准保留。'}
        raise error

    words = measured_audio_words(plan)
    if not words:
        block = next(row for row in script['script_outline'] if not timeline['segments'].get(row['segment_id'], {}).get('confirmed'))
        unresolved(block['segment_id'], block['narration'])
    timeline = deepcopy(timeline)
    timing = json.loads((Path(plan.runtime_layout.project_context_dir)/'timing_manifest.json').read_text(encoding='utf-8'))
    timeline['asr_evidence'] = timing['audio_quality']['complete_take_review']
    replacements = spoken_record(plan).get('candidate', {}).get('replacements', [])
    # Validate the exact written/spoken mapping and content before deriving cuts.
    full_text = ''.join(row['narration'] for row in script['script_outline'])
    import wave
    with wave.open(timing['complete_audio_path'], 'rb') as audio:
        count, master_rate = audio.getnframes(), audio.getframerate()
    require_audio_text_correspondence(plan, script, [{'shot_id':'captions', 'start_sample':0,
        'end_sample':count, 'text_spans':[{'start_char':0, 'end_char':len(full_text)}]}],
        timeline=timeline, words=words)

    def key(value):
        return ''.join(c for c in unicodedata.normalize('NFKC', value).casefold() if c.isalnum())

    # Missing paragraph slices need not force a cut inside an ASR word. Derive
    # full-recording captions in memory and let a caption cross that boundary.
    blocks = script['script_outline']
    spans = timeline['segments']
    manual = {}
    if not complete:
        cursor = 0
        for block in blocks:
            span = spans.get(block['segment_id'], {})
            if span.get('confirmed'):
                local = cursor
                for sentence in span['sentences']:
                    stop = local + len(sentence['text'])
                    manual[(local, stop)] = (span['source_start_sample']+round(sentence['start_seconds']*master_rate),
                                             span['source_start_sample']+round(sentence['end_seconds']*master_rate))
                    local = stop
            cursor += len(block['narration'])
        blocks = [{'segment_id':'complete_narration', 'narration':full_text}]
        spans = {'complete_narration':{'source_start_sample':0, 'source_end_sample':count,
                 'sample_rate':master_rate, 'duration_seconds':count/master_rate, 'confirmed':False}}
    offset, checks = 0, []
    for block in blocks:
        raw, sid = block['narration'], block['segment_id']
        span = spans[sid]
        if span.get('confirmed'):
            offset += len(raw)
            continue
        first, last, rate = span['source_start_sample'], span['source_end_sample'], span['sample_rate']
        selected = [w for w in words if first <= w['start_sample'] < w['end_sample'] <= last and key(w['text'])]
        if not selected:
            unresolved(sid, raw)
        local = {r['start_char']-offset:r for r in replacements if offset <= r['start_char'] < offset+len(raw)}
        expected, positions, index = '', {0:0}, 0
        while index < len(raw):
            replacement = local.get(index)
            if replacement:
                if replacement['end_char'] > offset+len(raw):
                    unresolved(sid, raw[index:])
                expected += key(replacement['spoken'])
                index = replacement['end_char']-offset
            else:
                expected += key(raw[index])
                index += 1
            positions[index] = len(expected)
        actual, starts, ends = '', {}, {}
        for word in selected:
            starts[len(actual)] = word['start_sample']
            actual += key(word['text'])
            ends[len(actual)] = word['end_sample']
        # Do not split an English word, decimal, Unicode symbol token or LaTeX.
        protected = set()
        for match in re.finditer(_WORD_PATTERN, raw, re.S):
            protected.update(range(match.start()+1, match.end()))
        formulas = math_spans(raw, strict=True)
        markup = markdown_replacements(raw)
        for item in [*formulas,*markup]:
            protected.update(range(item['start_char']+1,item['end_char']))
        # Formula/markup source length is not caption prose length. A large
        # aligned environment is one typeset atom and must retain one measured
        # interval, even when its TeX source exceeds the prose cut target.
        # Markdown blank lines/spaces are not visible prose glyphs either.
        hidden = {i for item in formulas for i in range(item['start_char']+1,item['end_char'])}
        hidden.update(i for item in markup for i in range(item['start_char'],item['end_char']))
        visible = [0]
        for i in range(len(raw)):
            visible.append(visible[-1]+(i not in hidden and not raw[i].isspace()))
        anchors = {0:(selected[0]['start_sample'], selected[0]['start_sample']),
                   len(raw):(selected[-1]['end_sample'], selected[-1]['end_sample'])}
        for pos, normalized in positions.items():
            if pos in protected:
                continue
            for size in (8, 6, 4):
                left, right = min(size, normalized), min(size, len(expected)-normalized)
                if not left or not right:
                    continue
                phrase = expected[normalized-left:normalized+right]
                found = actual.find(phrase)
                boundary = found+left
                if (found >= 0 and actual.find(phrase, found+1) < 0
                        and boundary in starts and boundary in ends):
                    anchors[pos] = (ends[boundary], starts[boundary])
                    break
        manual_starts, manual_ends = {}, {}
        for (start, stop), (a, b) in manual.items():
            anchors = {pos:value for pos,value in anchors.items() if not start < pos < stop}
            manual_starts[start], manual_ends[stop] = a, b
        for pos in manual_starts.keys() | manual_ends.keys():
            prior = anchors.get(pos, (manual_ends.get(pos, manual_starts.get(pos)),
                                      manual_starts.get(pos, manual_ends.get(pos))))
            anchors[pos] = (manual_ends.get(pos, prior[0]), manual_starts.get(pos, prior[1]))
        cuts = sorted({0, len(raw), *(pos for pair in manual for pos in pair),
            *(m.end() for m in re.finditer(r'[，。！？；：,!?;:]+[”’」』"]*|(?<!\d)\.(?!\d)', raw)
              if m.end() in anchors and raw[m.end():].strip())})
        boundaries = [0]
        for stop in cuts[1:]:
            start = boundaries[-1]
            # Readability chooses among measured cuts; it never assigns a time.
            while visible[stop]-visible[start] > 50:
                available = [pos for pos in anchors if start < pos < stop
                             and 10 <= visible[pos]-visible[start] <= 45
                             and visible[stop]-visible[pos] >= 10]
                if not available:
                    unresolved(sid, raw[start:stop])
                start = max(available)
                boundaries.append(start)
            boundaries.append(stop)
        sentences, previous = [], first
        for start, stop in zip(boundaries, boundaries[1:]):
            a, b = anchors[start][1], anchors[stop][0]
            if not previous <= a < b <= last:
                unresolved(sid, raw[start:stop])
            sentences.append({'text':raw[start:stop], 'start_seconds':(a-first)/rate,
                'end_seconds':(b-first)/rate, 'source':'human' if (start, stop) in manual else 'asr_boundary'})
            checks.append({'shot_id':f'{sid}:caption-{len(sentences)}', 'start_sample':a,
                'end_sample':b, 'text_spans':[{'start_char':offset+start, 'end_char':offset+stop}]})
            previous = b
        span.update(sentences=sentences, timing_authority='verified_asr')
        offset += len(raw)
    require_audio_text_correspondence(plan, script, checks, timeline=timeline, words=words)
    if not complete:
        result = {**timeline, 'caption_entries':[{'segment_id':'complete_narration', **row}
                    for row in spans['complete_narration']['sentences']],
                  'duration_seconds':count/master_rate, 'sample_rate':master_rate,
                  'caption_scope':'complete_narration'}
        caption_entries(script, result)
        return result
    return validate_timeline(plan, script, require_confirmed=False, timeline=timeline)
