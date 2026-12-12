"""Shared command adapter and production-process ownership for both terminals."""
from __future__ import annotations

from contextlib import closing
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
from threading import Lock
from uuid import uuid4

from .bootstrap import sanitize_identifier
from .production_control import (status, command, load_control, project_lock, _check_command,
                                 _read, _media_valid, writer_active, automatic_checkpoint)
from .progress_model import ProgressModel, STAGES, STATE_LABELS, TERMINAL, stage_key
from .workflow import load_project_plan


class ConsoleController:
    def __init__(self, manifest, session_id, *, plan=None):
        self.manifest = Path(manifest).resolve()
        self.session_id = session_id
        self.plan = plan if plan is not None else load_project_plan(self.manifest)
        self.model = ProgressModel()
        self.running = self.stopping = False
        self.returncode = None
        self.last_stopped = False
        self.run_id = None
        self._observed_run_id = None
        self.expected_snapshot = None
        self.guard = Lock()
        self.stop_guard = Lock()
        self.event_offset = 0
        self.event_identity = None
        self._ready_signature = None
        self._ready_shots = []
        self._media_issues = {}
        self._snapshot_signature = None
        self._manifest_stamp = None
        self._watch_paths = set()
        self._cached_snapshot = None
        self._view_plan = None
        self._view_cache = {}
        self._published_signature = None
        self._snapshot_generation = 0

    @property
    def observation_cache_path(self):
        from .bootstrap import repo_root
        from .execution_control import digest
        return repo_root()/'runtime/cache/console-observations'/(digest([str(self.root.resolve()), str(self.manifest)])+'.json')

    def restore_observation(self):
        """A disposable display cache; no cached state authorizes a command."""
        try:
            data = json.loads(self.observation_cache_path.read_text(encoding='utf-8'))
            if data.get('version') != 1 or not isinstance(data.get('current'), dict):
                return
            self._watch_paths = {Path(name) for name in data['watch_paths']}
            signature = self.observation_signature()
            if signature[0] != tuple(tuple(row) for row in data['files']) or signature[1] or signature[3]:
                return
            current = data['current']
            if 'request_results' in current:
                if not isinstance(current['request_results'], dict):
                    return
                # JSON object keys are strings, but progress events use numeric attempt IDs.
                current['request_results'] = {int(key):value for key, value in current['request_results'].items()}
            self._cached_snapshot = {**current, 'display_run_id':None, 'writer_active':False}
            self._snapshot_signature = signature
        except (OSError, ValueError, TypeError, KeyError):
            pass

    def save_observation(self, current):
        if self._snapshot_signature is None or current['writer_active'] or current['status'] == 'running':
            return
        from .artifact_store import write_json
        try:
            write_json(self.observation_cache_path, {'version':1, 'current':current,
                'watch_paths':sorted(str(path) for path in self._watch_paths),
                'files':self._snapshot_signature[0]})
        except OSError:
            pass  # Read-only installations can still use the in-memory cache.

    def observation_signature(self):
        """Cheap invalidation for display only; commands and opening still validate."""
        paths = {self.manifest, *self.root.glob('*.json'),
                 *(p for p in self.root.glob('*.sqlite3*') if not p.name.endswith('-shm')),
                 self.root/'local-compute.jsonl', *self.root.glob('artifacts/*.json'), *self._watch_paths}
        stamps = [(name, os.environ.get(name)) for name in (
            'MANIMIND_HUMAN_REVIEW', 'MANIMIND_VISUAL_PREPARATION', 'MANIMIND_TTS_PROVIDER',
            'MANIMIND_DISPATCH_MODE', 'MANIMIND_BATCH_SIZE')]
        for path in sorted(paths):
            try:
                stat = path.stat()
                stamp = (stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
                if path == self.manifest:
                    # Launchers may rewrite an identical configuration on every open.
                    if stamp != self._manifest_stamp:
                        self._manifest_digest = hashlib.sha256(path.read_bytes()).hexdigest()
                        self._manifest_stamp = stamp
                    stamps.append((str(path), self._manifest_digest))
                else:
                    stamps.append((str(path), *stamp))
            except OSError:
                stamps.append((str(path), None))
        return (tuple(stamps), self.running, self.run_id, writer_active(self.plan))

    def watch_inputs(self, current, *, retain=False):
        """Include referenced media, receipts and rules in the display cache key."""
        from .production_assets import read_version
        from .production_quality import policy_files
        paths = set(self._watch_paths) if retain else set()
        paths.update(Path(p) for p in self.plan.source_bundle.source_paths())
        paths.update(policy_files())
        paths.update(Path(__file__).parent.rglob('*.py'))
        paths.update((Path(__file__).parent/'contracts').glob('*.json'))
        paths.add(Path(__file__).resolve().parents[2]/'.env')
        def collect(value):
            if isinstance(value, dict):
                for key, item in value.items():
                    if key == 'links':
                        continue  # HTTP routes are not filesystem dependencies.
                    collect(key)
                    collect(item)
            elif isinstance(value, list):
                for item in value:
                    collect(item)
            elif isinstance(value, str) and len(value) < 1024 and re.match(r'^(?:[A-Za-z]:[\\/]|/)', value):
                paths.add(Path(value))
        collect(current)
        collect(_read(self.plan, 'narration.script'))
        from .production_control import manuscript_status
        collect(manuscript_status(self.plan))
        for ref in [*current.get('current_versions', {}).values(), *current.get('current_shots', {}).values()]:
            try:
                collect(read_version(ref))
            except (OSError, ValueError, KeyError):
                pass
        collect(_read(self.plan, 'review.evidence'))
        for name in ('timing_manifest.json', 'audio-timeline.json'):
            path = self.root/name
            if path.is_file():
                collect(json.loads(path.read_text(encoding='utf-8')))
        archive = (current.get('delivery') or {}).get('archive', {})
        if archive.get('manifest') and archive.get('path'):
            try:
                inventory = json.loads(Path(archive['manifest']).read_text(encoding='utf-8'))
                paths.update(Path(archive['path'])/row['path'] for row in inventory.get('files', []))
            except (OSError, ValueError, KeyError):
                pass
        self._watch_paths = paths

    @property
    def root(self):
        return Path(self.plan.runtime_layout.project_context_dir)

    @property
    def log_path(self):
        return Path(self.plan.runtime_layout.session_context_root)/sanitize_identifier(self.session_id)/'console-execution.log'

    def read_events(self):
        """A partial final line stays unread until its writer finishes it."""
        path = self.root/'progress-events.jsonl'
        if not path.is_file():
            return
        observed = path.stat()
        identity = (observed.st_dev, observed.st_ino)
        if observed.st_size < self.event_offset or self.event_identity is not None and identity != self.event_identity:
            self.event_offset = 0
            self.model = ProgressModel()
            self._published_signature = None
            self._view_cache.clear()
        self.event_identity = identity
        with path.open('rb') as handle:
            handle.seek(self.event_offset)
            for raw in handle:
                if not raw.endswith(b'\n'):
                    break
                self.event_offset = handle.tell()
                try:
                    self.model.apply(json.loads(raw.decode('utf-8')))
                except (ValueError, UnicodeError):
                    continue

    def with_stages(self, current):
        """Derive the visible stages without loading the graph or checking media again."""
        current = dict(current)
        human_script = _read(self.plan, 'narration.script').get('production_quality', {}).get('human_authority')
        current['has_narrative'] = bool(self.plan.source_bundle.creative_brief or current.get('narrative_first_required')) and not (
            human_script and not current.get('current_versions', {}).get('narrative'))
        human_path = bool(human_script or current.get('script_import'))
        dependencies = {} if human_path else {'facts': []}
        if current['has_narrative'] and not human_path:
            dependencies['narrative'] = ['facts']
        dependencies.update(script=[] if human_path else ['narrative' if current['has_narrative'] else 'facts'],
                            audio=['script'], storyboard=['script', 'audio'], batch=['storyboard'],
                            captions=['script', 'audio'], final=['batch', 'captions', 'audio'], delivery=['final'])
        current['stage_dependencies'] = dependencies
        current['human_script_path'] = human_path
        return current

    def snapshot(self, *, cached=False):
        last_offset = self.event_offset
        self.read_events()
        if cached and self._cached_snapshot is None:
            self.restore_observation()
        signature = self.observation_signature() if cached else None
        if cached and self._cached_snapshot is not None and signature == self._snapshot_signature:
            if self.model.snapshot is not self._cached_snapshot or self.event_offset != last_offset:
                self.model.reconcile(self._cached_snapshot, owner_active=self._cached_snapshot['writer_active'])
            return self._cached_snapshot
        if cached:
            self._ready_signature = None
            control = load_control(self.plan)
            self.watch_inputs({**control, 'current_versions':control.get('versions', {}),
                               'current_shots':control.get('media_versions', {})}, retain=True)
            validation_signature = self.observation_signature()
        view = deepcopy(self.plan)
        current = status(self.plan, view=view)
        self._snapshot_generation += 1
        self._view_plan = view
        ledger = self.root/'request-ledger.sqlite3'
        if ledger.is_file():
            with closing(sqlite3.connect(ledger.resolve().as_uri()+'?mode=ro', uri=True)) as db:
                current['request_results'] = dict(db.execute('SELECT id,status FROM attempts'))
        current = self.with_stages(current)
        current['can_use_script'] = self.can_use_script(current)
        # File stats are part of this cache key: changed media cannot remain ready.
        from .production_assets import read_version
        board_ref = current.get('current_versions', {}).get('storyboard')
        try:
            board_valid = bool(board_ref and read_version(board_ref).get('shots') == current.get('shots'))
        except (OSError, ValueError, KeyError):
            board_valid = False
        if not board_valid:
            current['uncommitted_shots'] = current.get('shots', [])
            current['shots'] = []
        stamps = []
        for ref in current.get('current_shots', {}).values():
            try:
                for name in read_version(ref).get('files', {}):
                    path = Path(name)
                    stat = path.stat()
                    stamps.append((name, stat.st_size, stat.st_mtime_ns))
            except (OSError, ValueError, KeyError):
                stamps.append(('invalid',))
        signature = (current['target_version'], tuple(current.get('rendered_tasks', [])), tuple(stamps))
        issues = {}
        if signature != self._ready_signature:
            evidence = _read(self.plan, 'review.evidence').get('render_evidence', [])
            self._ready_shots = [shot for shot in current.get('shots', []) if any(
                task.startswith('render.'+shot['shot_id']+'.') and _media_valid(view, task, evidence=evidence, control=current, issues=issues)
                for task in current.get('rendered_tasks', []))]
            self._ready_signature = signature
            self._media_issues = issues
        current['media_issues'] = self._media_issues
        current['ready_shots'] = self._ready_shots
        if cached and current.get('status') != 'complete' and (Path(self.plan.runtime_layout.output_dir)/'subtitles/caption-track.json').is_file():
            from .caption_track import current_caption_track
            try:
                receipt = current_caption_track(view, required=True)
                current['captions_ready'] = bool(receipt)
                current['caption_issue'] = '' if receipt else '字幕轨尚无有效回执'
            except (OSError, ValueError, RuntimeError, KeyError) as exc:
                current['captions_ready'] = False
                current['caption_issue'] = str(exc)
        current['writer_active'] = self.running or writer_active(self.plan)
        if self.running:
            current['display_run_id'] = self.run_id
        elif current['writer_active']:
            current['display_run_id'] = self.model.run_id if self.model.runs.get(self.model.run_id, {}).get('state') not in TERMINAL else None
        else:
            current['display_run_id'] = self.run_id if self.run_id == self.model.run_id else None
        self.model.reconcile(current, owner_active=current['writer_active'])
        if cached and current.get('status') == 'complete' and current.get('delivery'):
            try:
                current['delivery_paths'] = self.artifact_paths('delivery')
                current['delivery_issue'] = '' if current['delivery_paths'] else '归档文件或版本回执不匹配，请查看产物详情。'
            except (OSError, ValueError, KeyError) as exc:
                current['delivery_paths'] = []
                current['delivery_issue'] = str(exc)
        if cached:
            self.watch_inputs(current)
            observed = self.observation_signature()
            # Do not make a mid-validation edit look like a verified cache hit.
            self._snapshot_signature = observed if observed == validation_signature else None
            self._cached_snapshot = current
            self._view_cache.clear()
            self.save_observation(current)
        if self.model.run_id != self._observed_run_id:
            self._observed_run_id = self.model.run_id
            if self.model.run_id != self.run_id:
                self.returncode = None
                self.last_stopped = False
        return current

    def observe(self, part=None, object_id=None, tab='results-tab', history_all=False, rework=None):
        """Background reader returns a stable model and only the requested page."""
        current = self.snapshot(cached=True)
        part = part or self.model.active_stage
        # A heartbeat updates process liveness, with no change to the displayed work.
        signature = (self._snapshot_generation, len(self.model.events))
        changed = signature != self._published_signature
        key = (part, object_id, tab, history_all, rework)
        if changed or (len(self._view_cache) >= 24 and key not in self._view_cache):
            self._view_cache.clear()
        if key not in self._view_cache:
            text = {}
            if tab == 'results-tab':
                if part == 'delivery' and 'delivery_paths' in current:
                    text['work'] = ('归档文件已核验。\n'+'\n'.join(current['delivery_paths']) if current['delivery_paths'] else
                                    '已保存交付记录，本地复核需要处理：\n'+current['delivery_issue'])
                else:
                    text['work'] = self.stage_text(part)
            elif tab == 'history-tab':
                text['history'] = self.model.details(part, None if history_all else object_id)
            elif tab == 'artifacts-tab':
                text['artifacts'] = ('\n'.join(current['delivery_paths']) or current['delivery_issue']) if part == 'delivery' and 'delivery_paths' in current else self.artifact_text(part, object_id)
            elif tab == 'flow-tab':
                text['flow'] = self.flow_text()
            if rework:
                from .production_control import rework_preview
                checkpoint, segment, shot = rework
                if checkpoint is None:
                    text['impact'] = '如需修改字幕，请到讲稿页修改文字，或到配音页调整时间。'
                elif checkpoint in {'batch', 'final'} and not (segment or shot):
                    text['impact'] = '请选一个段落或镜头，也可以在意见中写镜头编号。修改画面会保留录音。'
                elif checkpoint in {'batch', 'final'}:
                    try:
                        preview = rework_preview(self._view_plan or self.plan, checkpoint, segment, shot, include_work=False)
                        target = preview['physical_shot'] or '、'.join(preview['segment_targets'])
                        text['impact'] = f"重做 {target} 的画面，复查相邻转场和成片，保留录音。"
                    except (OSError, ValueError, KeyError):
                        text['impact'] = '找不到对应的镜头，请检查编号或重新选择段落。'
                elif checkpoint == 'storyboard':
                    text['impact'] = '重做分镜和后续画面，保留录音。'
                elif checkpoint == 'audio':
                    text['impact'] = '如只需校正时间，可用“保存时间标记”保留录音。'
                else:
                    text['impact'] = '修改'+STAGES[checkpoint]+'后，后续内容需要重新制作。'
            if tab == 'requests-tab':
                pending = [*current.get('pending_requests', []), *current.get('unsettled_requests', [])]
                text['requests'] = self.plain_summary()+'\n\n'+self.model.requests_text(part)
                if pending:
                    text['requests'] += '\n\n待核对记录：\n'+json.dumps(pending, ensure_ascii=False, indent=2)
            self._view_cache[key] = text
        text = dict(self._view_cache[key])
        result = {'current':current, 'model':deepcopy(self.model) if changed else None,
                  'key':key, 'text':text, 'script':self.script_blocks() if changed else None,
                  'view_plan':self._view_plan}
        self._published_signature = signature
        return result

    def submit(self, action, shown, **payload):
        """Every UI mutation carries the checkpoint and version the user saw."""
        if self.running and action != 'cancel':
            raise RuntimeError('当前任务执行中；可请求停止')
        result = command(self.plan, action=action, checkpoint_id=shown['checkpoint_id'],
                         target_version=shown['target_version'], session_id=self.session_id,
                         source_manifest=str(self.manifest), **payload)
        self.expected_snapshot = result
        return result

    def continue_command(self, shown, **payload):
        self.expected_snapshot = shown
        if shown.get('status') == 'waiting_for_human':
            checkpoint = shown.get('checkpoint')
            if not automatic_checkpoint(checkpoint):
                if checkpoint == 'storyboard' and not shown.get('samples_verified'):
                    return 'samples'
                self.submit('approve', shown, **payload)
        return 'finalize' if load_control(self.plan)['status'] == 'complete' else 'run-to-review'

    def needs_brief(self, shown):
        if (not shown.get('narrative_first_required') or self.plan.source_bundle.creative_brief
                or shown.get('status') == 'running' or shown.get('script_import')):
            return False
        if 'human_script_path' in shown:
            return not shown['human_script_path']
        return not _read(self.plan, 'narration.script').get('production_quality', {}).get('human_authority')

    def can_use_script(self, shown):
        return (shown.get('status') == 'ready' and shown.get('action') == 'facts'
                and shown.get('narrative_first_required') and not shown.get('checkpoint_id')
                and not shown.get('approvals') and not shown.get('pending_requests')
                and not shown.get('current_versions') and not shown.get('script_import')
                and not _read(self.plan, 'narration.script'))

    def use_script(self, shown, filename):
        if not self.can_use_script(shown):
            raise ValueError('只有未开始的项目可以直接使用已有讲稿。已有稿件请先编辑后导入。')
        path = Path(filename.strip().strip('"')).resolve()
        if not path.is_file():
            raise ValueError('请填写已有讲稿的文件路径。')
        return self.submit('use_script', shown, path=str(path), sha256=hashlib.sha256(path.read_bytes()).hexdigest())

    @staticmethod
    def feedback_shot(current, feedback, *, segment_ids=()):
        ids = {s['shot_id'] for s in current.get('shots', [])}
        if not ids:
            return None
        tokens = re.findall(r'[A-Za-z0-9_-]+', feedback)
        for token in tokens:
            if token not in ids and token not in segment_ids and re.fullmatch(r'(?:s|shot[-_])\d+', token, re.I):
                raise ValueError(f'找不到镜头 {token}，请检查编号。')
        shots = [sid for sid in ids if re.search(
            r'(?<![A-Za-z0-9_-])'+re.escape(sid)+r'(?![A-Za-z0-9_-])', feedback)]
        if len(shots) > 1:
            raise ValueError('请一次修改一个镜头，分别提交意见。')
        return shots[0] if shots else None

    def set_brief(self, shown, question, goal):
        if not question.strip() or not goal.strip():
            raise ValueError('请填写核心问题与传播目标')
        with project_lock(self.plan):
            _check_command(self.plan, shown['checkpoint_id'], shown['target_version'])
            if self.plan.source_bundle.creative_brief or not shown.get('narrative_first_required'):
                raise ValueError('创作目标已存在，请使用当前项目的制作流程')
            data = json.loads(self.manifest.read_text(encoding='utf-8-sig'))
            data['source_bundle']['creative_brief'] = {'central_question': question.strip(), 'communication_goal': goal.strip()}
            from .artifact_store import write_json
            write_json(self.manifest, data)
            self.plan = load_project_plan(self.manifest)

    def time_feedback(self, sid, feedback, shown):
        if '时间：' not in feedback and '时间:' not in feedback:
            return False
        from .audio_timeline import timeline_path
        span = json.loads(timeline_path(self.plan).read_text(encoding='utf-8'))['segments'][sid]
        texts = re.findall(r'.+?(?:[。！？!?]+|$)', span['narration'], re.S)
        raw = re.split(r'时间[：:]', feedback, maxsplit=1)[1]
        ranges = re.findall(r'(\d+(?:\.\d+)?)\s*[-到–]\s*(\d+(?:\.\d+)?)', raw)
        if len(texts) != len(ranges):
            raise ValueError(f'本段有{len(texts)}句，需要相同数量的实测时间范围。')
        marks = [{'text': text, 'start_seconds': float(a), 'end_seconds': float(b), 'source': 'human'}
                 for text, (a, b) in zip(texts, ranges)]
        self.submit('update_timing', shown, entries=[{'segment_id': sid, 'sentences': marks,
                    'bookmarks': span.get('bookmarks', []), 'confirmed': False}])
        return True

    def request_stop(self, *, pending=False):
        with self.stop_guard:
            self.root.mkdir(parents=True, exist_ok=True)
            (self.root/'stop-requested').write_text('Stop production; preserve unknown requests for reconciliation.', encoding='utf-8')
            # The caller must wait for execute() to return before reporting stopped.
            self.stopping = self.running or pending

    def execute(self, child_command, *, on_output=None, shown=None):
        """The owning thread waits for the complete process tree, including stop."""
        if not self.guard.acquire(blocking=False):
            raise RuntimeError('当前任务执行中；不能重复启动')
        with self.stop_guard:
            self.running = True
        self.returncode = None
        self.last_stopped = False
        self.run_id = uuid4().hex
        try:
            current = shown or self.expected_snapshot or status(self.plan)
            self.expected_snapshot = None
            with project_lock(self.plan):
                _check_command(self.plan, current['checkpoint_id'], current['target_version'])
                with self.stop_guard:
                    if not self.stopping:
                        (self.root/'stop-requested').unlink(missing_ok=True)
            environment = os.environ.copy()
            environment.update(MANIMIND_PROGRESS_EVENTS='1', MANIMIND_RUN_ID=self.run_id,
                               MANIMIND_PROGRESS_PATH=str((self.root/'progress-events.jsonl').resolve()),
                               PYTHONUNBUFFERED='1', PYTHONUTF8='1', PYTHONIOENCODING='utf-8')
            from .execution_control import run_logged_process, progress_scope, progress_event
            with progress_scope(event_path=str(self.root/'progress-events.jsonl'), run_id=self.run_id):
                # Lifecycle events also survive reopening the console. They do not approve production.
                progress_event('run', 'production.run', '生产命令', state='started', command=child_command, display=False)
                try:
                    result = run_logged_process([sys.executable, '-u', '-m', 'manimind.main', child_command,
                        str(self.manifest), '--session-id', self.session_id], log_path=self.log_path,
                        stop_path=self.root/'stop-requested', env=environment, on_output=on_output or (lambda _: True))
                except BaseException:
                    progress_event('run', 'production.run', '生产命令', state='cancelled' if self.stopping else 'failed', command=child_command, display=False)
                    raise
                else:
                    progress_event('run', 'production.run', '生产命令',
                        state='cancelled' if self.stopping else 'failed' if result.returncode else 'completed', command=child_command, display=False)
            self.returncode = result.returncode
            return result
        finally:
            with self.stop_guard:
                self.last_stopped = self.stopping
                self.running = False
                self.stopping = False
            self.guard.release()

    def stage_text(self, part):
        """Business-specific readable views; execution detail stays in the model."""
        snap = self.model.snapshot
        if part == 'facts':
            payload = _read(self.plan, 'research.summary')
            sources = self.plan.source_bundle.source_paths()
            content = '\n'.join('资料：'+Path(p).name for p in sources)
            if payload and snap.get('facts_binding'):
                from .production_control import checkpoint_binding
                if checkpoint_binding(self.plan, 'facts', control=snap) != snap['facts_binding']:
                    payload = {}
                    content += '\n现有研究结果与当前输入不匹配，已移出当前成果。'
            elif payload:
                content += '\n候选研究结果：尚未建立当前输入的完成绑定。'
            content += '\n\n' + str(payload.get('research_summary') or payload.get('summary') or
                                    ('正在整理资料。' if snap.get('writer_active') else '尚无研究结果。'))
        elif part == 'narrative':
            payload = _read(self.plan, 'narrative.options')
            binding = snap.get('binding') if snap.get('checkpoint') == 'narrative' else next((
                row['binding'] for row in reversed(snap.get('approvals', [])) if row['checkpoint'] == 'narrative'), None)
            if payload and binding:
                from .production_control import checkpoint_binding
                if checkpoint_binding(self.plan, 'narrative', control=snap) != binding:
                    return '路线候选与当前输入不匹配；请重新生成，历史候选不作为当前成果。'
            content = '\n\n'.join(f"{r['id']} · {r['title']}\n{r.get('rationale', '')}\n{r.get('throughline', '')}"
                                   for r in payload.get('routes', [])) or '尚未生成路线候选。'
        elif part == 'script':
            from .production_control import script_for_editing
            payload = script_for_editing(self.plan, snap)
            human = payload.get('production_quality', {}).get('human_authority') or snap.get('script_import')
            if not payload.get('full_narration'):
                return '尚无完整讲稿。'
            committed = _read(self.plan, 'narration.script')
            content = ('用户讲稿\n' if human else '') + (
                '候选稿，尚未提交\n' if payload != committed else '') + payload['full_narration']
        elif part == 'audio':
            content = ('文字准备：数学读法、独立复核、断句\n音频处理：整稿合成、ASR 扫描、时间映射\n'
                       '用户决定：完整试听并确认当前版本\n\n')
            audio_valid = snap.get('audio_status', {}).get('status') == 'valid'
            content += '录音：' + str(snap.get('audio_master') if audio_valid else '尚无匹配当前讲稿与读法的有效录音')
            path = self.root/'audio-timeline.json'
            if audio_valid and path.is_file():
                timing = json.loads(path.read_text(encoding='utf-8'))
                content += f"\n时间映射：{len(timing.get('segments', {}))} 段；缺口 {len(timing.get('gaps', []))} 段"
        elif part in {'storyboard', 'batch'}:
            shots = snap.get('shots', [])
            counts = self.model.counts('batch')
            content = (f"当前版本就绪 {counts['ready']}/{len(shots)} 镜；本轮完成 {counts['new']}，复用 {counts['reused']}；"
                       f"活动 {counts['active']}，排队 {counts['queued']}，失败 {counts['failed']}\n\n")
            if not shots:
                content = '尚无独立镜头规划；历史段落制作任务在对象与历史中查看。\n\n'
                if snap.get('uncommitted_shots'):
                    content += f"候选或历史镜头 {len(snap['uncommitted_shots'])} 个：尚未形成当前版本绑定，不计入就绪总量。\n"
            if shots and snap.get('delivery_paths'):
                content = f"已归档 {len(shots)} 镜。以下是重新制作时的复用检查，不影响归档播放。\n\n"
            ready = {row['shot_id'] for row in snap.get('ready_shots', [])}
            issues = snap.get('media_issues', {})
            labels = {'layout_revalidation_required':'需要按现行规则复核布局',
                      'layout_evidence_incomplete':'缺少完整布局记录'}
            for row in shots:
                sid = row['shot_id']
                issue = issues.get(sid, '待制作')
                label = '已就绪' if sid in ready else labels.get(issue.split(':')[0], issue)
                content += f"{sid} · {row.get('title', '')} · {row.get('renderer', '')} · {label}\n"
        elif part == 'captions':
            path = Path(self.plan.runtime_layout.output_dir)/'subtitles/caption-track.json'
            content = '书面稿 → 实测时间绑定 → 透明字幕轨 → 成片叠加\n'
            if path.is_file():
                from .caption_track import current_caption_track
                try:
                    receipt = current_caption_track(self.plan)
                    content += '当前字幕轨：' + str((receipt or {}).get('track_path') or '尚无有效回执')
                except ValueError as exc:
                    content += '需要重新制作：' + str(exc)
            else:
                content += '尚无字幕轨回执。'
        elif part == 'final':
            if snap.get('delivery_paths'):
                return '归档成片已核验。使用“播放成片”查看交付版本。'
            content = '规格统一 → 拼接与转场 → 音画封装 → 字幕叠加 → 输出检查 → 提交审阅\n\n'
            content += self.artifact_text(part)
        else:
            delivered = any(t['id'] == 'package.delivery' and t['status'] == 'completed' for t in snap.get('task_results', []))
            try:
                valid = self.artifact_paths('delivery')
            except (OSError, ValueError, KeyError):
                valid = []
            content = ('已交付，归档已通过当前校验\n' if delivered and valid else '复制 → 清单校验 → 归档提交\n')
            content += '\n'.join(valid) or '尚无通过当前输入与文件校验的正式归档。'
        return content

    def flow_text(self):
        snap = self.model.snapshot
        lines = ['实际产物依赖（执行排程与人工停点另列）']
        for part, inputs in snap.get('stage_dependencies', {}).items():
            source = ' + '.join(STAGES[key] for key in inputs) or ('用户讲稿' if snap.get('human_script_path') else '项目输入')
            lines.append(source+' → '+STAGES[part])
        versions = snap.get('current_versions', {})
        if versions:
            lines.append('\n当前产物版本：'+'；'.join(key+' '+str(ref.get('version', '未知'))[:12]
                                                   for key, ref in versions.items()))
        tasks = snap.get('task_results', [])
        if snap.get('human_script_path'):
            tasks = [row for row in tasks if row['id'] not in {
                'ingest.sources', 'explore.references', 'summarize.research', 'plan.research_brief'}]
        task_ids = {row['id'] for row in tasks}
        if tasks:
            lines.append('\n当前执行任务图（音频和字幕另由生产状态机调度）：')
            for row in tasks:
                inputs = [key for key in row.get('blocked_by', []) if key in task_ids]
                lines.append((' + '.join(inputs) or '本路径输入')+' → '+row['id']+' · '+row['status'])
        from .visual_preparation import enabled
        if enabled() or _read(self.plan, 'visual.preparation'):
            lines.append('获授权时：讲稿 → 画面预备；与配音并行，供镜头规划和制作参考（不是已渲染画面）')
        lines.append('字幕消费书面稿与实测时间；当前执行器在画面批次之后制作字幕。')
        lines.append('镜头引用原文区间和录音采样区间；样片与局部返工属于画面制作。')
        lines.append('修改讲稿或录音后，下游结果必须重新核验；返工影响以提交前显示的范围为准。')
        return '\n'.join(lines)

    def script_blocks(self):
        return _read(self.plan, 'narration.script').get('script_outline') or [
            {'segment_id': row.id, 'title': row.title, 'narration': ''} for row in self.plan.segments]

    def view_path(self, part, object_id=None):
        paths = self.artifact_paths(part, object_id)
        if paths:
            order = {'.mp4':0, '.wav':1, '.html':2, '.svg':3}
            return min(paths, key=lambda path: (order.get(Path(path).suffix.lower(), 4), path))
        if part in {'audio', 'batch', 'captions', 'final', 'delivery'}:
            raise ValueError('当前查看对象尚无匹配版本的有效文件，请先查看本页的执行与校验状态')
        from .execution_control import digest
        content = self.stage_text(part)
        path = self.log_path.parent/'console-views'/(part+'-'+digest(content)[:16]+'.txt')
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding='utf-8')
        return str(path)

    def artifact_paths(self, part, object_id=None):
        """Resolve only artifacts belonging to the viewed stage and current bindings."""
        from .production_assets import read_version
        import hashlib
        snap = self.model.snapshot
        plan = self._view_plan or self.plan
        if self._view_plan is None and self._cached_snapshot is not None and part in {'captions', 'batch', 'final'}:
            from .production_control import sync_routes
            from .production_graph import restore_tasks
            plan = deepcopy(self.plan)
            sync_routes(plan)
            restore_tasks(plan, snap)
            self._view_plan = plan
        if part == 'audio':
            if snap.get('audio_status', {}).get('status') != 'valid' or not snap.get('audio_master'):
                return []
            from .production_quality import require_audio_timing
            timing = require_audio_timing(plan, _read(plan, 'narration.script'))
            return [snap['audio_master']] if timing.get('complete_audio_path') == snap['audio_master'] else []
        if part == 'captions':
            from .caption_track import current_caption_track
            receipt = current_caption_track(plan)
            return [receipt['track_path']] if receipt else []
        if part in {'storyboard', 'batch'} and object_id:
            ref = snap.get('current_shots', {}).get(object_id)
            refs = [ref] if ref and any(s['shot_id'] == object_id for s in snap.get('ready_shots', [])) else []
        elif part == 'delivery' and snap.get('status') == 'complete' and (snap.get('delivery') or {}).get('archive'):
            # A committed archive is checked against its immutable receipt and
            # inventory, not the source code of today's renderer. New production
            # still goes through checkpoint/input validation before committing.
            ref = snap.get('current_versions', {}).get('delivery')
            refs = [ref] if ref else []
        elif part in {'batch', 'final', 'delivery'}:
            preview = snap.get('preview', {})
            kind = preview.get('producer_action') or ('batch' if 'segments' in preview else
                    'final' if preview.get('status') == 'review_video' else None)
            if part == 'final' and kind != 'final' or part == 'batch' and kind not in {'samples', 'batch', 'repair'}:
                return []
            from .production_control import checkpoint_binding
            checkpoint = 'final' if part in {'final', 'delivery'} else 'batch'
            targets = preview.get('segments') if checkpoint == 'batch' else None
            binding = preview.get('input_binding')
            if binding:
                if checkpoint_binding(plan, checkpoint, targets, control=snap) != binding:
                    return []
            elif part == 'final' and preview.get('input_bindings'):
                from .artifact_store import review_input_bindings
                if review_input_bindings(plan, snap.get('session_id', self.session_id)) != preview['input_bindings']:
                    return []
            elif not (snap.get('binding') and snap.get('checkpoint') in {checkpoint, 'storyboard' if checkpoint == 'batch' else checkpoint}
                      and checkpoint_binding(plan, snap['checkpoint'], snap.get('targets') or None, control=snap) == snap['binding']):
                return []
            ref = snap.get('current_versions', {}).get('delivery' if part == 'delivery' else 'preview')
            refs = [ref] if ref else []
        else:
            return []
        result = []
        for ref in refs:
            data = read_version(ref)
            for key, record in data.get('files', data).items():
                if not isinstance(record, dict) or not record.get('path') or not record.get('sha256'):
                    continue
                path = Path(record['path'])
                if path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest() == record['sha256']:
                    result.append(str(path))
        if part == 'delivery' and result:
            archive = (snap.get('delivery') or {}).get('archive', {})
            if not archive.get('path') or not archive.get('manifest') or not archive.get('manifest_sha256'):
                return []
            root = Path(archive['path']).resolve()
            manifest = Path(archive['manifest']).resolve()
            if not manifest.is_relative_to(root) or not manifest.is_file() or hashlib.sha256(manifest.read_bytes()).hexdigest() != archive['manifest_sha256']:
                return []
            inventory = json.loads(manifest.read_text(encoding='utf-8'))
            if inventory.get('archive_id') != archive.get('archive_id'):
                return []
            movie = None
            for item in inventory.get('files', []):
                path = (root/item['path']).resolve()
                if (not path.is_relative_to(root) or not path.is_file() or path.stat().st_size != item['bytes']
                        or hashlib.sha256(path.read_bytes()).hexdigest() != item['sha256']):
                    return []
                if item['path'] == 'delivery/final.mp4':
                    movie = path
            if object_id == 'movie':
                return [str(movie)] if movie else []
            return [str(root)]
        return result

    def artifact_text(self, part, object_id=None):
        try:
            paths = self.artifact_paths(part, object_id)
        except (OSError, ValueError, KeyError) as exc:
            return '当前成果校验未通过：'+str(exc)
        if paths:
            return '\n'.join(paths)
        if part in {'facts', 'narrative', 'script', 'storyboard'}:
            return '文本成果及版本见“成果”页；“打开”查看本页内容。配音与画面文件在对应页面。'
        return '当前查看对象尚无匹配版本的有效文件；历史文件不作为当前成果。'

    def plain_summary(self):
        snap = self.model.snapshot
        part = self.model.active_stage
        costs = snap.get('costs', {})
        known = '、'.join(f'{value:g} {currency}' for currency, value in costs.get('known_cost', {}).items()) or '尚无已知金额'
        state = ('已停止' if self.last_stopped else '已中断 / 待恢复' if snap.get('status') == 'running' and not snap.get('writer_active')
                 else {'ready':'待开始', 'running':'执行中', 'waiting_for_human':'等待审阅', 'blocked':'需要处理',
                       'cancelled':'已停止', 'complete':'已完成'}.get(snap.get('status'), snap.get('status')))
        return (f"{self.plan.title} · {state} · 当前 {STAGES.get(part, part)}\n"
                f"活动模型请求 {sum(self.model.counts(p)['requests'] for p in STAGES)}；活动工具调用 {sum(self.model.counts(p)['tools'] for p in STAGES)}；结果待核对 {len(snap.get('pending_requests', []))}；"
                f"未记录金额的请求 {costs.get('unknown_cost_attempts', 0)} 条；已知 {known}\n"
                '已知金额按账本最终依据计入；计算金额和供应商结算不重复相加。'
                )


def editable_script(plan, current):
    from .production_quality import fingerprint, script_content
    from .production_control import script_for_editing
    script = script_for_editing(plan, current)
    if not script.get('full_narration') or not script.get('narrative_contract'):
        raise ValueError('当前尚无已保存的完整讲稿草稿。')
    base = fingerprint(script_content(script['script_outline'], script['narrative_contract']))
    if script.get('editable_path'):
        path = Path(script['editable_path'])
        if not path.is_file():
            raise ValueError('原讲稿文件已缺失，请重新选择讲稿文件。')
        return path, base
    if script.get('editable_path'):
        path=Path(script['editable_path'])
        if not path.is_file():
            raise ValueError('human_manuscript_source_missing:请重新选择讲稿文件')
        return path,base
    path = Path(plan.runtime_layout.output_dir)/'manuscripts'/base/'讲稿.md'
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with path.open('xb') as handle:
            handle.write(script['full_narration'].encode('utf-8'))
    except FileExistsError:
        pass
    return path, base
