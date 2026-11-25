"""Optional Textual UI. Execution lives in a bounded CLI child, not UI state."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys

from textual import work
from textual.app import App, ComposeResult
from textual.containers import Horizontal, VerticalScroll
from textual.widgets import Button, Checkbox, Footer, Header, Input, Select, Static, TextArea

from .main import _build_plan_model_from_manifest
from .production_control import status, decide, save_timeline, load_control, rework_preview, LISTENING_CHECKS


class ProductionConsole(App):
    TITLE = 'ManiMind 制作终端'
    CSS = '''
    Screen { layout: vertical; }
    #summary { height: auto; padding: 1; }
    #body { height: 1fr; }
    #work, #artifacts { width: 1fr; height: 1fr; }
    #feedback { height: 4; }
    #timeline { height: 12; }
    #listening-checks { height: 3; }
    #actions, #advanced-actions { height: 3; }
    #actions Button, #advanced-actions Button { min-width: 12; margin-right: 1; }
    #error, #impact { height: auto; padding: 0 1; }
    '''

    def __init__(self, manifest: Path, session_id: str):
        super().__init__()
        self.manifest, self.session_id = manifest.resolve(), session_id
        self.plan = _build_plan_model_from_manifest(manifest)
        self.process: subprocess.Popen | None = None
        self.log_handle = None
        self.last_state = None

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static(id='summary')
        with Horizontal(id='body'):
            with VerticalScroll():
                yield Static('本轮工作、累计用量与费用')
                yield TextArea(read_only=True,id='work')
            with VerticalScroll():
                yield Static('当前产物')
                yield TextArea(read_only=True,id='artifacts')
        yield Select([(s.title,s.id) for s in self.plan.segments],value=self.plan.segments[0].id,id='segment')
        yield Input(placeholder='HTML物理镜头ID（可选）',id='shot')
        yield Static('返工只影响所选镜头/段落、相邻切点和后续审核；事实/讲稿修改会使对应下游失效。',id='impact')
        yield TextArea(placeholder='描述必须修改的问题及需要保留的内容',id='feedback')
        yield Static('音频检查点：编辑当前段句子/关键词时间JSON；保存后再试听确认。',id='timeline-label')
        yield TextArea(id='timeline')
        with Horizontal(id='listening-checks'):
            for key,label in zip(LISTENING_CHECKS,('已核对发音','句间连贯','音色一致','语调自然')):
                yield Checkbox(label,id='listen-'+key)
        with Horizontal(id='actions'):
            yield Button('继续',id='continue',variant='primary')
            yield Button('返工',id='return')
            yield Button('样片',id='samples')
            yield Button('打开',id='open')
            yield Button('整片试听',id='open-audio')
        with Horizontal(id='advanced-actions'):
            yield Button('修正时间标记',id='return-timing')
            yield Button('保存时间标记',id='save-timeline')
            yield Button('停止新增任务',id='stop')
        yield Static(id='error')
        yield Footer()

    def on_mount(self):
        self.refresh_state()
        self.load_timeline()
        self.set_interval(.5,self.refresh_state)

    def selected_segment(self) -> str:
        value = self.query_one('#segment',Select).value
        return value if isinstance(value,str) else self.plan.segments[0].id

    def refresh_state(self):
        try:
            current = status(self.plan)
            signature = json.dumps(current,sort_keys=True,ensure_ascii=False)
            if signature == self.last_state:
                return
            self.last_state = signature
            editing=current.get('checkpoint')=='audio' and current['status']=='waiting_for_human'
            self.query_one('#timeline').display=editing
            self.query_one('#timeline-label').display=editing
            self.query_one('#listening-checks').display=editing
            if editing and getattr(self,'listening_binding',None)!=current['binding']:
                for key in LISTENING_CHECKS:self.query_one('#listen-'+key,Checkbox).value=False
                self.listening_binding=current['binding']
            self.query_one('#summary',Static).update(
                f"阶段：{current.get('checkpoint',current['action'])}  状态：{current['status']}  "
                f"新账本发送：{current['costs']['sends']}  未知费用尝试：{current['costs']['unknown_cost_attempts']}  "
                f"历史未计量追踪：{current['costs'].get('legacy_unmetered_traces',0)}\n"
                '事实与方向 → 通稿 → 音频 → 分镜/样片 → 分批粗剪 → 最终成片；项目预算可选')
            self.query_one('#work',TextArea).load_text(json.dumps(
                {'work_list':current['work_list'],'costs':current['costs']},ensure_ascii=False,indent=2))
            from .production_control import _read
            checkpoint = current.get('checkpoint')
            payload = (_read(self.plan,'research.summary') if checkpoint=='facts' else
                       _read(self.plan,'narration.script') if checkpoint=='script' else
                       _read(self.plan,'storyboard.master') if checkpoint=='storyboard' else current.get('preview',{}))
            self.query_one('#artifacts',TextArea).load_text(json.dumps(payload,ensure_ascii=False,indent=2))
            error=current.get('error') or ''
            reference=current.get('error_ref')
            if reference and Path(reference).is_file():
                error=json.loads(Path(reference).read_text(encoding='utf-8')).get('detail',error)[:2000]
            self.query_one('#error',Static).update(error)
            self.refresh_impact()
        except (OSError,ValueError,RuntimeError) as exc:
            self.query_one('#error',Static).update(str(exc))

    def load_timeline(self):
        from .audio_timeline import timeline_path
        path = timeline_path(self.plan)
        if path.exists():
            span = json.loads(path.read_text(encoding='utf-8'))['segments'].get(self.selected_segment(),{})
            self.query_one('#timeline',TextArea).load_text(json.dumps(
                {k:span.get(k,[] if k!='confirmed' else False) for k in ('sentences','bookmarks','confirmed')},
                ensure_ascii=False,indent=2))

    def on_select_changed(self,event: Select.Changed):
        if self.is_mounted:
            self.load_timeline()
            self.refresh_impact()

    def on_input_changed(self,event: Input.Changed):
        if self.is_mounted and event.input.id=='shot':
            self.refresh_impact()

    def refresh_impact(self):
        current=load_control(self.plan)
        checkpoint=current.get('checkpoint') if current['status']=='waiting_for_human' else current['action']
        checkpoint={'repair':'batch','samples':'storyboard','delivery':'final'}.get(checkpoint,checkpoint)
        try:
            preview=rework_preview(self.plan,checkpoint,
                self.selected_segment() if checkpoint in {'audio','batch','final'} else None,
                self.query_one('#shot',Input).value.strip() or None)
            target=preview['physical_shot'] or ', '.join(preview['segment_targets'])
            totals=preview['work_list']['totals']
            impact=('该镜媒体、相邻切点、段落预览、变更镜头审核及最终审核' if checkpoint in {'batch','final'}
                    else ' → '.join(preview['affected']))
            self.query_one('#impact',Static).update(
                f"返工目标：{target}；影响：{impact}。本轮生成发送上限 {totals['max_sends']}，"
                f"最大输出 {totals['max_output_tokens']} token；后续审核另在清单中列出。")
        except (ValueError,KeyError,OSError) as exc:
            self.query_one('#impact',Static).update('返工目标需修正：'+str(exc))

    def request_stop(self):
        path = Path(self.plan.runtime_layout.project_context_dir)/'stop-requested'
        path.parent.mkdir(parents=True,exist_ok=True)
        path.write_text('Stop admitting new paid requests; allow the in-flight request to settle.',encoding='utf-8')

    def on_unmount(self):
        if self.process and self.process.poll() is None:
            self.request_stop()

    @work(exclusive=True)
    async def execute_child(self,command: str):
        if self.process and self.process.poll() is None:
            return
        root = Path(self.plan.runtime_layout.project_context_dir)
        root.mkdir(parents=True,exist_ok=True)
        from .bootstrap import sanitize_identifier
        log = Path(self.plan.runtime_layout.session_context_root)/sanitize_identifier(self.session_id)/'console-execution.log'
        log.parent.mkdir(parents=True,exist_ok=True)
        with log.open('a',encoding='utf-8') as handle:
            flags = subprocess.CREATE_NO_WINDOW if os.name=='nt' else 0
            self.process = subprocess.Popen([sys.executable,'-m','manimind.main',command,str(self.manifest),
                '--session-id',self.session_id],stdout=handle,stderr=handle,creationflags=flags)
            await asyncio.to_thread(self.process.wait)
        self.refresh_state()
        self.load_timeline()

    async def on_button_pressed(self,event: Button.Pressed):
        try:
            button = event.button.id
            current = load_control(self.plan)
            if button=='stop':
                self.request_stop()
                return
            if button in {'open','open-audio'}:
                path = (current.get('preview') or {}).get('video')
                if button=='open-audio':
                    path=current.get('audio_master')
                from .audio_timeline import timeline_path
                if button=='open' and current.get('checkpoint')=='audio' and timeline_path(self.plan).exists():
                    path = json.loads(timeline_path(self.plan).read_text(encoding='utf-8'))['segments'][self.selected_segment()]['audio_path']
                if not path or not Path(path).is_file():
                    raise ValueError('没有当前可播放产物')
                if os.name=='nt':
                    os.startfile(str(Path(path).resolve()))
                else:
                    subprocess.Popen(['open' if sys.platform=='darwin' else 'xdg-open',str(Path(path).resolve())])
                return
            if self.process and self.process.poll() is None:
                raise RuntimeError('当前任务执行中；可请求停止新增任务')
            if button=='save-timeline':
                payload = json.loads(self.query_one('#timeline',TextArea).text)
                save_timeline(self.plan,self.selected_segment(),payload['sentences'],payload.get('bookmarks',[]),payload.get('confirmed',False))
            elif button=='samples':
                self.execute_child('samples')
            elif button=='return-timing':
                decide(self.plan,self.session_id,decision='return',checkpoint='audio',timing_only=True,
                    reason=self.query_one('#feedback',TextArea).text or '人工修正句子/关键词时间标记')
                self.execute_child('run-to-review')
            elif button=='return':
                checkpoint = current.get('checkpoint') if current['status']=='waiting_for_human' else current['action']
                checkpoint={'repair':'batch','samples':'storyboard','delivery':'final'}.get(checkpoint,checkpoint)
                visual = checkpoint in {'batch','final'}
                decide(self.plan,self.session_id,decision='return',checkpoint=checkpoint,
                    reason=self.query_one('#feedback',TextArea).text,
                    segment_id=self.selected_segment() if visual or checkpoint=='audio' else None,
                    shot_id=self.query_one('#shot',Input).value.strip() or None)
                self.execute_child('run-to-review')
            elif button=='continue':
                if current['status']=='waiting_for_human' and current.get('checkpoint')=='storyboard' and not current.get('samples_verified'):
                    self.execute_child('samples')
                    return
                if current['status']=='waiting_for_human':
                    decide(self.plan,self.session_id,decision='approve',listening_checks={
                        key:self.query_one('#listen-'+key,Checkbox).value for key in LISTENING_CHECKS})
                self.execute_child('finalize' if load_control(self.plan)['status']=='complete' else 'run-to-review')
            self.refresh_state()
        except (OSError,ValueError,RuntimeError) as exc:
            self.query_one('#error',Static).update(str(exc))


def run_console(manifest: Path, session_id: str) -> None:
    ProductionConsole(manifest,session_id).run()
