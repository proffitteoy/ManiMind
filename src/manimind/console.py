"""Persistent Textual workbench; production ownership lives in ConsoleController."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import time

from textual import work
from textual.app import App, ComposeResult
from textual.containers import Horizontal, HorizontalScroll, Vertical, VerticalScroll
from textual.widgets import (Button, Checkbox, Collapsible, DataTable, Footer, Header,
                             Input, OptionList, Select, Static, TabbedContent, TabPane, TextArea)
from textual.widgets.option_list import Option

from .console_controller import ConsoleController, editable_script
from .progress_model import STAGES, STATE_LABELS
from .workflow import load_project_plan


class ObjectTable(DataTable):
    def __init__(self, on_cursor_move, **kwargs):
        self._on_cursor_move = on_cursor_move
        super().__init__(**kwargs)

    def watch_cursor_coordinate(self, old_coordinate, new_coordinate):
        super().watch_cursor_coordinate(old_coordinate, new_coordinate)
        if self.is_mounted and old_coordinate.row != new_coordinate.row:
            self._on_cursor_move(self)


class ProductionConsole(App):
    TITLE = 'ManiMind 制作工作台'
    BINDINGS = [('ctrl+c', 'stop_or_exit', '停止 / 退出'), ('ctrl+q', 'stop_or_exit', '退出'),
                ('f2', 'current_stage', '当前执行'), ('f5', 'continue_production', '继续 / 确认'), ('f6', 'toggle_details', '详情'),
                ('f7', 'all_history', '阶段历史'), ('f8', 'switch_theme', '深浅色')]
    CSS = '''
    Screen { layout: vertical; }
    #summary { height: auto; max-height: 5; padding: 0 1; }
    #manuscript-status { height: auto; max-height: 3; padding: 0 1; }
    #stage { height: 3; }
    #main { height: 1fr; min-height: 5; }
    #stage-nav { width: 25; height: 1fr; border-right: solid $primary; }
    #workspace { width: 1fr; }
    #view-title { height: auto; max-height: 4; padding: 0 1; text-style: bold; }
    #objects { height: 40%; min-height: 3; }
    #view-tabs { height: 1fr; }
    TabPane { padding: 0; }
    TextArea { height: 1fr; }
    #decision, #error, #impact { height: auto; max-height: 4; padding: 0 1; }
    #decision { color: $accent; text-style: bold; }
    #error { color: $error; }
    #review-controls { height: auto; max-height: 45%; }
    #advanced { height: auto; max-height: 70%; }
    #advanced-scroll { height: auto; max-height: 24; }
    #feedback, #timeline, #reconcile-evidence { height: 6; }
    #actions, #advanced-actions, #file-actions { height: 3; }
    Button { min-width: 12; margin-right: 1; }
    #listening-checks { height: 3; }
    #brief-pane { height: auto; }
    .field-label { height: auto; }
    '''

    def __init__(self, manifest: Path, session_id: str):
        super().__init__()
        self.manifest, self.session_id = manifest.resolve(), session_id
        self.plan = load_project_plan(manifest)
        self.controller = ConsoleController(self.manifest, session_id, plan=self.plan)
        self.shown_state = {}
        self.view_stage = None
        self.selected_object = None
        self.history_all = self.narrow_details = False
        self.launching = False
        self._submitting = False
        self.pending_exit = False
        self._display_run_id = None
        self._nav_signature = self._table_signature = None
        self._draft_states = {}
        self._feedback_context = None
        self._refreshing = False
        self._observer = ConsoleController(self.manifest, session_id, plan=self.plan)
        self._observing = False
        self._view_key = None
        self._view_text = {}
        self._script_blocks = []

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static(id='summary', markup=False)
        yield Select([(label, key) for key, label in STAGES.items()], id='stage', prompt='选择查看阶段', allow_blank=False)
        with Horizontal(id='main'):
            yield OptionList(id='stage-nav')
            with Vertical(id='workspace'):
                yield Static(id='view-title', markup=False)
                yield ObjectTable(self.on_object_cursor_moved, id='objects', cursor_type='row', zebra_stripes=True)
                with TabbedContent(id='view-tabs'):
                    with TabPane('成果', id='results-tab'):
                        yield Static(id='manuscript-status', markup=False)
                        yield TextArea(read_only=True, id='work')
                    with TabPane('详情与历史', id='history-tab'):
                        yield TextArea(read_only=True, id='history')
                    with TabPane('模型 / 工具 / 费用', id='requests-tab'):
                        yield TextArea(read_only=True, id='requests')
                    with TabPane('产物', id='artifacts-tab'):
                        yield TextArea(read_only=True, id='artifacts')
                    with TabPane('数据流', id='flow-tab'):
                        yield TextArea(read_only=True, id='flow')
        yield Static(id='decision', markup=False)
        with VerticalScroll(id='review-controls'):
            with Vertical(id='brief-pane'):
                yield Input(placeholder='本期视频要回答的核心问题', id='brief-question')
                yield Input(placeholder='希望观众理解什么', id='brief-goal')
                yield Button('保存创作目标', id='save-brief')
            yield Select([], prompt='明确选择叙事路线后继续', id='narrative-route')
            with Horizontal(id='listening-checks'):
                yield Checkbox('已完整试听并整体认可本次录音', id='listen-whole_recording')
        with Collapsible(title='修改、导入与请求核对', id='advanced', collapsed=True):
            with VerticalScroll(id='advanced-scroll'):
                yield Select([(s.title, s.id) for s in self.plan.segments], prompt='选择要修改的段落', id='segment')
                yield Input(placeholder='独立镜头 ID（可选；反馈中也可直接写镜头 ID）', id='shot')
                yield Static(id='impact', markup=False)
                yield TextArea(placeholder='中文修改意见，支持换行；写明目标和需要保留的内容', id='feedback')
                yield Button('提交修改', id='return')
                yield Input(placeholder='讲稿 Markdown / 路线 JSON 文件路径', id='import-path')
                with HorizontalScroll(id='file-actions'):
                    yield Button('编辑讲稿', id='edit-script')
                    yield Button('导入路线', id='import-route')
                yield Select([(s.title, s.id) for s in self.plan.segments],
                             value=self.plan.segments[0].id if self.plan.segments else Select.NULL, id='timing-segment')
                yield Static('实测时间 JSON：当前段 sentences / bookmarks / confirmed，或集中 ranges / entries。',
                             id='timeline-label')
                yield TextArea(id='timeline')
                with HorizontalScroll(id='advanced-actions'):
                    yield Button('保存时间标记', id='save-timeline')
                    yield Button('重新对齐', id='return-timing')
                    yield Button('代表样片', id='samples')
                    yield Button('整片试听', id='open-audio')
                yield Select([], prompt='选择待核对请求', id='pending-request')
                yield Select([('认领供应商完整响应', 'response_received'), ('供应商确认未执行', 'not_executed'),
                              ('允许重试', 'retry_authorized'), ('仅登记账单', 'settle_cost')],
                             prompt='选择核对方式', id='resolution')
                yield Input(placeholder='供应商原始响应 JSON 路径（认领响应时必填）', id='response-path')
                yield Input(placeholder='账单金额（仅登记账单时填写）', id='settlement-amount')
                yield Input(placeholder='账单币种，如 CNY / USD', id='settlement-currency')
                yield Checkbox('接受原请求可能已执行并重复收费', id='duplicate-cost')
                yield TextArea(placeholder='供应商记录、账单编号或处置依据', id='reconcile-evidence')
                yield Button('保存请求核对', id='reconcile')
        with HorizontalScroll(id='actions'):
            yield Button('继续', id='continue', variant='primary')
            yield Button('使用已有讲稿', id='use-script')
            yield Button('导入讲稿', id='import-script')
            yield Button('播放成片', id='play', variant='primary')
            yield Button('打开成果', id='open')
            yield Button('查看制作记录', id='records')
            yield Button('停止', id='stop')
        yield Static(id='error', markup=False)
        yield Footer()

    def on_mount(self):
        for name in ('stage', 'main', 'brief-pane', 'narrative-route', 'listening-checks', 'advanced',
                     'continue', 'import-script', 'use-script', 'stop', 'open', 'play', 'records'):
            self.query_one('#'+name).display = False
        self.query_one(Footer).display = False
        self.apply_width(self.size.width)
        self.query_one('#summary', Static).update(self.plan.title+' · 正在读取已保存的进度…')
        self.query_one('#continue', Button).disabled = True
        self.refresh_state()
        self._refresh_timer = self.set_interval(.5, self.poll_progress)

    def poll_progress(self):
        # Keep active edits responsive. A delivered project only needs occasional file checks.
        if self.shown_state.get('status') == 'complete' and not (self.launching or self.controller.running):
            if time.monotonic() < getattr(self, '_next_archive_check', 0):
                return
            self._next_archive_check = time.monotonic()+2
        self.refresh_state()

    def apply_width(self, width):
        self.query_one('#stage-nav').display = width >= 120
        self.query_one('#stage').display = bool(self.shown_state) and width < 120
        narrow = width < 80
        if getattr(self, '_narrow', None) != narrow or getattr(self, '_column_width', None) != width:
            self._narrow = narrow
            self._column_width = width
            table = self.query_one('#objects', DataTable)
            self._table_signature = None
            table.clear(columns=True)
            available = max(20, width-(25 if width >= 120 else 0)-(4 if narrow else 10))
            columns = (('对象', .34), ('工作 / 状态', .66)) if narrow else (
                ('对象', .25), ('当前工作', .25), ('状态', .14), ('测量', .24), ('用时', .12))
            for label, ratio in columns:
                table.add_column(label, width=max(4, int(available*ratio)))

    def on_resize(self, event):
        if self.is_mounted:
            self.apply_width(event.size.width)
            self.render_stage()

    def selected_segment(self):
        value = self.query_one('#segment', Select).value
        return value if isinstance(value, str) else None

    def selected_timing_segment(self):
        value = self.query_one('#timing-segment', Select).value
        return value if isinstance(value, str) else self.selected_segment()

    def refresh_state(self):
        if not self.query('#summary'):
            return
        if not self._observing:
            tabs = self.query_one('#view-tabs', TabbedContent)
            rework = None if self.query_one('#advanced', Collapsible).collapsed else self.rework_target()
            self.observe_state(self.view_stage, self.selected_object, tabs.active, self.history_all, rework)
        if self.shown_state and (self.launching or self.controller.running or self.controller.model.snapshot.get('writer_active')):
            self.render_state()

    @work(group='observations', exclusive=False)
    async def observe_state(self, part, object_id, tab, history_all, rework):
        if self._observing:
            return
        self._observing = True
        try:
            observer = self._observer
            observer.plan = self.plan
            observer.running, observer.run_id = self.controller.running, self.controller.run_id
            result = await asyncio.to_thread(observer.observe, part, object_id, tab, history_all, rework)
            if not self.is_mounted:
                return
            if (result['model'] is None and result['key'] == self._view_key
                    and result['text'] == self._view_text and not self.shown_state.get('writer_active')):
                return
            self.shown_state = result['current']
            if result['model'] is not None:
                if self.view_stage == self.controller.model.active_stage and self._feedback_context is None:
                    if self.view_stage != result['model'].active_stage:
                        self.view_stage = None
                        self.selected_object = None
                if result['model'].run_id != self.controller.model.run_id and result['model'].run_id != self.controller.run_id:
                    self.controller.returncode = None
                    self.controller.last_stopped = False
                self.controller.model = result['model']
                self.controller._view_plan = result['view_plan']
            if result['script'] is not None:
                self._script_blocks = result['script']
            self._view_key, self._view_text = result['key'], result['text']
            self.render_state()
        except (OSError, ValueError, RuntimeError, KeyError) as exc:
            self.show_error(exc)
        finally:
            self._observing = False

    def render_state(self):
        if self._refreshing or not self.shown_state or not self.query('#summary'):
            return
        self._refreshing = True
        try:
            self.controller.plan = self.plan
            current = self.shown_state
            model = self.controller.model
            self.query_one(Footer).display = True
            self.query_one('#main').display = True
            self.query_one('#stage').display = self.size.width < 120
            self.query_one('#advanced').display = True
            if self._display_run_id != model.run_id:
                self._display_run_id = model.run_id
                self.selected_object = None
                self.history_all = False
                self._table_signature = None
                if getattr(self, '_error_run_id', None) != model.run_id:
                    self.query_one('#error', Static).update('')
                self.query_one('#shot', Input).value = ''
            if self.view_stage is None:
                self.view_stage = model.active_stage
            stages = model.stages()
            if self.view_stage not in {row['key'] for row in stages}:
                self.view_stage = model.active_stage if model.active_stage in {row['key'] for row in stages} else stages[0]['key']
            nav_signature = [(r['key'], r['status']) for r in stages]
            if self._nav_signature != nav_signature:
                self._nav_signature = nav_signature
                options = [(r['label']+' · '+r['status'], r['key']) for r in stages]
                chooser = self.query_one('#stage', Select)
                chooser.set_options(options)
                chooser.value = self.view_stage if self.view_stage in dict(nav_signature) else stages[0]['key']
                nav = self.query_one('#stage-nav', OptionList)
                nav.clear_options()
                nav.add_options([Option(label, id=key) for label, key in options])
                nav.highlighted = [r['key'] for r in stages].index(chooser.value)
            local_run = self.launching or self.controller.running
            busy = local_run or current['writer_active'] or self._submitting
            delivered = current['status'] == 'complete' and bool(current.get('delivery'))
            archived = delivered and bool(current.get('delivery_paths'))
            at_current = self.view_stage == model.active_stage
            self.query_one('#stop').display = local_run
            self.query_one('#stop').disabled = not local_run or self.controller.stopping
            self.query_one('#play').display = archived and self.view_stage in {'delivery', 'final'}
            self.query_one('#records').display = delivered and self.view_stage == 'delivery'
            self.query_one('#open').display = archived if self.view_stage == 'delivery' else not (
                self.view_stage == 'final' and archived)
            mode = ('正在停止，等待生产进程退出' if self.controller.stopping else '执行中' if busy else
                    '已停止' if self.controller.last_stopped else
                    '需要处理' if self.controller.returncode not in (None, 0) else
                    '等待审阅' if current['status'] == 'waiting_for_human' else
                    '已暂停' if current['status'] == 'blocked' else '可恢复' if current['status'] == 'running' else
                    '交付记录已保存，本地复核需要处理' if current.get('delivery_issue') else
                    '已交付' if current['status'] == 'complete' and current.get('delivery') else '待开始')
            active = ', '.join(r['label'] for r in stages if r['status'] == '活动中') or STAGES.get(model.active_stage, '')
            activity_label = '正在执行' if busy else '当前阶段'
            elapsed = model.run_seconds()
            clock = ('尚无生产运行记录' if elapsed is None else
                     f"{'运行用时' if busy else '最近运行用时'} {elapsed:.0f} 秒")
            if busy and (current.get('display_run_id') is None or current.get('display_run_id') != model.run_id):
                clock = '等待当前运行观测'
            ready = len(current.get('ready_shots', []))
            total = len(current.get('shots', []))
            progress = f' · 镜头就绪 {ready}/{total}' if total else ''
            action = current.get('action')
            activity = ('正在修复选定镜头' if action == 'repair' else '正在制作代表样片' if action == 'samples' else '')
            summary = f'{self.plan.title} · {mode}'
            if not delivered or busy:
                summary += f' · {activity_label}：{active}{progress}\n'+(activity+' · ' if activity else '')+clock
            self.query_one('#summary', Static).update(summary)
            manuscript=current.get('manuscript') or {}
            manuscript_view=self.query_one('#manuscript-status',Static)
            manuscript_view.display=bool(manuscript) and self.view_stage == 'script'
            manuscript_view.update(manuscript.get('message',''))
            script = self._script_blocks
            segment_options = [(row.get('title') or row['narration'][:24] or row['segment_id'], row['segment_id']) for row in script]
            if segment_options != getattr(self, '_segment_options', None):
                self._segment_options = segment_options
                for name in ('segment', 'timing-segment'):
                    chooser = self.query_one('#'+name, Select)
                    previous = chooser.value
                    chooser.set_options(segment_options)
                    chooser.value = previous if previous in {key for _, key in segment_options} else Select.NULL
            narrative = current.get('narrative_options')
            route = self.query_one('#narrative-route', Select)
            route.display = bool(narrative) and at_current and not busy
            if narrative and getattr(self, 'narrative_checkpoint', None) != current['checkpoint_id']:
                route.set_options([(r['title'], r['id']) for r in narrative['routes']])
                route.value = Select.NULL
                self.narrative_checkpoint = current['checkpoint_id']
            audio = current['status'] == 'waiting_for_human' and current.get('checkpoint') == 'audio'
            self.query_one('#listening-checks').display = audio and at_current and not busy
            if audio and getattr(self, 'listening_binding', None) != current.get('binding'):
                self.query_one('#listen-whole_recording', Checkbox).value = False
                self.listening_binding = current.get('binding')
            fresh = bool(current.get('can_use_script')) and not busy
            brief = not busy and self.controller.needs_brief(current)
            self.query_one('#brief-pane').display = brief and at_current
            self.query_one('#use-script').display = fresh and (at_current or self.view_stage == 'script')
            actions = current['available_actions']
            for button, action in [('return', 'return'), ('save-timeline', 'update_timing'), ('return-timing', 'realign'),
                                   ('import-script', 'import_script'), ('reconcile', 'reconcile_request')]:
                self.query_one('#'+button, Button).disabled = busy or action not in actions
            for name in ('timeline', 'timeline-label', 'timing-segment', 'save-timeline', 'return-timing'):
                self.query_one('#'+name).display = 'update_timing' in actions
            self.query_one('#samples', Button).display = current.get('checkpoint') == 'storyboard'
            self.query_one('#samples', Button).disabled = busy
            self.query_one('#open-audio').display = current.get('audio_status', {}).get('status') == 'valid'
            self.query_one('#import-route', Button).display = route.display
            self.query_one('#import-path').display = fresh or route.display or 'import_script' in actions
            for name in ('impact', 'feedback', 'return'):
                self.query_one('#'+name).display = not fresh
            if fresh and self.view_stage == 'script':
                self.query_one('#open').display = False
            checkpoint, _, _ = self.rework_target()
            available_checkpoints = {current.get('checkpoint'),
                {'repair':'batch', 'samples':'storyboard', 'delivery':'final'}.get(current.get('action'), current.get('action')),
                *(row['checkpoint'] for row in current.get('approvals', []))}
            if current.get('facts_binding'):
                available_checkpoints.add('facts')
            self.query_one('#return', Button).disabled = busy or 'return' not in actions or checkpoint not in available_checkpoints
            self.query_one('#return', Button).label = '提交'+STAGES.get(checkpoint, '当前对象')+'修改'
            self.query_one('#edit-script', Button).display = self.view_stage == 'script' and not fresh
            self.query_one('#file-actions').display = route.display or self.query_one('#edit-script').display
            self.query_one('#advanced-actions').display = any(self.query_one('#'+name).display for name in
                ('save-timeline', 'return-timing', 'samples', 'open-audio'))
            self.query_one('#segment').display = bool(segment_options) and checkpoint in {'audio', 'batch', 'final'}
            self.query_one('#shot').display = checkpoint in {'storyboard', 'batch', 'final'}
            primary = self.query_one('#continue', Button)
            primary.display = not delivered and not brief
            primary.disabled = busy or brief or delivered or not at_current or not any(a in actions for a in ('continue', 'approve'))
            checkpoint = current.get('checkpoint')
            stale_manuscript=manuscript.get('matches') is False and (
                checkpoint=='script' or current.get('action')=='audio')
            blockers=current.get('blocking_requests') or []
            needs_route = bool(narrative) and not isinstance(route.value, str)
            needs_listen = audio and not self.query_one('#listen-whole_recording', Checkbox).value
            primary.disabled = primary.disabled or (not blockers and (stale_manuscript or needs_route or needs_listen))
            self.query_one('#import-script', Button).display = (self.view_stage == 'script' or stale_manuscript) and (
                'import_script' in actions or stale_manuscript)
            next_label = ({'narrative': '确认路线并写稿', 'script': '确认讲稿并配音',
                           'audio': '确认试听并规划', 'final': '确认成片并交付'}.get(checkpoint, '确认当前结果并继续')
                          if current['status'] == 'waiting_for_human' else
                          ('恢复' if current['status'] in {'running', 'blocked'} else '开始')+STAGES.get(model.active_stage, '当前生产'))
            primary.label = ('执行中' if busy else 'F2 回到当前生产' if not at_current else
                f"处理请求 {blockers[0]['attempt_id']}" if blockers else
                '先导入最新讲稿' if stale_manuscript else next_label)
            failure = current.get('failure') or {}
            self.query_one('#decision', Static).update(
                '正在保存决定…' if self._submitting else
                '正在停止，请等待执行进程退出。' if self.controller.stopping else
                '' if busy or delivered else
                '按 F2 返回当前阶段。' if not at_current else
                f"尚未开始配音。请求 {blockers[0]['attempt_id']} 结果未知，核对前不会重发。" if blockers else
                '尚未开始配音。请先导入已保存的讲稿修改。' if stale_manuscript else
                '填写创作目标，或直接使用已有讲稿。保存后由你决定何时开始。' if brief and fresh else
                '请填写创作目标。保存后由你决定何时开始。' if brief else
                '请先选择一条叙事路线。' if needs_route else
                '请完整试听录音，认可后勾选下方选项。' if needs_listen else
                '确认后将按当前讲稿配音。' if current['status']=='waiting_for_human' and checkpoint=='script' else
                failure.get('message', '制作已暂停。') + (' '+failure.get('next_step', '') if
                    failure.get('human_action_required') else ' 可在详情中查看原因。')
                    if current['status'] == 'blocked' else '')
            pending = [*current.get('pending_requests', []), *current.get('unsettled_requests', [])]
            self.query_one('#advanced', Collapsible).title = ('已有讲稿' if fresh else
                '修改、导入与请求核对' if pending else '修改与导入')
            pending_signature = [(str(r['attempt_id']), r['status'], r.get('kind')) for r in pending]
            if pending_signature != getattr(self, '_pending_signature', None):
                self._pending_signature = pending_signature
                self.query_one('#pending-request', Select).set_options(
                    [(f"{r['attempt_id']} · {'费用待登记' if r.get('kind') == 'cost' else '结果待核对'}", str(r['attempt_id'])) for r in pending])
            self.render_reconciliation(pending)
            self.render_stage()
        except (OSError, ValueError, RuntimeError, KeyError) as exc:
            self.show_error(exc)
        finally:
            self._refreshing = False

    def render_reconciliation(self, pending):
        chooser = self.query_one('#pending-request', Select)
        chooser.display = bool(pending)
        row = next((r for r in pending if str(r['attempt_id']) == chooser.value), None)
        resolution = self.query_one('#resolution', Select)
        cost_only = bool(row and row.get('kind') == 'cost')
        resolution.display = bool(row) and not cost_only
        if cost_only:
            resolution.value = 'settle_cost'
        method = resolution.value if row else None
        self.query_one('#response-path').display = method == 'response_received'
        self.query_one('#duplicate-cost').display = method == 'retry_authorized'
        for name in ('settlement-amount', 'settlement-currency'):
            self.query_one('#'+name).display = method == 'settle_cost'
        for name in ('reconcile-evidence', 'reconcile'):
            self.query_one('#'+name).display = isinstance(method, str)

    def set_text(self, name, text):
        matches = self.query('#'+name)
        if not matches:
            return
        widget = matches.first(TextArea)
        if widget.text != text:
            widget.load_text(text)

    def render_stage(self):
        if self.view_stage is None or not self.query('#view-title'):
            return
        heading = '当前查看：'+STAGES[self.view_stage]
        phase = next((row for row in self.controller.model.stages() if row['key'] == self.view_stage), {})
        if phase.get('elapsed_seconds') is not None:
            heading += f" · 阶段尝试 {phase['elapsed_seconds']:.0f} 秒"
        if getattr(self, '_narrow', False):
            heading += ' · F6 返回对象' if self.narrow_details else ' · F6 查看详情'
        self.query_one('#view-title', Static).update(heading)
        key = self._view_key
        tabs = self.query_one('#view-tabs', TabbedContent)
        matches = key and key[:4] == (self.view_stage, self.selected_object, tabs.active, self.history_all)
        if matches:
            for name, text in self._view_text.items():
                if name == 'impact':
                    if key[4] == self.rework_target():
                        self.query_one('#impact', Static).update(text)
                else:
                    self.set_text(name, text)
        elif tabs.active == 'results-tab':
            self.set_text('work', '正在读取本阶段成果…')
        rows = self.controller.model.rows(self.view_stage)
        table = self.query_one('#objects', DataTable)
        narrow = getattr(self, '_narrow', False)
        table.display = bool(rows) and not (narrow and self.narrow_details)
        self.query_one('#view-tabs').display = not narrow or not rows or self.narrow_details
        if rows:
            table.styles.height = '1fr' if narrow else min(len(rows)+1, max(3, self.size.height//3))
        cells = []
        for row in rows:
            measured = row.get('measurement')
            counts = (f"{measured['completed']:g}/{measured['total']:g}{measured['unit']} {measured['percent']:.0f}%"
                      if measured else f"已生成 {row['tokens']} 令牌" if type(row.get('tokens')) is int else '')
            state = '产物就绪' if row.get('ready') else STATE_LABELS.get(row['state'], row['state'])
            wait = f"请求等待 {row['wait_seconds']:.0f} 秒" if row['wait_seconds'] else f"当前操作 {row['elapsed_seconds']:.0f} 秒"
            label = (('段落 ' if row['kind'] == 'segment' else '')+row['id']+' · '+row['label']
                     if row['kind'] in {'shot', 'segment'} else row['label'])
            values = ((label, row['activity']+'\n'+state+' · '+counts+' · '+wait) if narrow else
                      (label, row['activity'], state, counts, wait))
            cells.append((row['id'], values))
        if self._table_signature != cells:
            keys = [key for key, _ in cells]
            if [key.value for key in table.rows] == keys:
                for key, values in cells:
                    for column, value in zip(table.columns, values):
                        if table.get_cell(key, column) != value:
                            table.update_cell(key, column, value)
            else:
                selected = self.selected_object
                self._table_signature = None
                table.clear()
                for key, values in cells:
                    table.add_row(*values, key=key, height=2 if narrow else 1)
                if keys:
                    table.move_cursor(row=keys.index(selected) if selected in keys else 0)
            self._table_signature = cells
        self.sync_object_selection(table)
        self.render_object_details()

    def sync_object_selection(self, table):
        # A queued RowHighlighted can arrive after a rebuild or a later move.
        # The current table row, not the event's old row key, owns the selection.
        rows = table.ordered_rows
        selected = rows[table.cursor_row].key.value if 0 <= table.cursor_row < len(rows) else None
        previous = self.selected_object
        changed = selected != previous
        self.selected_object = selected
        if self.view_stage == 'batch':
            shot = self.query_one('#shot', Input)
            if any(row['shot_id'] == selected for row in self.shown_state.get('shots', [])):
                if changed or not shot.value:
                    shot.value = selected
            elif changed and shot.value == previous:
                shot.value = ''
        return changed

    def render_object_details(self):
        label = self.selected_object or STAGES[self.view_stage]
        self.query_one('#open', Button).label = '打开归档' if self.view_stage == 'delivery' else '打开'+label

    def on_object_cursor_moved(self, table):
        # Ignore transient cursor positions as rows are cleared and rebuilt.
        if self._table_signature is not None and self.sync_object_selection(table):
            self.render_object_details()
            self.refresh_impact()
            self.refresh_state()

    def on_option_list_option_selected(self, event):
        if event.option_list.id == 'stage-nav':
            self.select_stage(event.option.id)

    def select_stage(self, part):
        if part not in STAGES:
            return
        if part != self.view_stage:
            self.query_one('#shot', Input).value = ''
            self.query_one('#segment', Select).value = Select.NULL
        self.view_stage, self.selected_object = part, None
        self.history_all = self.narrow_details = False
        self._table_signature = None
        self.render_state()
        self.refresh_state()

    def on_select_changed(self, event):
        if not self.is_mounted or not self.shown_state or not self.query('#view-title') or event.value != event.select.value:
            return
        if event.select.id == 'stage' and isinstance(event.value, str):
            if event.value != self.view_stage:
                self.select_stage(event.value)
        elif event.select.id == 'timing-segment':
            self.load_timeline()
        elif event.select.id == 'segment':
            self.refresh_impact()
        elif event.select.id in {'narrative-route', 'pending-request', 'resolution'}:
            if event.select.id == 'pending-request':
                self.query_one('#duplicate-cost', Checkbox).value = False
                self._draft_states.pop('reconcile-evidence', None)
                self.set_text('reconcile-evidence', '')
                for name in ('settlement-amount', 'settlement-currency', 'response-path'):
                    self.query_one('#'+name, Input).value = ''
                if not self.shown_state.get('blocking_requests'):
                    self.query_one('#resolution', Select).value = Select.NULL
            self.render_state()

    def on_checkbox_changed(self, event):
        if event.checkbox.id == 'listen-whole_recording':
            self.render_state()

    def on_input_changed(self, event):
        if self.is_mounted and event.input.id == 'shot':
            self.refresh_impact()

    def on_text_area_changed(self, event):
        name = event.text_area.id
        if name in {'feedback', 'timeline', 'reconcile-evidence'} and event.text_area.has_focus:
            if name == 'feedback' and not event.text_area.text.strip():
                self._feedback_context = None
                self._draft_states.pop(name, None)
                return
            self._draft_states.setdefault(name, dict(self.shown_state))
            if name == 'feedback':
                if self._feedback_context is None:
                    self._feedback_context = self.feedback_context()
                self.refresh_impact()

    def load_timeline(self):
        from .audio_timeline import timeline_path
        path = timeline_path(self.plan)
        if path.is_file():
            span = json.loads(path.read_text(encoding='utf-8'))['segments'].get(self.selected_timing_segment(), {})
            self.set_text('timeline', json.dumps({k:span.get(k, [] if k != 'confirmed' else False)
                          for k in ('sentences', 'bookmarks', 'confirmed')}, ensure_ascii=False, indent=2))
        self._draft_states.pop('timeline', None)

    def refresh_impact(self):
        if self.query_one('#advanced', Collapsible).collapsed:
            return
        if self._view_key and self._view_key[4] == self.rework_target() and 'impact' in self._view_text:
            self.query_one('#impact', Static).update(self._view_text['impact'])
        else:
            self.query_one('#impact', Static).update('正在核对所选对象的影响范围…')
            self.refresh_state()

    def on_collapsible_expanded(self, event):
        if event.collapsible.id == 'advanced':
            if 'update_timing' in self.shown_state.get('available_actions', []) and 'timeline' not in self._draft_states:
                self.load_timeline()
            self.refresh_impact()

    def on_tabbed_content_tab_activated(self, event):
        if event.tabbed_content.id == 'view-tabs':
            self.refresh_state()

    def rework_target(self):
        part = self.view_stage
        checkpoint = 'final' if part == 'delivery' else None if part == 'captions' else part
        shot = (self.query_one('#shot', Input).value.strip() or None) if checkpoint in {'storyboard', 'batch', 'final'} else None
        if part == 'batch' and not shot and any(row['shot_id'] == self.selected_object for row in self.shown_state.get('shots', [])):
            shot = self.selected_object
        if part == 'batch' and self.shown_state.get('action') == 'samples':
            checkpoint = 'storyboard'
        segment = self.selected_segment() if checkpoint in {'audio', 'batch', 'final'} and not shot else None
        reason = self.query_one('#feedback', TextArea).text
        if reason.strip() == '重做整稿配音':
            checkpoint, segment, shot = 'audio', None, None
        elif checkpoint in {'storyboard', 'batch', 'final'}:
            try:
                target = self.controller.feedback_shot(self.shown_state, reason)
            except ValueError:
                return checkpoint, None, None
            if target:
                shot, segment = target, None
        if checkpoint == 'audio' and any(word in reason for word in ('全片', '整稿', '完整配音', '整条音轨')):
            segment = None
        return checkpoint, segment, shot

    def feedback_context(self):
        return self.view_stage, self.selected_object, self.query_one('#shot', Input).value, self.selected_segment()

    def show_error(self, error):
        from .execution_control import redact_log
        if self.query('#error'):
            self._error_run_id = self.controller.run_id or self.controller.model.run_id
            self.query_one('#error', Static).update(redact_log(str(error)))

    def request_stop(self):
        if not (self.launching or self.controller.running):
            return
        self.controller.request_stop(pending=self.launching)
        self.render_state()

    def on_unmount(self):
        if hasattr(self, '_refresh_timer'):
            self._refresh_timer.stop()
        if self.launching or self.controller.running:
            self.controller.request_stop(pending=self.launching)

    def action_stop_or_exit(self):
        if self.launching or self.controller.running:
            self.pending_exit = True
            self.request_stop()
        else:
            self.exit()

    def action_current_stage(self):
        self.select_stage(self.controller.model.active_stage)

    def action_continue_production(self):
        primary = self.query_one('#continue', Button)
        if primary.display and not primary.disabled:
            primary.press()

    def action_toggle_details(self):
        if getattr(self, '_narrow', False):
            self.narrow_details = not self.narrow_details
            self.render_stage()
        tabs = self.query_one('#view-tabs', TabbedContent)
        tabs.active = 'results-tab' if tabs.active == 'history-tab' and not self.narrow_details else 'history-tab'

    def action_all_history(self):
        self.history_all = True
        if getattr(self, '_narrow', False):
            self.narrow_details = True
        self.render_stage()
        self.query_one('#view-tabs', TabbedContent).active = 'history-tab'

    def action_switch_theme(self):
        self.theme = 'textual-light' if self.theme != 'textual-light' else 'textual-dark'

    @work(exclusive=False)
    async def execute_child(self, child_command):
        if self.launching or self.controller.running:
            return
        self.launching = True
        self.refresh_state()
        try:
            result = await asyncio.to_thread(self.controller.execute, child_command)
            if result.returncode:
                self.show_error(f'生产进程退出码 {result.returncode}；完整日志：{self.controller.log_path}')
        except (OSError, ValueError, RuntimeError) as exc:
            self.show_error(exc)
        finally:
            self.launching = False
            self.render_state()
            self.refresh_state()
            if self.pending_exit:
                self.exit()

    def open_file(self, path, *, edit=False):
        path = Path(path).resolve()
        if not path.is_file() and (edit or not path.is_dir()):
            raise ValueError('当前没有可打开的文件或归档目录')
        if os.name == 'nt':
            try:
                os.startfile(str(path), 'edit' if edit else 'open')
            except OSError:
                if not edit:
                    raise
                subprocess.Popen(['notepad.exe', str(path)])
        else:
            subprocess.Popen(['open' if sys.platform == 'darwin' else 'xdg-open', str(path)])

    def reconcile(self, shown):
        selected = self.query_one('#pending-request', Select).value
        pending = next((r for r in [*shown.get('pending_requests', []), *shown.get('unsettled_requests', [])]
                        if str(r['attempt_id']) == selected), None)
        if pending is None:
            raise ValueError('请选择待核对请求')
        resolution = self.query_one('#resolution', Select).value
        if not isinstance(resolution, str):
            raise ValueError('请选择核对方式')
        payload = {k:pending[k] for k in ('attempt_id', 'operation_id', 'request_hash')}
        payload.update(resolution=resolution, evidence=self.query_one('#reconcile-evidence', TextArea).text)
        if resolution == 'response_received':
            payload['response'] = json.loads(Path(self.query_one('#response-path', Input).value.strip().strip('"')).read_text(encoding='utf-8-sig'))
        elif resolution == 'retry_authorized':
            payload['accept_duplicate_cost'] = self.query_one('#duplicate-cost', Checkbox).value
            if not payload['accept_duplicate_cost']:
                raise ValueError('请先勾选接受原请求可能已执行并重复收费，再保存允许重试。')
            if not payload['evidence'].strip():
                payload['evidence']='用户在终端勾选接受原请求可能已执行并重复收费，并点击保存核对，明确允许重试。'
        elif resolution == 'settle_cost':
            payload['settlement'] = {'cost': float(self.query_one('#settlement-amount', Input).value),
                                     'currency': self.query_one('#settlement-currency', Input).value.strip()}
        self.controller.submit('reconcile_request', self._draft_states.get('reconcile-evidence', shown), **payload)

    async def on_button_pressed(self, event):
        try:
            button = event.button.id
            shown = dict(self.shown_state)
            if button == 'stop':
                self.request_stop()
                return
            if button == 'edit-script':
                manuscript, base = editable_script(self.plan, shown)
                self._manuscript_state = (dict(shown), base, manuscript)
                self.open_file(manuscript, edit=True)
                return
            if button == 'records':
                self.action_all_history()
                return
            if button in {'open', 'open-audio', 'play'}:
                part = {'open-audio':'audio', 'play':'delivery'}.get(button, self.view_stage)
                target = {'open-audio':None, 'play':'movie'}.get(button, self.selected_object)
                path = await asyncio.to_thread(self.controller.view_path, part, target)
                self.open_file(path)
                return
            if self.launching or self.controller.running:
                raise RuntimeError('当前任务执行中；可请求停止')
            self.query_one('#error', Static).update('')
            if button == 'use-script':
                filename = self.query_one('#import-path', Input)
                if not filename.value.strip():
                    self.query_one('#advanced', Collapsible).collapsed = False
                    filename.placeholder = '填写已有讲稿的 Markdown 路径，再点击“使用已有讲稿”'
                    self.call_after_refresh(filename.focus)
                    return
                await asyncio.to_thread(self.controller.use_script, shown, filename.value)
                filename.value = ''
                self.query_one('#advanced', Collapsible).collapsed = True
                self.select_stage('script')
            elif button == 'save-brief':
                self.controller.set_brief(shown, self.query_one('#brief-question', Input).value,
                                         self.query_one('#brief-goal', Input).value)
                self.plan = self.controller.plan
            elif button == 'continue':
                if shown.get('blocking_requests'):
                    self.query_one('#advanced',Collapsible).collapsed=False
                    self.query_one('#pending-request',Select).value=str(shown['blocking_requests'][0]['attempt_id'])
                    self.query_one('#resolution',Select).value='retry_authorized'
                    self.query_one('#duplicate-cost',Checkbox).value=False
                    self.call_after_refresh(self.query_one('#duplicate-cost',Checkbox).focus)
                    return
                payload = {'listening_checks': {'whole_recording': self.query_one('#listen-whole_recording', Checkbox).value}}
                if shown.get('checkpoint') == 'narrative':
                    choice = self.query_one('#narrative-route', Select).value
                    if not isinstance(choice, str):
                        raise ValueError('请先选择叙事路线')
                    payload['route_id'] = choice
                self._submitting = True
                self.render_state()
                try:
                    child = await asyncio.to_thread(self.controller.continue_command, shown, **payload)
                finally:
                    self._submitting = False
                    self.render_state()
                self.execute_child(child)
            elif button == 'import-script':
                manuscript, base = editable_script(self.plan, shown)
                previous, base, manuscript = getattr(self, '_manuscript_state', (shown, base, manuscript))
                path = self.query_one('#import-path', Input).value.strip().strip('"')
                self.controller.submit('import_script', previous, base_sha256=base,
                                       text=Path(path or manuscript).read_bytes().decode('utf-8-sig'))
                if hasattr(self,'_manuscript_state'):
                    del self._manuscript_state
                self.execute_child('run-to-review')
            elif button == 'import-route':
                path = self.query_one('#import-path', Input).value.strip().strip('"')
                payload = json.loads(Path(path).read_text(encoding='utf-8-sig'))
                if not isinstance(payload, dict) or set(payload)-{'route_id', 'route', 'content_selection'}:
                    raise ValueError('路线文件只接受 route_id、route、content_selection')
                self.controller.submit('approve', shown, **payload)
                self.execute_child('run-to-review')
            elif button == 'return':
                reason = self.query_one('#feedback', TextArea).text.strip()
                if not reason:
                    raise ValueError('请先填写修改意见')
                if self._feedback_context is not None and self._feedback_context != self.feedback_context():
                    raise ValueError('修改意见的对象已变化；请切回原对象，或清空意见后为当前对象重新填写')
                checkpoint, sid, shot = self.rework_target()
                if checkpoint is None:
                    raise ValueError('请进入讲稿或配音页修改字幕的输入')
                if checkpoint in {'storyboard', 'batch', 'final'}:
                    self.controller.feedback_shot(shown, reason)
                if checkpoint in {'batch', 'final'} and not (sid or shot):
                    raise ValueError('请先选一个段落或镜头，或在修改意见中写明镜头编号。')
                whole_audio = checkpoint == 'audio' and any(w in reason for w in ('全片', '整稿', '完整配音', '整条音轨'))
                if checkpoint == 'audio' and sid and self.controller.time_feedback(
                        sid, reason, self._draft_states.get('feedback', shown)):
                    self._draft_states.pop('feedback', None)
                    self._feedback_context = None
                    self.refresh_state()
                    return
                self.controller.submit('return', self._draft_states.get('feedback', shown), checkpoint=checkpoint,
                    reason=reason, segment_id=sid if checkpoint in {'audio', 'batch', 'final'} and not whole_audio else None,
                    shot_id=shot)
                self.execute_child('run-to-review')
            elif button == 'save-timeline':
                payload = json.loads(self.query_one('#timeline', TextArea).text)
                if 'entries' not in payload and 'ranges' not in payload:
                    payload = {'entries': [{'segment_id': self.selected_timing_segment(), **payload}]}
                self.controller.submit('update_timing', self._draft_states.get('timeline', shown), **payload)
                self._draft_states.pop('timeline', None)
            elif button == 'return-timing':
                self.controller.expected_snapshot = shown
                self.execute_child('production-realign')
            elif button == 'samples':
                self.controller.expected_snapshot = shown
                self.execute_child('samples')
            elif button == 'reconcile':
                self.reconcile(shown)
                self._draft_states.pop('reconcile-evidence', None)
            self.refresh_state()
        except (OSError, ValueError, RuntimeError, KeyError) as exc:
            self.show_error(exc)


def run_console(manifest: Path, session_id: str) -> None:
    clear_terminal = sys.stdout.isatty() and os.environ.get('TERM') != 'dumb' and 'NO_COLOR' not in os.environ
    if clear_terminal:
        print('\x1b[2J\x1b[H', end='', flush=True)
    app = ProductionConsole(manifest, session_id)
    app.run()
    if clear_terminal:
        print('\x1b[2J\x1b[H', end='', flush=True)
    print('已退出工作台。')
