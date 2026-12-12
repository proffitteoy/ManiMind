"""Plain checkpoint conversation; production runs only in bounded CLI children."""
from __future__ import annotations

import html
import math
import time
from collections import deque
import json
import os
from functools import partial
from pathlib import Path
import re
import shutil
import sys
import unicodedata

from .audio_timeline import timeline_path
from .bootstrap import sanitize_identifier
from .workflow import load_project_plan
from .production_control import (_read, load_control,
                                 project_lock, rework_preview, status as production_status)

from .execution_control import PART_LABELS

status = partial(production_status, summary=True)
PARTS = {**PART_LABELS, 'script':'完整讲稿', 'audio':'完整配音', 'final':'最终成片'}
CONTINUE = {'继续', 'c', 'continue'}
EXIT = {'退出', 'q', 'quit', 'exit'}

RETRY_REASONS = {
    'swiss_head_and_chart_required': '补齐画面标题和图表',
    'swiss_cue_changes_chassis': '修正动画对固定布局的影响',
    'swiss_css_changes_chassis': '修正样式对固定布局的影响',
    'swiss_slot_required': '补齐画面内容',
    'swiss_composition_components_required': '补齐图表组件',
}

AUDIO_ISSUES = {'adjacent_loudness_drift':'与前块响度差超过6 dB',
                'calibrated_loudness_drift':'安全增益匹配后仍与校准响度相差超过6 dB',
                'adjacent_pitch_drift':'与前块音高差过大', 'adjacent_rate_drift':'与前块发声速度差过大',
                'speaking_rate_out_of_range':'语速超出范围', 'calibrated_speaking_rate_drift':'发声速度偏离校准',
                'long_interior_silence':'句内停顿过长', 'unstable_pitch':'音高变化异常',
                'clipping':'音频削波', 'reference_pitch_drift':'音高偏离参考声音'}


def _audio_diagnostic(plan, current):
    """Read failure evidence only; opening a report never starts synthesis."""
    ref = Path(current.get('error_ref') or '')
    if not ref.is_file():
        return {}
    failure = json.loads(ref.read_text(encoding='utf-8'))
    if failure.get('audio_diagnostic'):
        diagnostic = failure['audio_diagnostic']
        if diagnostic.get('log_sha256'):
            import hashlib
            path = Path(diagnostic.get('log_path',''))
            if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest()!=diagnostic['log_sha256']:
                return {'detail':'失败日志已缺失或改变，请核对会话失败记录，不能沿用旧测量。'}
        return diagnostic
    # Older executors discarded the cause. Recover evidence only from a local
    # generation log predating this failure, never from a subsequent attempt.
    if 'pocket_tts' in failure.get('detail',''):
        from .tts import pocket_failure_details
        folder = Path(plan.runtime_layout.output_dir)/'audio/pocket-tts'
        logs = [p for p in folder.glob('*.generation.log') if p.stat().st_mtime_ns <= ref.stat().st_mtime_ns]
        if logs:
            path = max(logs,key=lambda p:p.stat().st_mtime_ns)
            return {**pocket_failure_details(path.read_text(encoding='utf-8')), 'log_path':str(path),
                    'historical':True}
    return {'detail':failure.get('detail','')}


def _audio_reason(diagnostic):
    return '；'.join(AUDIO_ISSUES.get(issue, issue) for issue in diagnostic.get('issues', [])) or diagnostic.get('detail','请查看诊断日志')


def _spoken_key(text):
    return ''.join(c for c in unicodedata.normalize('NFKC', text)
                   if not c.isspace() and c not in ',，。！？!?；;：:、“”‘’「」『』（）()')


def _measured_spans(span):
    """Map only exact lexical matches to actual chunk boundaries, never interpolate."""
    from .tts import pocket_spoken_text
    receipt_path = Path(span['audio_path']).with_suffix('.receipt.json')
    receipt = json.loads(receipt_path.read_text(encoding='utf-8')) if receipt_path.exists() else {}
    pronunciations = receipt.get('inputs', {}).get('pronunciations', {})
    text = span['narration']
    chunks = span.get('chunks', [])
    if not chunks or _spoken_key(pocket_spoken_text(text, pronunciations)) != _spoken_key(''.join(c['text'] for c in chunks)):
        return []
    # One range may contain several clauses. It is labelled as a measured TTS
    # block in the review page, not as forced sentence/keyword alignment.
    ends = {len(text), *(m.end() for m in re.finditer(r'[，。！？；,:;!?]+', text))}
    prefixes = {_spoken_key(pocket_spoken_text(text[:end], pronunciations)): end for end in ends}
    written, start_sample, spoken, result = 0, 0, '', []
    for chunk in chunks:
        spoken += chunk['text']
        end = prefixes.get(_spoken_key(spoken))
        if end is not None and end > written:
            result.append({'text': text[written:end], 'start_seconds': start_sample/span['sample_rate'],
                           'end_seconds': chunk['end_sample']/span['sample_rate'], 'source': 'tts_chunk'})
            written, start_sample = end, chunk['end_sample']
    return result if written == len(text) else []


def prepare_audio_review(plan):
    """Read-only waveform/reading validation; alignment never blocks listening."""
    state=load_control(plan)
    if state.get('checkpoint')!='audio':return
    from .production_quality import require_audio_timing
    from .production_control import checkpoint_binding
    require_audio_timing(plan,_read(plan,'narration.script'))
    if checkpoint_binding(plan,'audio')!=state['binding']:
        raise ValueError('音频或口播版本已改变，请重新审核。')


def _pending_script(plan, current):
    from .production_control import pending_script
    return pending_script(plan,current)


def review_page(plan, current, *, audio_review_error=None):
    """Disposable local reader; no execution controls, scripts or external assets."""
    checkpoint = current['action'] if current.get('status')=='blocked' else current.get('checkpoint', current['action'])
    label = PARTS.get(checkpoint, checkpoint)
    esc = lambda value: html.escape(str(value))
    correspondence_error = current.get('status')=='blocked' and 'shot_audio_text_correspondence_required' in str(current.get('error') or '')
    instruction = ('审核依据已失效。请回到终端提交音频修改意见，或输入“退出”；“继续”不会批准旧版本。'
                   if audio_review_error else '请先试听疑点范围，核对正文与录音的对应；继续不会补齐缺失语音。'
                   if correspondence_error else '复查后输入路线 ID，或输入“修改 具体意见”。'
                   if checkpoint == 'narrative' else '复查后输入“继续”确认，或输入“修改 具体意见”。')
    body = [f'<h1>{esc(label)}</h1>', '<p>'+instruction+'</p>']
    if checkpoint == 'storyboard':
        for issue in current.get('issues',[]):
            if isinstance(issue,dict) and issue.get('detail'):
                body.append('<p><strong>'+esc(issue.get('message',''))+'</strong> '+esc(issue['detail'])+'</p>')
    def link(path, title):
        if path and Path(path).is_file():
            uri = esc(Path(path).resolve().as_uri())
            body.append(f'<p><a href="{uri}">{esc(title)}</a></p>')
    if current.get('status')=='blocked' and checkpoint!='script':
        body.append('<h2>本次停止原因</h2><p>'+esc((current.get('failure') or {}).get('message','当前步骤未完成'))+'</p>')
        body.append('<details open><summary>具体错误与完整诊断</summary><pre style="white-space:pre-wrap">'+
                    esc(current.get('error_message') or current.get('error') or '')+'</pre>')
        link(current.get('error_ref'),'打开完整诊断（异常链、请求与修复记录）')
        body.append('</details>')
    if correspondence_error:
        diagnostic = _audio_diagnostic(plan,current)
        body.append('<h2>正文与录音对应证据不足</h2><p>镜头：'+esc(diagnostic.get('shot_id',''))+'</p>')
        body.append('<p>待核对口播：'+esc(diagnostic.get('unmatched_spoken_text',''))+'</p>')
        audio = current.get('audio_master')
        if audio and Path(audio).is_file():
            import wave
            with wave.open(str(audio),'rb') as recording:
                rate = recording.getframerate()
            start,end = diagnostic['start_sample']/rate,diagnostic['end_sample']/rate
            body.append(f'<p>疑点范围：{start:.3f}–{end:.3f}秒（完整录音时间）。ASR缺口不等于已确认漏读，请试听核对。</p>')
            body.append(f'<audio controls src="{esc(Path(audio).resolve().as_uri())}#t={start:.3f},{end:.3f}"></audio>')
            link(audio,'打开原录音核对')
        body.append('<p>识别不准可重新对齐或补入已确认的实测时间；确认需要重录时，在终端输入“重做整稿配音”。讲稿保留，后续分镜与画面重新制作，原录音和历史媒体保留。</p>')
    if checkpoint == 'narrative':
        options = _read(plan, 'narrative.options')
        brief = options.get('creative_brief', {})
        body.append(f'<p>核心问题：{esc(brief.get("central_question", ""))}</p>'
                    f'<p>传播目标：{esc(brief.get("communication_goal", ""))}</p>')
        for route in options.get('routes', []):
            body.append(f'<h2>{esc(route["id"])} · {esc(route["title"])}</h2>'
                        f'<p>{esc(route["rationale"])}</p><p>{esc(route["throughline"])}</p>'
                        '<ol>'+''.join(f'<li>{esc(beat)}</li>' for beat in route['narrative_arc'])+'</ol>')
        body.append('<h2>内容取舍</h2>')
        for item in options.get('content_selection', []):
            body.append(f'<p><strong>{esc(item["decision"])} · {esc(item["title"])}</strong>：{esc(item["reason"])}</p>')
        body.append('<p>在终端直接输入路线 ID，或输入“选择路线 ID”；需要调整时使用“导入路线 JSON路径”，或提交修改意见重新规划。</p>')
    elif checkpoint == 'facts':
        def readable(value):
            if isinstance(value, dict):
                return '<dl>'+''.join(f'<dt>{esc(k)}</dt><dd>{readable(v)}</dd>' for k,v in value.items())+'</dl>'
            if isinstance(value, list):
                return '<ul>'+''.join('<li>'+readable(v)+'</li>' for v in value)+'</ul>'
            return esc(value)
        body.append(readable(_read(plan, 'research.summary')))
        for path in [plan.source_bundle.paper_path, *plan.source_bundle.note_paths]:
            link(path, Path(path).name)
    elif checkpoint in {'script', 'storyboard'}:
        payload = _read(plan, 'narration.script' if checkpoint == 'script' else 'storyboard.master')
        audit, detail = {}, ''
        if checkpoint=='script' and current.get('status')=='blocked':
            draft,audit = _pending_script(plan,current)
            payload = draft or payload
            detail = current.get('error') or ''
            try:
                ref = Path(current.get('error_ref') or '')
                if ref.is_file() and ref.resolve().is_relative_to(Path(plan.runtime_layout.session_context_root).resolve()):
                    detail = json.loads(ref.read_text(encoding='utf-8')).get('detail') or detail
            except (OSError,ValueError,AttributeError):
                pass
            user_final=bool(current.get('script_import') or payload.get('production_quality',{}).get('human_authority'))
            body.append('<h2>用户定稿导入尚未完成，技术诊断见下方</h2>' if user_final else
                        '<h2>待修改草稿：尚未通过完整审核，不会开始配音</h2>')
            reason = ('正文以用户为准，不进行模型内容审核；请核对文件和版本诊断。' if user_final else
                      '本次请求在发送前因输入容量超限停止，尚未取得后续编辑或审核结果。'
                      if 'request_resource_limit' in detail else
                      '本次讲稿流程尚未完成，停止原因和审核意见保留在下方详情中。')
            body.append('<p>'+reason+'分镜将在正文确认、配音锁定后制作。</p>')
        if checkpoint=='script':
            text = payload.get('full_narration') or '\n\n'.join(r.get('narration','') for r in payload.get('script_outline',[]))
            body.append('<article style="white-space:pre-wrap">'+esc(text)+'</article>')
            body.append('<details><summary>运行与审核详情</summary>')
            if detail:
                body.append('<p>本次停止原因：<code>'+esc(detail)+'</code></p>')
            if audit:
                body.append('<h2>最近一次审核记录</h2><p>这是该草稿的审核记录，不等于本次停止原因或完整通过回执。</p>')
                if any(c.get('name')=='visual_load' for c in audit.get('evidence_checks',[])):
                    body.append('<p>这份历史记录含分镜意见；讲稿阶段尚未制作正式分镜，不能据此要求补画面或认定稿件已通过数学与语言审核。</p>')
                body.append('<p>'+esc(audit.get('summary',''))+'</p>')
                for check in audit.get('evidence_checks',[]):
                    if check.get('status')!='ok':
                        body.append('<p><strong>审核意见：</strong>'+esc(check.get('evidence',''))+'</p>')
                for check in audit.get('humanizer_review',{}).get('checks',[]):
                    if check.get('status')!='pass':
                        body.append('<p><strong>'+esc(check.get('id',''))+'：</strong>'+esc(check.get('reason',''))+'</p>')
                for check in audit.get('language_checks',[]):
                    if check.get('status')!='ok':
                        body.append('<p><strong>'+esc(check.get('segment_id',''))+'：</strong>'+esc(check.get('evidence',''))+'</p>')
            body.append('</details>')
        for index, row in enumerate(payload.get('script_outline', []) if checkpoint=='storyboard' else [], 1):
            sid = row['segment_id']
            body.extend([f'<h2>第{index}段 · {esc(sid)}</h2>', f'<p>{esc(row.get("narration", ""))}</p>'])
            if checkpoint == 'storyboard':
                choices = [c for c in payload.get('media_choices', []) if c['segment_id'] == sid]
                for choice in choices:
                    body.append(f'<p>画面工具：{esc(choice["renderer"])}；{esc(choice.get("reason", ""))}</p>')
                for beat in row.get('visual_beats', []):
                    body.append(f'<p>{esc(beat.get("start_seconds", ""))}–{esc(beat.get("end_seconds", ""))}秒：{esc(beat.get("action", ""))}</p>')
                for shot in payload.get('swiss_shots', []):
                    if shot['segment_id'] == sid:
                        body.append(f'<p>镜头 {esc(shot["shot_id"])}：{esc(shot.get("title", ""))}</p>')
    if checkpoint == 'audio' and (current.get('status') == 'blocked' or audio_review_error):
        diagnostic = {'detail':audio_review_error} if audio_review_error else _audio_diagnostic(plan,current)
        audio = diagnostic.get('audio_path') or current.get('audio_master')
        completed = bool(audio and Path(audio).is_file())
        heading = '音频审核依据已失效，不能批准' if audio_review_error else ('音轨已生成，流程尚未完成' if completed else '配音未完成，不能批准')
        body.append('<h2>'+heading+'</h2><p>'+esc(_audio_reason(diagnostic))+'</p>')
        if completed:
            body.append(f'<audio controls src="{esc(Path(audio).resolve().as_uri())}"></audio>')
            link(audio,'试听已有音轨（仅供复查）' if audio_review_error else '试听已生成的完整音轨（尚未批准）')
        report_path=Path(diagnostic.get('quality_path') or '')
        if report_path.is_file():
            report=json.loads(report_path.read_text(encoding='utf-8')).get('complete_take_review',{})
            labels={'suspected_speech_repetition':'疑似重复（ASR证据）','suspected_speech_omission':'疑似遗漏（ASR证据）',
                'dense_explanation_pace':'解释句信息输出偏密','dense_formula_pace':'公式口播偏赶',
                'fragmented_formula_speech':'公式内部长停顿','local_loudness_jump':'相邻语音响度落差',
                'insufficient_true_peak_headroom':'真峰值余量不足','flat_top_waveform_suspect':'局部平顶波形疑点'}
            for item in report.get('findings',[]):
                body.append(f'<p>{item["start_seconds"]:.2f}–{item["end_seconds"]:.2f}秒：'+esc(labels.get(item['issue'],item['issue']))+'</p>')
        if diagnostic.get('text'):
            body.append('<p><strong>相关口播文本：</strong>'+esc(diagnostic['text'])+'</p>')
        if diagnostic.get('segment_id'):
            body.append('<p>段落：'+esc(diagnostic['segment_id'])+'</p>')
        if isinstance(diagnostic.get('chunk_index'),int):
            body.append(f'<p>本段第{diagnostic["chunk_index"]+1}个配音块</p>')
        pair = diagnostic.get('quality',{}).get('previous_delivery_check',{})
        if pair.get('loudness_db') is not None:
            body.append(f'<p>最后候选与前块响度相差 {pair["loudness_db"]:.2f} dB（上限 6 dB）。</p>')
        link(diagnostic.get('log_path'), '打开候选测量与完整失败日志')
        body.append('<p>资料与讲稿的批准保留。'+('可在终端写“修改 全片配音”及具体意见，退回后按整稿重录；也可以定位到某段说明问题。' if audio_review_error else '修复后重开终端再继续；这里不会启动配音或调用模型。')+'</p>')
    elif checkpoint == 'audio':
        body.append('<p>请完整试听，检查发音、句间连贯、音色及语调；核对下列实测范围。输入“继续”即确认这些内容。显示的范围仍需结合试听核对，不代表逐词对齐。</p>')
        audio = current.get('audio_master')
        if audio:
            body.append(f'<audio controls src="{esc(Path(audio).resolve().as_uri())}"></audio>')
            link(audio, '用本地播放器打开完整音轨')
        timeline = json.loads(timeline_path(plan).read_text(encoding='utf-8'))
        body.append('<details><summary>分段音频与实测时间</summary>')
        for index, segment in enumerate(plan.segments, 1):
            span = timeline['segments'].get(segment.id)
            if span is None:
                body.append('<p>本段时间映射待补；可继续完整试听。</p>')
                continue
            body.append(f'<h2>第{index}段 · {esc(segment.title)}</h2>')
            link(span['audio_path'], '打开本段音频')
            body.append(f'<p>{esc(span["narration"])}</p>')
            for number, mark in enumerate(span['sentences'], 1):
                body.append(f'<p>范围{number}：{mark["start_seconds"]:.3f}–{mark["end_seconds"]:.3f}秒 · {esc(mark["text"])}</p>')
            if not span['sentences']:
                body.append('<p>未获得可验证的文字时间边界，不能猜测对齐。可回终端输入“修改 第N段 时间：0-3.5 | 3.5-7”，每个范围对应上文的一句（句号/问号/感叹号分句），秒数须来自试听。</p>')
        body.append('</details>')
    if checkpoint=='audio':
        reading_path=Path(plan.runtime_layout.project_context_dir)/'spoken-narration.json'
        if (reading_path.is_file() or (reading_path.parent/'spoken-reading-pending.json').is_file()) and not audio_review_error:
            from .production_assets import spoken_record
            reading=spoken_record(plan,include_pending=True)
            if (current.get('status')=='blocked' and reading.get('status')=='block'
                    and 'spoken_reading_audit_blocked' in str(current.get('error') or '')):
                body.append('<h2>口播转换的具体退回意见</h2>')
                for check in reading.get('audit',{}).get('checks',[]):
                    if check.get('status')=='block':
                        body.append('<p>'+esc(check.get('evidence',''))+'</p>')
                body.append('<p>回到终端输入“继续”会按这些意见定向修复，再交独立审核；通过前不会开始配音或批准旧结果。</p>')
            body.append('<details><summary>数学口播转换稿（API）</summary><p>'+esc(reading.get('candidate',{}).get('full_spoken_text',''))+'</p></details>')
    video = current.get('preview', {}).get('video')
    if video:
        body.append(f'<video controls style="max-width:100%" src="{esc(Path(video).resolve().as_uri())}"></video>')
        link(video, '用本地播放器打开视频')
    if current.get('targets'):
        body.append('<p>本轮段落：'+esc('、'.join(current['targets']))+'</p>')
    folder = Path(plan.runtime_layout.output_dir)/'review'
    folder.mkdir(parents=True, exist_ok=True)
    path = folder/f'{checkpoint}.html'
    path.write_text('<!doctype html><html lang="zh-CN"><meta charset="utf-8"><title>'+esc(label)+'</title><body style="max-width:960px;margin:40px auto;padding:20px;font:18px/1.7 sans-serif">'+''.join(body)+'</body></html>', encoding='utf-8')
    return path


def _target(plan, current, feedback, read):
    outline = _read(plan, 'narration.script').get('script_outline') or [
        {'segment_id': s.id, 'title': s.title} for s in plan.segments]
    titles = {s['segment_id']: s.get('title') or s.get('narration', '')[:24] for s in outline}
    matches = []
    for i, (sid, title) in enumerate(titles.items(), 1):
        if (re.search(r'(?<![A-Za-z0-9_-])'+re.escape(sid)+r'(?![A-Za-z0-9_-])', feedback)
                or title and title in feedback or f'第{i}段' in feedback
                or i <= 9 and '第'+'一二三四五六七八九'[i-1]+'段' in feedback):
            matches.append(sid)
    if len(matches) > 1:
        raise ValueError('一次只修改一个明确段落，请分别描述。')
    if matches:
        return matches[0]
    targets = current.get('targets', [])
    if len(targets) == 1:
        return targets[0]
    visual = current.get('action') in {'batch', 'repair', 'final', 'delivery'}
    shots = {s['shot_id']:s for s in current.get('shots', [])} if visual else {}
    options = targets or list(shots) or list(titles)
    if not options:
        raise ValueError('没有可选段落。请在修改意见中指定镜头编号，或在配音页指定整稿。')
    if len(options) == 1:
        return options[0]
    rate = None
    if shots and current.get('audio_master'):
        import wave
        try:
            with wave.open(str(current['audio_master']), 'rb') as audio:
                rate = audio.getframerate()
        except (OSError, EOFError, wave.Error):
            pass
    print('请选择要修改的镜头或段落。')
    for i, sid in enumerate(options, 1):
        shot = shots.get(sid, {})
        label = shot.get('title') or titles.get(sid, '')
        if rate and 'start_sample' in shot and 'end_sample' in shot:
            label += f"  {shot['start_sample']/rate:.1f}–{shot['end_sample']/rate:.1f} 秒"
        print(f'{i}. {sid}  {label}')
    choice = read('序号或编号（退出可稍后处理）> ').strip()
    if choice in options:
        return choice
    if choice.lower() in EXIT:
        return None
    if choice.isdigit() and 1 <= int(choice) <= len(options):
        return options[int(choice)-1]
    raise ValueError('未识别编号，未提交修改。')


def _confirm_audio(plan, binding):
    from .production_control import checkpoint_binding
    with project_lock(plan):
        state = load_control(plan)
        from .production_quality import require_audio_timing
        require_audio_timing(plan,_read(plan,'narration.script'))
        actual = checkpoint_binding(plan, 'audio')
        if (state['status'] != 'waiting_for_human' or state.get('checkpoint') != 'audio'
                or state['binding'] != binding or actual != binding):
            raise ValueError('成果已改变，请重新打开当前音频复查。')
        return state['binding']


class ProgressDisplay:
    """One child's Rich live screen; all view state expires when it closes."""

    def __init__(self, label, *, stream=None, part=None, shots=(), parts=None, project='', console=None,
                 completed_parts=()):
        from .progress_model import ProgressModel
        self.model = ProgressModel()
        from rich.console import Console
        from rich.progress import BarColumn, Progress, TextColumn
        from rich.table import Column
        from rich.text import Text
        from threading import RLock
        class MeasuredBarColumn(BarColumn):
            def render(self, task):
                return super().render(task) if task.fields.get('measured') else Text('—',style='dim')
        self.stream = stream or (console.file if console is not None else sys.stdout)
        self.console = console or Console(file=self.stream)
        self.tty = self.console.is_terminal and not self.console.is_dumb_terminal
        self.parts = tuple(parts or ('facts','narrative','script','audio','storyboard','batch','captions','final','delivery'))
        self.part = part or next((key for key,value in PARTS.items() if value==label), 'audio')
        self.label, self.state, self.project = label, 'started', self.clean(project)
        self.tasks, self.groups, self.resources = {}, {}, {}
        self.retries = {}
        self.catalog = {str(shot['shot_id']):dict(shot) for shot in shots}
        self.notices, self.raw_tail = deque(maxlen=2), deque(maxlen=24)
        self.started = self.part_started = self.last_note = time.monotonic()
        self.completed_parts, self.live, self._closed = set(completed_parts), None, False
        self.lock = RLock()
        self.progress = Progress(
            TextColumn('{task.fields[part]}', style='cyan', markup=False,table_column=Column('PART',no_wrap=True)),
            TextColumn('{task.fields[shot]}', markup=False,
                       table_column=Column('分镜 / 目标',min_width=16,max_width=46,overflow='ellipsis',no_wrap=True)),
            TextColumn('{task.description}', markup=False,
                       table_column=Column('当前子步骤',min_width=8,max_width=18,overflow='ellipsis',no_wrap=True)),
            TextColumn('{task.fields[status]}',table_column=Column('状态',no_wrap=True)),
            MeasuredBarColumn(bar_width=None,style='grey23 on grey23',complete_style='cyan on cyan',
                finished_style='green on green',pulse_style='yellow on dark_goldenrod',
                table_column=Column('进度',ratio=1,min_width=10)),
            TextColumn('{task.fields[counts]}',markup=False,table_column=Column('实测计数',no_wrap=True)),
            TextColumn('{task.fields[timing]}',style='dim',markup=False,table_column=Column('用时 / 剩余',no_wrap=True)),
            console=self.console,auto_refresh=False,expand=True)
        self.wide_columns = self.progress.columns
        self.compact_columns = (self.wide_columns[1],*self.wide_columns[2:6])
        self.narrow_columns = (
            TextColumn('{task.fields[compact_shot]}',markup=False,
                table_column=Column('分镜 / 目标',min_width=13,max_width=26,overflow='ellipsis',no_wrap=True)),
            TextColumn('{task.description}\n{task.fields[compact_status]}',markup=False,
                table_column=Column('步骤 / 状态',min_width=8,max_width=18,overflow='ellipsis',no_wrap=True)),
            *self.wide_columns[4:6])

    @staticmethod
    def clock(seconds):
        seconds = max(0,int(seconds))
        return f'{seconds//3600:02d}:{seconds//60%60:02d}:{seconds%60:02d}'

    @staticmethod
    def clean(value):
        from .execution_control import redact_log
        value = re.sub(r'\x1b\[[0-?]*[ -/]*[@-~]','',redact_log(str(value)))
        return ' '.join(''.join(char if unicodedata.category(char)!='Cc' else ' ' for char in value).split())

    @staticmethod
    def known(row):
        return (type(row.get('total')) in (float,int) and type(row.get('completed')) in (float,int)
                and math.isfinite(row['total']) and math.isfinite(row['completed']) and row['total']>0)

    def part_number(self, part=None):
        key = {'samples':'batch','repair':'batch'}.get(part or self.part,part or self.part)
        return self.parts.index(key)+1 if key in self.parts else 0

    def location(self, row):
        shot = row.get('shot_id')
        if not shot:return row.get('object_label') or PARTS.get(row.get('part', self.part), '制作任务')
        index,total = row.get('shot_index'),row.get('shot_total')
        number = f'分镜 {index:02d}/{total:02d}' if type(index) is int and type(total) is int else '分镜 '+shot
        title = row.get('shot_title') or shot
        return number if title == shot and number.endswith(' '+shot) else number+' · '+(shot+' · ' if title!=shot else '')+title

    def start(self):
        if self.tty and self.live is None:
            from rich.live import Live
            self.live = Live(console=self.console,screen=True,get_renderable=self.renderable,
                refresh_per_second=8,vertical_overflow='crop',redirect_stdout=False,redirect_stderr=False)
            self.live.start(refresh=True)

    def _task(self, event):
        key = event.get('execution_id') or event.get('trace_id') or event['task']
        if event['task'].startswith('render.') and not event.get('shot_id'):
            shot_id = event['task'][len('render.'):].rsplit('.',1)[0]
            event = {**self.catalog.get(shot_id,{'shot_id':shot_id}),**event}
        for name in ('shot_id','shot_title'):
            if name in event:event[name]=self.clean(event[name])
        previous = self.tasks.get(key)
        row = dict(previous or {'part':self.part,'started':time.monotonic()})
        step = event.get('step') or event['label']
        changed = previous is None or row.get('step')!=step or event.get('attempt',row.get('attempt'))!=row.get('attempt')
        if changed:
            row.pop('completed',None);row.pop('total',None)
            row.pop('tokens',None);row.pop('detail',None)
            row['step_started']=time.monotonic()
        row.update(event,step=step)
        row['updated_at']=time.monotonic()
        row.setdefault('part',self.part)
        if event.get('job_done'):row['job_done']=True
        elif event['state'] not in {'completed','failed'}:row['job_done']=False
        if event.get('job_done') or event['state'] in {'failed','paused'}:row['finished_at']=time.monotonic()
        else:row.pop('finished_at',None)
        if event.get('state')=='completed' and not event.get('job_done'):
            row['state']='checking'
        if previous is None:
            row['progress_id'] = self.progress.add_task(row['label'],total=None,
                part='',shot='',status='',counts='',timing='')
        total = row['total'] if self.known(row) else None
        done = min(total,max(0,row['completed'])) if total is not None else 0
        if changed:
            self.progress.reset(row['progress_id'],total=total,completed=done)
        else:
            self.progress.update(row['progress_id'],total=total,completed=done)
        self.tasks[key]=row
        return row

    def _finish_retries(self, key):
        counts = self.retries.pop(key, {})
        if sum(counts.values()) > 1:
            details = '、'.join(f'{reason} {count} 次' for reason, count in counts.items())
            self.stream.write(f'{key} · 返修汇总 · {details}\n')

    def update(self, line):
        now = time.monotonic()
        if line is None:
            if not self.tty and now-self.last_note>=30:
                self.stream.write(f'Part {self.part_number()}/{len(self.parts)} · {self.label} · '
                    f'已用 {self.clock(now-self.part_started)}；详细输出持续保存到日志\n')
                self.stream.flush();self.last_note=now
            return True
        prefix = '[manimind-progress] '
        if not line.startswith(prefix):
            safe = self.clean(line)
            if safe:self.raw_tail.append(safe)
            return True
        try:
            event = json.loads(line[len(prefix):])
            if not isinstance(event,dict) or not isinstance(event.get('label'),str) or not isinstance(event.get('task'),str):return True
        except ValueError:return True
        self.model.apply(event)
        for name in ('label','task','detail','shot_id','shot_title','part','step'):
            if name in event:event[name]=self.clean(event[name])
        for name in ('shot_index','shot_total','attempt','attempt_limit','tokens'):
            if name in event and (type(event[name]) is not int or event[name]<0):event.pop(name)
        if 'job_done' in event and type(event['job_done']) is not bool:event.pop('job_done')
        event.setdefault('state','progress')
        if not isinstance(event['state'],str):event['state']='progress'
        kind,state = event.get('kind'),event['state']
        with self.lock:
            if kind=='phase':
                part = event.get('action') or event.get('part') or self.part
                if not isinstance(part,str) or part not in {*self.parts,'samples','repair'}:return True
                if state=='started' and part!=self.part:
                    self.part_started=now
                self.part,self.label,self.state = part,event['label'],state
                if state=='completed':
                    self.completed_parts.add({'samples':'batch','repair':'batch'}.get(part,part))
            elif kind in {'task','request','operation'}:event=self._task(event)
            elif kind=='resources':self.resources=event
            elif kind=='group':self.groups[event['task']]=event
            else:self.notices.append(event['label']+(' · '+event['detail'] if event.get('detail') else ''))
            if not self.tty:
                key = event.get('shot_id') or str(event.get('object_id') or event['task'])
                if state == 'retrying':
                    reason = event.get('detail') or event['label']
                    reason = RETRY_REASONS.get(reason.partition(':')[0], reason)
                    event['detail'] = reason
                    counts = self.retries.setdefault(key, {})
                    counts[reason] = counts.get(reason, 0) + 1
                    if counts[reason] > 1:
                        return True
                elif state in {'completed','failed','cancelled'} and kind in {'task','artifact'}:
                    self._finish_retries(key)
                last = event.get('_logged_at',0)
                transition=state in {'started','completed','failed','queued','waiting_model','retrying'}
                if transition or now-last>=5:
                    verb={'started':'开始','completed':'完成','failed':'失败','queued':'排队','waiting_model':'等待模型',
                          'retrying':'自动返修','checking':'检查'}.get(state,'进度')
                    counts=f"{event['completed']:g}/{event['total']:g}{event.get('unit','项')}" if self.known(event) else event.get('detail','')
                    detail = str(counts) if state == 'retrying' else event['label']+(' · '+str(counts) if counts else '')
                    self.stream.write(f'Part {self.part_number(event.get("part"))}/{len(self.parts)} · '
                        f'{self.location(event)} · {verb} · {detail}\n')
                    self.stream.flush();event['_logged_at']=now
                self.last_note=now
        return True

    def lines(self):
        """Readable snapshot, also used by diagnostics and layout checks."""
        with self.lock:
            lines=[f'Part {self.part_number()}/{len(self.parts)} · {self.label} · 已用 {self.clock(time.monotonic()-self.part_started)}']
            for row in self.tasks.values():
                detail=f"{row['completed']:g}/{row['total']:g}{row.get('unit','项')}" if self.known(row) else row.get('detail','')
                state={'waiting_model':'等待模型','queued':'排队','failed':'失败','retrying':'自动返修',
                       'paused':'已暂停','checking':'步骤完成'}.get(row.get('state'),'已提交' if row.get('job_done') else '执行中')
                lines.append(self.location(row)+' · '+row['label']+' · '+state+' · '+str(detail))
            if self.resources:
                lines.append(f'本地渲染：运行 {self.resources.get("active",0)}/{self.resources.get("workers",0)} · 排队 {self.resources.get("queued",0)}')
            lines.extend(self.notices)
            return lines

    def renderable(self):
        from rich.console import Group
        from rich.panel import Panel
        from rich.text import Text
        now=time.monotonic()
        with self.lock:
            width=self.console.width
            self.progress.columns = (self.wide_columns if width>=140 else
                self.compact_columns if width>=90 else self.narrow_columns)
            header=Text.assemble(('ManiMind  ', 'bold cyan'),(self.project,'bold'),
                f'\nPART {self.part_number():02d} / {len(self.parts):02d}  ',(self.label,'bold white'),
                f'    已用 {self.clock(now-self.part_started)}')
            trail=Text('  ›  '.join(('✓ ' if name in self.completed_parts else '● ' if self.part_number(name)==self.part_number() else '')+
                PARTS.get(name,name) for name in self.parts) if self.console.width>=110 else
                f'已完成 {len(self.completed_parts)}/{len(self.parts)} 个 part · 当前 {self.label}',style='dim',overflow='fold')
            rows=list(self.tasks.values())
            rows.sort(key=lambda row: (0 if row.get('state')=='failed' else 4 if row.get('job_done') else
                3 if row.get('state') in {'queued','paused'} else 2 if row.get('state')=='waiting_model' else 1,
                -row.get('finished_at',0) if row.get('job_done') else row.get('shot_index',0),row['started']))
            limit=max(2,self.console.height-15 if self.console.width>=110 else (self.console.height-12)//2)
            visible={row['progress_id'] for row in rows[:limit]}
            for row in rows:
                task=next(task for task in self.progress.tasks if task.id==row['progress_id'])
                state=row.get('state','progress')
                text,colour = {'queued':('排队','dim'),'waiting_model':('等待模型','yellow'),
                    'failed':('失败','bold red'),'retrying':('自动返修','yellow'),
                    'checking':('步骤完成','cyan'),'paused':('已暂停','dim')}.get(state,('已提交','green') if row.get('job_done') else ('执行中','cyan'))
                if type(row.get('attempt')) is int:text+=f' {row["attempt"]}/{row.get("attempt_limit","—")}'
                counts = (f'{row["completed"]:g}/{row["total"]:g}{row.get("unit","项")} '
                          f'{min(100,max(0,row["completed"]/row["total"]*100)):.0f}%' if self.known(row)
                          else f'{row["tokens"]} 令牌（总量未知）' if row.get('tokens') is not None else '总量未知')
                if row.get('job_done'):
                    self.progress.update(task.id,total=1,completed=1)
                    counts='已完成'
                elif state in {'failed','paused','queued'} and not self.known(row):
                    self.progress.update(task.id,total=1,completed=0)
                    counts='尚未执行' if state!='failed' else '已停止'
                elif not self.known(row) and task.total is not None:
                    self.progress.reset(task.id,total=None,completed=0)
                remaining=task.time_remaining if self.known(row) and state not in {'failed','queued','waiting_model'} else None
                timing=self.clock(row.get('finished_at',now)-row.get('step_started',row['started']))+(' 余'+self.clock(remaining) if remaining is not None else '')
                index,total=row.get('shot_index'),row.get('shot_total')
                compact_shot=(f'{index:02d}/{total:02d} '+row['shot_id']
                    if row.get('shot_id') and type(index) is int and type(total) is int else row.get('shot_id','整稿 / 全片'))
                if row.get('shot_title'):compact_shot+='\n'+row['shot_title']
                self.progress.update(task.id,description=row['label'],visible=task.id in visible,
                    part=f'P{self.part_number(row.get("part")):02d}',shot=self.location(row),
                    compact_shot=compact_shot,compact_status=text,
                    status=f'[{colour}]{text}[/{colour}]',counts=counts,timing=timing,
                    measured=self.known(row))
            shots=[row for row in rows if row.get('shot_id')]
            stats=Text(f'本轮分镜任务：已提交 {sum(bool(row.get("job_done")) for row in shots)}/{len(shots)}'
                f'  ·  失败 {sum(row.get("state")=="failed" for row in shots)}',style='bold') if shots else Text('模型与配音总量未知时显示状态和用时',style='dim')
            if shots:stats.append(f'  ·  全片 {max(row.get("shot_total",0) for row in shots)} 镜')
            stats.append(f'  ·  等模型 {sum(row.get("state")=="waiting_model" for row in rows)}'
                         f'  ·  排队 {sum(row.get("state")=="queued" for row in rows)}')
            if self.resources:
                stats.append(f'    渲染 {self.resources.get("active",0)}/{self.resources.get("workers",0)}'
                             f' · 等资源 {self.resources.get("queued",0)}')
            table=self.progress.make_tasks_table(self.progress.tasks)
            table.show_header=True
            table.header_style='bold dim'
            body=[header,trail,Text(''),stats,table]
            body.append(Text('PART 是流程位置；进度条只表示当前子步骤的实测计数，不代表整片完成率。',style='dim'))
            if rows:
                last_update=max(row.get('updated_at',row['started']) for row in rows)
                body.append(Text('最近任务进展：'+self.clock(now-last_update)+' 前；等待期间不会虚增进度。',style='dim'))
            if len(rows)>limit:body.append(Text(f'另有 {len(rows)-limit} 项；当前显示失败项、活动项及最近完成项，完整过程保存在日志。',style='dim'))
            active=next((row for row in rows if not row.get('job_done') and row.get('state')!='failed' and row.get('detail')),None)
            if active:body.append(Text(self.location(active)+'：'+active['detail'],style='dim',overflow='ellipsis',no_wrap=True))
            body.extend(Text(notice,style='yellow') for notice in self.notices)
            body.append(Text('画面固定刷新 · 完整日志持续保存 · Ctrl+C 请求停止本轮执行',style='dim'))
            return Panel(Group(*body),border_style='red' if self.state=='failed' else 'cyan',padding=(1,1))

    def close(self):
        if self._closed:return
        self._closed=True
        for key in list(self.retries):
            self._finish_retries(key)
        self.stream.flush()
        if self.live is not None:
            self.live.stop();self.live=None
        if self.tty:
            self.console.print(f'Part {self.part_number()}/{len(self.parts)} · {self.label} · '
                +('已停止，详见下方错误' if self.state=='failed' else
                  '已请求停止，检查点保留' if self.state=='cancelled' else '本轮执行结束'),markup=False)



def failure_panel(summary, *, title, diagnostics=(), tail=()):
    """Render measured failures and recovery instructions without reading report paths."""
    from rich.console import Group
    from rich.panel import Panel
    from rich.table import Table
    from rich.text import Text
    from .execution_control import redact_log
    def text(value, style=''):
        return Text(redact_log(str(value)),style=style)
    context=summary.get('context') or {}
    body=[]
    if context.get('shot_id'):
        index,total=context.get('shot_index'),context.get('shot_total')
        number=f'分镜 {index:02d}/{total:02d}' if type(index) is int and type(total) is int else '分镜'
        body.append(text(number+' · '+str(context['shot_id'])+' · '+str(context.get('shot_title','')),'bold'))
    body.append(text(summary.get('message','当前步骤失败'),'bold red'))
    from .failure import FAILURE_LABELS
    category=summary.get('category','unknown')
    body.append(text('错误分类：'+FAILURE_LABELS.get(category,category)+' ('+category+')','bold'))
    body.append(text('异常类型：'+str(summary.get('error_type','未知')),'dim'))
    if summary.get('reason'):body.append(text('具体原因：'+str(summary['reason'])))
    checks=summary.get('checks') or []
    if checks:
        table=Table('失败位置','检测项','实测值','要求',expand=True,header_style='bold',show_lines=True)
        labels={'text_units':'画面文字量','paper_fraction':'暖纸背景占比','off_palette_fraction':'偏离色板占比',
                'small_word_count':'过小标签数'}
        for issue in checks[:6]:
            position=f"{issue['time_seconds']:g} 秒" if type(issue.get('time_seconds')) in (float,int) else '当前候选'
            for metric in issue.get('metrics') or ([issue] if 'metric' in issue else []):
                key=metric.get('metric','检测失败')
                table.add_row(text(position),text(labels.get(key,key)),text(metric.get('actual','—'),'red'),
                    text(str(metric.get('comparison',''))+' '+str(metric.get('threshold','—'))))
        body.append(table)
        for issue in checks[:3]:
            lines=issue.get('ocr_lines') or []
            if lines:
                body.append(text('该帧文字：'+'；'.join(str(row.get('text','')) for row in lines[:3])[:360]))
    elif tail:
        body.append(text('最近工具输出：\n'+'\n'.join(tail[-8:])[-1800:],'dim'))
    paths=list(dict.fromkeys([*(summary.get('reports') or []),*diagnostics]))
    for path in paths:
        if path:body.append(text('诊断文件：'+str(path),'cyan'))
    body.append(text('下一步：'+str(summary.get('next_step','修复上述原因后输入继续。')),'bold yellow'))
    return Panel(Group(*body),title=text(title,'bold red'),border_style='red',padding=(1,1))


def _run_part(plan, manifest, session_id, command, *, shown=None):
    from .console_controller import ConsoleController
    controller = ConsoleController(manifest, session_id, plan=plan)
    folder = Path(plan.runtime_layout.session_context_root)/sanitize_identifier(session_id)
    folder.mkdir(parents=True, exist_ok=True)
    log = folder/'console-execution.log'
    current = shown or status(plan)
    print('开始处理。完整日志：'+str(log))
    master=_read(plan,'storyboard.master') or {}
    shots=master.get('shots') or [{'shot_id':segment.id,'title':segment.title} for segment in plan.segments]
    catalog=[{'shot_id':shot['shot_id'],'shot_title':shot.get('title',shot['shot_id']),
        'shot_index':index+1,'shot_total':len(shots)} for index,shot in enumerate(shots)]
    controller.model.reconcile(controller.with_stages(current))
    parts = [row['key'] for row in controller.model.stages()]
    display = ProgressDisplay(PARTS.get(current.get('action'),'制作中'),part=current.get('action'),
        project=plan.title,shots=catalog,parts=parts,
        completed_parts=[row['checkpoint'] for row in current.get('approvals',[])])
    display.model = controller.model
    display.tty = False
    try:
        display.start()
        result = controller.execute(command, shown=current, on_output=display.update).returncode
        current=status(plan)
        failed=bool(result) or current['status']=='blocked'
        if failed:display.state='failed'
    except KeyboardInterrupt:
        display.state='cancelled'
        display.close()
        print('本轮执行已停止；合格片段和检查点已保留，可稍后恢复。')
        raise
    except Exception as exc:
        display.state='failed'
        display.close()
        metadata=getattr(exc,'metadata',None)
        exc.metadata={**(metadata if isinstance(metadata,dict) else {}),'log_path':str(log)}
        raise
    finally:
        display.close()

    if failed and current['status']!='blocked':
        from .failure import failure_summary
        summary=dict(current.get('failure') or failure_summary(RuntimeError(
            current.get('error_message') or (display.raw_tail[-1] if display.raw_tail else f'执行进程退出码 {result}'))))
        summary.setdefault('reason',current.get('error_message',''))
        display.console.print(failure_panel(summary,title=f'Part {display.part_number()}/{len(parts)} · {display.label}',
            diagnostics=[current.get('error_ref'),str(log)],tail=list(display.raw_tail)))
    return current


def _request_details(pending):
    clean=ProgressDisplay.clean
    identity=pending.get('identity') or {}
    state={'sent':'发送已登记，完整结果未确认','unknown':'完整结果未确认'}.get(pending['status'],pending['status'])
    print(f"请求 {pending['attempt_id']} · "+('费用记录' if pending.get('kind')=='cost' else '执行结果')+' · '+clean(state))
    print('任务：'+clean(identity.get('task_id','未知'))+' · '+clean(identity.get('recipe','')))
    print('发送时间：'+clean(pending.get('created_at','未知'))+' · 原会话：'+clean(pending.get('session_id','')))
    print('路由：'+clean(pending.get('route') or '未知')+' · 模型：'+clean(pending.get('model') or '未知'))
    transport=pending.get('transport') or {}
    for key,label in (('endpoint','服务地址'),('phase','最后通信阶段'),('http_status','HTTP 状态'),
                      ('request_id','供应商请求 ID'),('response_bytes_received','已接收响应字节'),
                      ('error_type','原异常类型')):
        if transport.get(key) is not None:print(label+'：'+clean(transport[key]))
    print('operation_id='+pending['operation_id']+'\nrequest_hash='+pending['request_hash'])
    if pending['status'] in {'sent','unknown'}:
        print('本地没有确认完整结果；HTTP 200 或零响应字节均不能证明供应商未执行。')


def _request_list(current):
    rows=[*current.get('pending_requests',[]),*current.get('unsettled_requests',[])]
    if not rows:
        print('没有待核对请求或待登记账单。')
    for row in rows:
        identity=row.get('identity') or {}
        print(f"请求 {row['attempt_id']} · "+('费用待登记' if row.get('kind')=='cost' else '结果未确认')+
              ' · '+ProgressDisplay.clean(identity.get('task_id','未知任务'))+
              ' · '+ProgressDisplay.clean(identity.get('recipe','')))
    if rows:print('输入“请求详情 编号”查看证据，或“请求对账 编号”交互处理；也兼容“请求对账 JSON路径”。')
    return rows


def _reconcile_interactive(plan, current, session_id, read, attempt='', *, submit_command=None):
    """Collect an explicit decision; the existing command owns validation and writes."""
    from .production_control import command as submit
    rows = [*current.get('pending_requests', []), *current.get('unsettled_requests', [])]
    if not attempt and len(rows) != 1:
        _request_list(current)
    if not rows:return
    if 'reconcile_request' not in current.get('available_actions',[]):
        raise ValueError('当前有任务执行，请先停止本轮执行后再对账。')
    def ask(prompt):
        value=read(prompt+'（返回取消） > ').strip()
        return None if value.lower() in EXIT or value in {'返回','取消',''} else value
    selected=attempt or (str(rows[0]['attempt_id']) if len(rows)==1 else ask('请求编号'))
    if selected is None:return
    pending=next((row for row in rows if str(row['attempt_id'])==selected),None)
    if pending is None:raise ValueError('未知待核对请求编号：'+selected)
    _request_details(pending)
    if pending.get('kind') == 'cost':
        choice = '4'
    else:
        print('1 认领供应商完整响应（原始 JSON 文件）\n2 已向供应商确认未执行\n'
              '3 结果无法确认，接受可能重复收费并允许重试\n4 只登记账单')
        choice=ask('选择处理方式 1/2/3/4')
        if choice is None:return
    resolutions={'1':'response_received','2':'not_executed','3':'retry_authorized','4':'settle_cost'}
    if choice not in resolutions:raise ValueError('处理方式必须是 1、2、3 或 4。')

    data={key:pending[key] for key in ('attempt_id','operation_id','request_hash')}
    data['resolution']=resolutions[choice]
    if choice=='1':
        path=ask('供应商原始响应 JSON 路径')
        if path is None:return
        data['response']=json.loads(Path(path.strip(chr(34))).read_text(encoding='utf-8-sig'))
    if choice=='3':
        confirmation=ask('原请求可能已执行并计费。输入“接受重复费用”确认')
        if confirmation!='接受重复费用':
            print('未确认重复费用，未保存处置。')
            return
        data['accept_duplicate_cost']=True
    if choice=='4':
        amount=ask('账单金额（非负数）')
        if amount is None:return
        currency=ask('账单币种'+('，原币种 '+pending['currency'] if pending.get('currency') else '，如 CNY/USD'))
        if currency is None:return
        data['settlement']={'cost':float(amount),'currency':currency}
    evidence=ask('填写供应商记录、账单编号或本次处置依据')
    if evidence is None:return
    data['evidence']=evidence
    if submit_command is not None:
        submit_command('reconcile_request', current, **data)
    else:
        submit(plan,action='reconcile_request',checkpoint_id=current['checkpoint_id'],
            target_version=current['target_version'],session_id=session_id,**data)
    print('账单已登记；请求执行状态不变。' if choice=='4' else '对账决定已保存；输入“继续”后再恢复制作。')
    print('没有发送新请求或批准制作。')


def _console_help(current):
    print('状态（status） / 阶段 阶段名 / 历史 阶段名 / 退出')
    if current.get('pending_requests') or current.get('unsettled_requests'):
        print('请求列表 / 请求详情 编号 / 请求对账 编号')
    if current.get('error_ref'):
        print('诊断 / 日志')
    if current['status'] == 'complete' and current.get('delivery'):
        print('播放成片 / 打开归档')
    if current['status']=='waiting_for_human' and current.get('checkpoint')=='narrative':
        print('输入路线 ID 确认，或输入“导入路线 JSON路径”。')
    elif current['status']=='waiting_for_human':
        print('查看重新打开成果，继续表示批准当前版本。')
    elif current['status']!='complete':
        print('继续开始或恢复执行。')
    if 'return' in current.get('available_actions', []) and (current.get('checkpoint') or current.get('feedback') or
                                                           current.get('action') != 'facts'):
        print('修改 具体意见，例如“修改 s05 标签太小”。提交后将启动返工。')
    if 'import_script' in current.get('available_actions',[]):
        print('编辑讲稿 / 导入讲稿 [路径]。改稿会使后续录音与画面需要重做。')
    if 'realign' in current.get('available_actions',[]):
        print('重新对齐 / 更新时间 JSON路径，只更新时间，保留录音。')


def run_console(manifest: Path, session_id: str, *, read=None, open_file=None, run_part=None):
    read = read or input
    if open_file is None:
        open_file = os.startfile if os.name == 'nt' else lambda p: None
    manifest = manifest.resolve()
    plan = load_project_plan(manifest)
    from .console_controller import ConsoleController
    controller = ConsoleController(manifest, session_id, plan=plan)
    if run_part is None:
        def run_part(p, path, session, child_command):
            expected = controller.expected_snapshot
            controller.expected_snapshot = None
            return _run_part(p, path, session, child_command, shown=expected)
    print(f'ManiMind · {plan.title}')
    shown = None
    hints_shown = None  # Terminal-only display cache; never production state.
    failure_shown = None  # Current error reference only; reset on terminal restart.
    state_shown = None
    current = None
    initial = None
    audio_review_error = None
    try:
        while True:
            reused = initial is not None and initial is current
            current = initial or status(plan)
            initial = None
            fresh = controller.can_use_script(current)
            if controller.needs_brief(current):
                if fresh:
                    print('从资料开始，或输入“使用讲稿 Markdown路径”直接审阅已有讲稿。')
                question = read('本期视频要回答的核心问题（退出可取消） > ').strip()
                if question.lower() in EXIT or not question:
                    return
                if question.startswith('使用讲稿 '):
                    try:
                        initial = controller.use_script(current, question[5:])
                    except (OSError, ValueError, RuntimeError) as exc:
                        print(str(exc))
                    continue
                if question.lower() in {'帮助', '?', 'help', '状态', 'status'}:
                    print('请填写核心问题和传播目标。'+('也可以使用已有讲稿。' if fresh else ''))
                    initial = current
                    continue
                goal = read('希望观众看完后理解什么（退出可取消） > ').strip()
                if goal.lower() in EXIT or not goal:
                    return
                controller.set_brief(current, question, goal)
                plan = controller.plan
                continue
            delivered=False
            request_blocked=bool(current.get('blocking_requests')) or (
                bool(current.get('pending_requests')) and 'request_result_unknown' in str(current.get('error') or ''))
            state_signature=(current['status'],current.get('action'),current.get('checkpoint'),
                             current.get('checkpoint_id'),current.get('target_version'))
            show_state=state_signature!=state_shown
            state_shown=state_signature
            correspondence_error = current['status']=='blocked' and 'shot_audio_text_correspondence_required' in str(current.get('error') or '')
            if show_state and current['status'] == 'running':
                print('上一轮尚在执行或被中断。继续会检查项目锁，并按原账本恢复。')
            waiting = current['status'] == 'waiting_for_human'
            # Transient reader state only: never migrate a stale receipt or
            # rebind its audio just because the console was reopened.
            if not reused:
                audio_review_error = None
            if waiting:
                if not reused:
                    try:
                        if current['checkpoint'] == 'audio':
                            prepare_audio_review(plan)
                    except (OSError,ValueError,RuntimeError) as exc:
                        audio_review_error = str(exc)
                    page = review_page(plan, current, audio_review_error=audio_review_error)
                    signature = (current.get('binding'), current.get('samples_verified'), page.read_bytes())
                    if signature != shown:
                        print(('音频审核依据已失效，请提交修改意见或退出。' if audio_review_error else
                               f'请复查{PARTS[current["checkpoint"]]}。')+f'\n本地成果：{page}')
                        try:
                            open_file(str(page))
                        except OSError:
                            print('请双击上面的文件在本地打开。')
                        shown = signature
            elif current['status'] == 'complete':
                if any(t['id']=='package.delivery' and t['status']=='completed' for t in current.get('task_results',[])):
                    delivered=True
                    archive=(current.get('delivery') or {}).get('archive',{}).get('path')
                    if archive and shown!='delivered':print('成品归档：'+archive)
                    if shown != 'delivered':
                        print('已交付。'+('成果目录：'+plan.runtime_layout.output_dir if not archive else ''))
                        if current.get('pending_requests'):
                            print('有历史请求结果待核对，未影响已完成的交付。')
                        shown = 'delivered'
                elif show_state:print('最终成片已批准；输入“继续”导出正式交付。')
            else:
                if show_state and current['status'] not in {'blocked', 'running'}:
                    print('准备开始：'+PARTS.get(current['action'], current['action']))
                    if fresh:
                        print('已有讲稿可输入“使用讲稿 Markdown路径”。')
                failure_signature=(current.get('error_ref'),current.get('error_message'),current.get('error'))
                if current['status']=='blocked' and failure_signature!=failure_shown:
                    from rich.console import Console
                    from .failure import failure_summary
                    summary=current.get('failure') or failure_summary(RuntimeError(current.get('error_message') or current.get('error') or 'unknown'))
                    if summary.get('human_action_required') is False:
                        print(f"{PARTS.get(current['action'],current['action'])}已暂停。{summary['message']}")
                        print('输入“继续”重试当前步骤，输入“诊断”查看详情。')
                    else:
                        Console().print(failure_panel(summary,title=PARTS.get(current['action'],current['action'])))
                        if current.get('error_ref'):print('完整诊断：'+str(current['error_ref']))
                    failure_shown=failure_signature
                if not reused and current['status']=='blocked' and (current['action'] in {'script','audio'} or correspondence_error):
                    page = review_page(plan,current)
                    signature = page.read_bytes()
                    if signature != shown:
                        if current['action']=='audio' or correspondence_error:
                            diagnostic = _audio_diagnostic(plan,current)
                            print(('正文与音频对应检查：' if correspondence_error else '配音停止原因：')+_audio_reason(diagnostic))
                            if diagnostic.get('text'):
                                print('目标句：'+diagnostic['text'])
                            if correspondence_error:
                                print('核对范围：完整录音与讲稿' if diagnostic.get('shot_id')=='complete_narration' else
                                      '疑点镜头：'+str(diagnostic.get('shot_id','')))
                                print('待核对口播：'+diagnostic.get('unmatched_spoken_text',''))
                                print('确认需要重录时输入“重做整稿配音”；讲稿保留，后续分镜与画面重新制作，原录音和历史媒体保留。')
                            print(f'本地失败说明：{page}')
                        else:
                            print(('用户定稿导入未完成，技术诊断：' if current.get('script_import') else
                                   '讲稿流程停止，草稿与诊断：')+str(page))
                        try:
                            open_file(str(page))
                        except OSError:
                            pass
                        shown = signature
                if show_state and 'truncated' in (current.get('error') or ''):
                    print('模型服务未返回完整回答；输入继续可重新请求，历史用量保留。')
            hints_signature=(current['status'],current.get('action'),current.get('checkpoint'),
                             current.get('checkpoint_id'),current.get('target_version'),audio_review_error,
                             tuple((r['attempt_id'],r['status'],r.get('kind')) for r in
                                   [*current.get('pending_requests',[]),*current.get('unsettled_requests',[])]))
            show_hints=hints_signature!=hints_shown
            if show_hints and waiting and current['checkpoint']=='audio':
                print(('当前不能批准：'+audio_review_error if audio_review_error else
                       '请先完整试听，确认发音、句间连贯、音色、语调及实测时间范围。输入“继续”确认后进入分镜制作。'))
            if show_hints and current.get('action') == 'audio' and 'realign' in current.get('available_actions',[]):
                print('也可输入“重新对齐”或“更新时间 <JSON路径>”，只更新时间，保留录音。')
            if show_hints and request_blocked:
                rows = current.get('blocking_requests') or current['pending_requests']
                print(f"上次请求结果未知。输入“请求对账 {rows[0]['attempt_id']}”核对，确认前不会重复发送。")
            elif show_hints and current.get('pending_requests') and not delivered:
                print('账本另有待核对记录。输入“请求列表”查看。')
            manuscript=None
            if show_hints and waiting and current['checkpoint'] == 'narrative':
                options = _read(plan, 'narrative.options')
                print('\n'.join(r['id']+'：'+r['title'] for r in options['routes']))
                print('输入路线 ID 确认并写稿，也可输入“修改 具体意见”。')
            if 'import_script' in current.get('available_actions',[]) and current.get('action') == 'script':
                manuscript,manuscript_base=_editable_script(plan,current)
                if show_hints:
                    print(f'可亲自修改讲稿：{manuscript}\n输入“编辑讲稿”打开文件；保存后输入“导入讲稿”。正文以你为准，模型不再审核或改写。')
                    print('讲稿确认后输入“继续”开始配音。')
            hints_shown=hints_signature
            prompt=('播放成片 / 打开归档 / 帮助 / 退出 > ' if delivered else
                    '请求对账 编号 / 帮助 / 退出 > ' if request_blocked else
                    '路线 ID / 帮助 / 退出 > ' if waiting and current['checkpoint']=='narrative' else
                    '继续（批准当前版本）/ 修改 具体意见 / 帮助 / 退出 > ' if waiting else
                    ('继续（开始）' if fresh else '继续（恢复执行）')+' / 帮助 / 退出 > ')
            while True:
                answer = read(prompt).strip()
                if answer.lower() in EXIT:
                    return
                if answer.lower() in {'帮助','help','?'}:
                    _console_help(current)
                elif answer:
                    break
            try:
                if answer.lower() in {'状态','status'}:
                    initial = status(plan)
                    state_label={'ready':'待开始','running':'执行中','blocked':'已暂停',
                        'waiting_for_human':'等待你确认','complete':'已完成','cancelled':'已停止'}.get(initial['status'],initial['status'])
                    print(f"{plan.title} · {state_label} · {PARTS.get(initial['action'],initial['action'])}")
                    continue
                if answer.startswith('使用讲稿 '):
                    initial = controller.use_script(current, answer[5:])
                    continue
                if delivered and answer in {'播放成片','打开归档'}:
                    controller.model.snapshot = current
                    open_file(controller.view_path('delivery', 'movie' if answer == '播放成片' else None))
                    initial = current
                    continue
                if answer.startswith('阶段 ') or answer.startswith('历史 '):
                    from .progress_model import STAGES
                    name = answer.split(' ', 1)[1].strip()
                    part = next((key for key, label in STAGES.items() if name in {key, label}), None)
                    if part is None:raise ValueError('阶段名称：'+'、'.join(STAGES.values()))
                    history = answer.startswith('历史 ')
                    result = controller.observe(part, tab='history-tab' if history else 'results-tab', history_all=history)
                    print(result['text']['history' if history else 'work'])
                    initial = current
                    continue
                if answer in {'查看','诊断','日志'}:
                    path=(page if answer=='查看' and waiting else
                          review_page(plan,current,audio_review_error=audio_review_error) if answer=='查看' else
                          Path(current.get('error_ref') or '') if answer=='诊断' else
                          Path(plan.runtime_layout.session_context_root)/sanitize_identifier(current.get('session_id') or session_id)/'console-execution.log')
                    if not path.is_file():raise ValueError('当前没有可打开的'+answer+'文件。')
                    print(str(path));open_file(str(path))
                    initial = current
                    continue
                if answer=='请求列表':
                    _request_list(current)
                    initial = current
                    continue
                if answer.startswith('请求详情 '):
                    selected=answer.removeprefix('请求详情 ').strip()
                    row=next((r for r in [*current.get('pending_requests',[]),*current.get('unsettled_requests',[])]
                              if str(r['attempt_id'])==selected),None)
                    if row is None:raise ValueError('未知待核对请求编号：'+selected)
                    _request_details(row)
                    initial = current
                    continue
                if answer=='请求对账' or answer.startswith('请求对账 ') and answer.removeprefix('请求对账 ').strip().isdigit():
                    _reconcile_interactive(plan,current,session_id,read,answer.removeprefix('请求对账').strip(),
                                           submit_command=controller.submit)
                    continue
                if waiting and current['checkpoint'] == 'narrative':
                    route_ids = [route['id'] for route in _read(plan, 'narrative.options')['routes']]
                    choice = answer.removeprefix('选择路线').strip() if answer.startswith('选择路线') else answer
                    matches = [route_id for route_id in route_ids if choice == route_id]
                    if not matches:
                        matches = [route_id for route_id in route_ids if choice == re.split(r'[_-]', route_id, maxsplit=1)[0]]
                    if len(matches) == 1:
                        answer = '选择路线 ' + matches[0]
                    elif len(matches) > 1:
                        raise ValueError('路线 ID 不唯一：'+choice+'；请输入完整 ID：'+'、'.join(matches)+'。')
                    elif answer.startswith('选择路线') or (re.fullmatch(r'[A-Za-z]\d*', answer) and answer.lower() not in CONTINUE):
                        raise ValueError('未知路线 ID：'+answer+'；可选：'+'、'.join(route_ids)+'。')
                if answer.startswith('请求对账 '):
                    from .production_control import RECONCILIATION_FIELDS
                    path = Path(answer.removeprefix('请求对账 ').strip().strip(chr(34)))
                    payload=json.loads(path.read_text(encoding='utf-8-sig'))
                    if not isinstance(payload,dict):raise ValueError('对账文件必须是 JSON 对象。')
                    if payload.keys() - RECONCILIATION_FIELDS:
                        raise ValueError('对账文件含不支持的字段，请输入“请求对账 编号”交互填写。')
                    controller.submit('reconcile_request', current, **payload)
                    print('对账决定已保存；没有发送新请求或批准制作。输入继续后再恢复。')
                    continue
                if answer.startswith('选择路线') or answer.startswith('导入路线 '):
                    if not waiting or current['checkpoint'] != 'narrative':
                        raise ValueError('当前不在叙事路线审批点。')
                    payload = ({'route_id': answer.removeprefix('选择路线').strip()}
                        if answer.startswith('选择路线') else json.loads(Path(
                            answer.removeprefix('导入路线 ').strip().strip(chr(34))).read_text(encoding='utf-8-sig')))
                    if not isinstance(payload, dict) or set(payload) - {'route_id', 'route', 'content_selection'}:
                        raise ValueError('路线文件只接受route_id、route和content_selection。')
                    controller.submit('approve', current, **payload)
                    initial = run_part(plan, manifest, session_id, 'run-to-review')
                    continue
                if answer.lower() in CONTINUE and manuscript is not None and current.get('action') == 'script':
                    from .production_control import script_for_editing
                    if manuscript.read_bytes().decode('utf-8-sig') != script_for_editing(plan,current)['full_narration']:
                        answer = '导入讲稿'
                if answer=='编辑讲稿':
                    path,_ = _editable_script(plan,current)
                    target = str(path.resolve())
                    if os.name == 'nt' and open_file is os.startfile:
                        try:
                            open_file(target, 'edit')
                        except OSError:
                            import subprocess
                            subprocess.Popen(['notepad.exe', target])
                    else:
                        open_file(target)
                    print('已请求编辑器打开：'+target)
                    continue
                if answer=='导入讲稿' or answer.startswith('导入讲稿 '):
                    if manuscript is None and 'import_script' in current.get('available_actions', []):
                        manuscript, manuscript_base = _editable_script(plan,current)
                    if manuscript is None:
                        raise ValueError('当前尚无可编辑的完整讲稿，请等待讲稿停点。')
                    path=(Path(answer.removeprefix('导入讲稿 ').strip().strip(chr(34)))
                          if answer.startswith('导入讲稿 ') else manuscript)
                    controller.submit('import_script', current,
                        base_sha256=manuscript_base,text=path.read_bytes().decode('utf-8-sig'))
                    initial = run_part(plan,manifest,session_id,'run-to-review')
                    continue
                if answer=='重新对齐':
                    controller.expected_snapshot = current
                    initial = run_part(plan,manifest,session_id,'production-realign')
                    continue
                if answer.startswith('更新时间 '):
                    path=Path(answer.removeprefix('更新时间 ').strip().strip(chr(34)))
                    controller.submit('update_timing', current, **json.loads(path.read_text(encoding='utf-8-sig')))
                    continue
                if answer.lower() in CONTINUE:
                    if delivered:
                        print('交付已完成，可直接播放成片。')
                        initial = current
                        continue
                    if request_blocked:
                        print('请先核对上次请求的结果。')
                        initial = current
                        continue
                    if waiting and current['checkpoint'] == 'narrative':
                        print('请明确输入“选择路线 ID”或导入修改后的路线，系统不会代选。')
                        continue
                    if waiting and current['checkpoint']=='script' and manuscript is not None:
                        if manuscript.read_bytes().decode('utf-8-sig')!=_read(plan,'narration.script')['full_narration']:
                            print('检测到尚未导入的讲稿修改，请先输入“导入讲稿”，确认你的版本后再继续。')
                            continue
                    if audio_review_error:
                        print('旧音频不能批准或继续制作。请提交音频修改意见，或输入“退出”。')
                        continue
                    binding = current.get('binding')
                    if waiting and current['checkpoint'] == 'audio':
                        binding = _confirm_audio(plan, binding)
                    command = controller.continue_command(current, binding=binding,
                        listening_checks={'whole_recording': True} if current.get('checkpoint') == 'audio' else None)
                    initial = run_part(plan, manifest, session_id, command)
                elif answer.startswith('修改 ') or answer == '重做整稿配音':
                    answer = answer.removeprefix('修改 ').strip()
                    checkpoint = current.get('checkpoint') if waiting else current['action']
                    checkpoint = {'repair':'batch', 'samples':'storyboard', 'delivery':'final'}.get(checkpoint, checkpoint)
                    if answer == '重做整稿配音':
                        checkpoint = 'audio'
                    if audio_review_error and ('时间：' in answer or '时间:' in answer):
                        raise ValueError('审核依据已失效，不能只修改时间范围来沿用旧音频；请提交配音退回意见。')
                    whole_audio = checkpoint == 'audio' and any(word in answer for word in ('全片','整稿','完整配音','整条音轨'))
                    shot = sid = None
                    if checkpoint in {'batch','final'}:
                        segment_ids = {row['segment_id'] for row in controller.script_blocks()}
                        shot = controller.feedback_shot(current, answer, segment_ids=segment_ids)
                    if checkpoint in {'audio','batch','final'} and not (whole_audio or shot):
                        sid = _target(plan, current, answer, read)
                        if sid is None:
                            return
                    if checkpoint == 'audio' and sid and controller.time_feedback(sid, answer, current):
                        print('时间已保存。请复查后输入继续。')
                        continue
                    if not shot and sid and checkpoint in {'batch','final'}:
                        if any(s['shot_id'] == sid for s in current.get('shots', [])):
                            shot, sid = sid, None
                        else:
                            master = _read(plan, 'storyboard.master')
                            shots = [s for s in master.get('swiss_shots', []) if s['segment_id']==sid]
                            shot = controller.feedback_shot({'shots':shots}, answer, segment_ids=segment_ids)
                    rework_preview(plan, checkpoint, sid, shot, include_work=False)
                    print('本轮修改：'+(shot or sid or PARTS[checkpoint])+('；保留讲稿和音轨。' if checkpoint in {'batch','final'} else '。'))
                    controller.submit('return', current, checkpoint=checkpoint, reason=answer, segment_id=sid, shot_id=shot)
                    initial = run_part(plan, manifest, session_id, 'run-to-review')
                else:
                    print('未识别命令。输入“帮助”查看操作，提交修改请用“修改 具体意见”。')
                    initial = current
            except (ValueError, RuntimeError, OSError) as exc:
                from .execution_control import redact_log
                print('操作未完成：'+redact_log(str(exc)))
    except (EOFError, KeyboardInterrupt):
        print('\n已退出；检查点和已完成成果保留。')


def _editable_script(plan, current):
    """Export an edit copy once; reopening never overwrites the user's file."""
    from .console_controller import editable_script
    return editable_script(plan, current)
