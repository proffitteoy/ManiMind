"""Read-only projection of production facts. Never resumes or approves work."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import math


STAGES = {
    'facts': '资料研究', 'narrative': '叙事路线', 'script': '讲稿',
    'audio': '配音与对齐', 'storyboard': '镜头规划', 'batch': '画面制作',
    'captions': '字幕', 'final': '成片检查', 'delivery': '交付',
}
TERMINAL = {'completed', 'failed', 'cancelled', 'interrupted', 'unknown', 'rejected'}
STATE_LABELS = {
    'started': '执行中', 'progress': '执行中', 'queued': '排队',
    'waiting_model': '等待模型响应', 'checking': '本地检查中', 'retrying': '正在修订',
    'completed': '执行结束', 'failed': '失败', 'paused': '暂停', 'cancelled': '已取消',
    'interrupted': '已中断', 'unknown': '结果待核对', 'rejected': '请求被拒绝',
}


def stage_key(value):
    return {'samples': 'batch', 'repair': 'batch'}.get(value, value) if isinstance(value, str) else None


def timestamp():
    return datetime.now(timezone.utc).isoformat()


def seconds_since(value, at=None):
    try:
        return max(0, (datetime.fromisoformat(at or timestamp()) - datetime.fromisoformat(value)).total_seconds())
    except (ValueError, TypeError):
        return 0


def measurement(event):
    """Only a finite, explicitly scoped denominator can produce a percentage."""
    data = event.get('measurement', event)
    if not isinstance(data, dict):
        return None
    done, total = data.get('completed'), data.get('total')
    if (type(done) not in (int, float) or type(total) not in (int, float)
            or not math.isfinite(done) or not math.isfinite(total) or total <= 0 or done < 0):
        return None
    unit = data.get('unit')
    if unit not in {'帧', '秒', '文件', '项', 'frames', 'seconds', 'files'}:
        return None
    return {'completed': min(done, total), 'total': total, 'unit': unit,
            'scope': data.get('scope') or event.get('step') or event.get('label', ''),
            'source': data.get('source', 'reported'), 'percent': min(100, 100 * done / total)}


class ProgressModel:
    """Keep objects, executions and children separate, including legacy events."""

    def __init__(self):
        self.executions = {}
        self.objects = {}
        self.phases = {}
        self.events = []
        self.seen = set()
        self.snapshot = {}
        self.active_stage = None
        self.run_id = None
        self.runs = {}
        self.last_change = None
        self.last_heartbeat = None

    def apply(self, event):
        if isinstance(event, str):
            if not event.startswith('[manimind-progress] '):
                return False
            try:
                event = json.loads(event[len('[manimind-progress] '):])
            except ValueError:
                return False
        if not isinstance(event, dict) or not all(isinstance(event.get(k), str) for k in ('kind', 'task', 'label')):
            return False
        event = dict(event)
        eid = event.get('event_id')
        if isinstance(eid, str):
            if eid in self.seen:
                return False
            self.seen.add(eid)
        at = event.get('at') if isinstance(event.get('at'), str) else timestamp()
        event['at'] = at
        state = event.get('state', 'progress')
        if not isinstance(state, str):
            state = event['state'] = 'progress'
        part = stage_key(event.get('part') or event.get('action') or self.active_stage or 'facts')
        if part not in STAGES:
            part = self.active_stage or 'facts'
        event['part'] = part
        run = str(event.get('run_id') or self.run_id or 'legacy')
        event['run_id'] = run
        new_run = run not in self.runs
        previous_run = self.runs.get(run, {})
        self.runs[run] = {**previous_run, 'started_at': previous_run.get('started_at', at), 'last_at': at}
        if self.run_id is None or new_run or event['kind'] == 'run' and state == 'started':
            self.run_id = run
            self.last_change = self.last_heartbeat = None
        if event['kind'] == 'run':
            self.runs[run].update(state=state, command=event.get('command'))
            if state in TERMINAL:
                self.runs[run]['finished_at'] = at
            self.events.append(event)
            return True
        if event['kind'] == 'heartbeat':
            if run == self.run_id:
                self.last_heartbeat = at
            return True
        if run == self.run_id:
            self.last_change = at
        self.events.append(event)
        if event['kind'] == 'phase':
            identity = str(event.get('stage_run_id') or f'{run}:{part}')
            previous_phase = self.phases.get(identity, {})
            self.phases[identity] = {**event, 'started_at': previous_phase.get('started_at', at)}
            if state == 'started':
                self.active_stage = part
            # A phase end says nothing about unfinished children or approval.
            return True
        if event['kind'] not in {'task', 'request', 'operation', 'artifact'}:
            return True
        obj_id = str(event.get('object_id') or event.get('shot_id') or event['task'])
        obj_key = (part, obj_id)
        obj = self.objects.setdefault(obj_key, {'id': obj_id, 'part': part, 'executions': []})
        if run == self.run_id:
            obj['observed_run'] = run
        if run == self.run_id or 'label' not in obj:
            obj.update(label=event.get('object_label') or event.get('shot_title') or obj.get('label') or event['label'],
                       kind=event.get('object_kind') or obj.get('kind') or ('shot' if event.get('shot_id') else 'work'))
        if run == self.run_id and state in {'started', 'retrying'} and event['kind'] in {'task', 'operation'}:
            obj['ready'] = False
        execution = str(event.get('execution_id') or event.get('invocation_id') or event.get('trace_id')
                        or f"{event.get('stage_run_id', run)}:{obj_id}:{event['task']}:{event.get('step', '')}")
        if execution in self.executions and self.executions[execution].get('run_id') != run:
            execution = run+':'+execution
        parent = event.get('parent_id')
        if parent in self.executions and self.executions[parent].get('run_id') != run:
            event['parent_id'] = run+':'+parent
        previous = self.executions.get(execution, {})
        row = {**previous, **event, 'execution_id': execution, 'object_key': obj_key,
               'started_at': previous.get('started_at', at), 'sequence': len(self.events)}
        if previous.get('step') != event.get('step') or previous.get('label') != event['label']:
            row.pop('measurement', None)
            row['step_started_at'] = at
        if state == 'waiting_model' and previous.get('state') != state:
            row['wait_started_at'] = at
        measured = measurement(event)
        if measured:
            row['measurement'] = measured
        if state in TERMINAL:
            row['finished_at'] = at
        else:
            row.pop('finished_at', None)
        self.executions[execution] = row
        if execution not in obj['executions']:
            obj['executions'].append(execution)
        if run == self.run_id and event['kind'] == 'artifact':
            # Only writers/receipt validation may assert readiness, never a role end.
            obj['ready'] = event.get('ready') is True
            obj['version'] = event.get('version')
            obj['ready_run'] = run if obj['ready'] and not event.get('reused') else None
        return True

    def reconcile(self, snapshot, *, owner_active=False):
        self.snapshot = snapshot
        self.active_stage = stage_key(snapshot.get('checkpoint') if snapshot.get('status') == 'waiting_for_human'
                                      else snapshot.get('action', 'facts'))
        for row in self.executions.values():
            if row['kind'] == 'request' and row.get('state') not in {'completed', 'rejected'}:
                known = snapshot.get('request_results', {}).get(row.get('attempt_id'))
                if known in {'succeeded', 'truncated', 'rejected'}:
                    row['state'] = 'rejected' if known == 'rejected' else 'completed'
                    row['request_result'] = known
                    row.setdefault('finished_at', row['at'])
        current_running = owner_active and self.runs.get(self.run_id, {}).get('state') not in TERMINAL
        for row in self.executions.values():
            if not current_running or row.get('run_id') != self.run_id:
                if row.get('state') not in TERMINAL:
                    row['state'] = 'unknown' if row['kind'] == 'request' else 'interrupted'
                    # Last observed business time, not the time the UI reopened.
                    row['finished_at'] = row['at']
        for phase in self.phases.values():
            if not current_running or phase.get('run_id') != self.run_id:
                if phase.get('state') not in TERMINAL:
                    phase['state'] = 'interrupted'
        # Current, validated receipts supersede historical artifact events.
        valid = snapshot.get('ready_shots')
        if valid is not None:
            for (part, _), obj in self.objects.items():
                if part == 'batch' and obj['kind'] == 'shot':
                    obj['ready'] = False
            for shot in valid:
                key = ('batch', shot['shot_id'])
                obj = self.objects.setdefault(key, {'id': shot['shot_id'], 'part': 'batch', 'executions': []})
                obj.update(kind='shot', label=shot.get('title', shot['shot_id']), ready=True)

    def stages(self):
        snap = self.snapshot
        keys = list(snap.get('stage_dependencies', STAGES))
        if 'narrative' in keys and not snap.get('has_narrative', bool(snap.get('narrative_options') or snap.get('narrative_first_required'))):
            keys.remove('narrative')
        approvals = {stage_key(r['checkpoint']) for r in snap.get('approvals', [])}
        shots = {row['shot_id'] for row in snap.get('shots', [])}
        covered = {sid for row in snap.get('approvals', []) if row['checkpoint'] == 'batch' for sid in row.get('targets', [])}
        covered.update(sid for row in snap.get('approvals', []) if row['checkpoint'] == 'storyboard'
                       for sid in row.get('sample_bindings', {}) if sid not in row.get('revoked_samples', []))
        if not shots or not shots.issubset(covered) or not shots.issubset({row['shot_id'] for row in snap.get('ready_shots', [])}):
            approvals.discard('batch')
        if snap.get('audio_status', {}).get('status') == 'unavailable':
            approvals.discard('audio')
        result = []
        for key in keys:
            active = (key == self.active_stage and snap.get('writer_active')) or any(
                r['state'] not in TERMINAL | {'queued', 'paused'} for r in self.rows(key))
            history = [r for r in self.phases.values() if r['part'] == key
                       and r.get('run_id') == snap.get('display_run_id', self.run_id)]
            phase = history[-1] if history else {}
            version_key = {'script':'script', 'audio':'audio', 'storyboard':'storyboard',
                           'final':'preview', 'delivery':'delivery', 'narrative':'narrative'}.get(key)
            recorded = bool(snap.get('current_versions', {}).get(version_key) or key == 'facts' and snap.get('facts_binding'))
            complete = snap.get('status') == 'complete' and bool(snap.get('delivery_paths'))
            state = ('需要复核' if key == 'delivery' and snap.get('delivery_issue') else
                     '已完成' if key == 'delivery' and complete else
                     '需要复核' if key == 'captions' and snap.get('caption_issue') else
                     '已完成' if key == 'captions' and snap.get('captions_ready') else
                     '等待审阅' if key == self.active_stage and snap.get('status') == 'waiting_for_human' else
                     '需要处理' if key == 'audio' and snap.get('audio_status', {}).get('status') == 'unavailable' else
                     '需要处理' if key == self.active_stage and snap.get('status') == 'blocked' else
                     '活动中' if active else '已批准' if key in approvals else
                     '需要复核' if key == 'batch' and snap.get('media_issues') else
                     '已完成' if complete or key == 'facts' and snap.get('facts_binding') else
                     '已生成' if recorded else
                     '待继续' if key == self.active_stage or phase.get('state') else '待执行')
            result.append({'key': key, 'label': STAGES[key], 'status': state,
                           'inputs': snap.get('stage_dependencies', {}).get(key, []),
                           'elapsed_seconds': seconds_since(phase.get('started_at'),
                               phase.get('at') if phase.get('state') in TERMINAL or not snap.get('writer_active') else None)
                               if phase else None})
        return result

    def rows(self, part, *, include_history=False):
        rows = []
        visible_run = self.snapshot.get('display_run_id', self.run_id)
        for key, obj in self.objects.items():
            if key[0] != part:
                continue
            if not include_history and obj.get('observed_run') != visible_run and not (
                    part == 'batch' and obj.get('ready') and obj.get('kind') == 'shot'):
                continue
            shots = self.snapshot.get('shots', [])
            if not include_history and part == 'batch' and obj.get('kind') == 'shot' and shots and not any(
                    r['shot_id'] == obj['id'] for r in shots):
                continue
            history = [self.executions[e] for e in obj['executions']
                       if include_history or self.executions[e].get('run_id') == visible_run]
            # Transport/tool children describe activity without overwriting the business label.
            active = [r for index, r in enumerate(history) if r.get('state') not in TERMINAL
                      and (r.get('state') != 'queued' or index == len(history)-1)]
            latest = max(active or history or [{}], key=lambda r:r.get('sequence', 0))
            parent = self.executions.get(latest.get('parent_id'), {}) if latest.get('kind') == 'request' else {}
            rows.append({**obj, 'activity': parent.get('label') or latest.get('label', '有效产物'),
                         'state': latest.get('state', 'completed'), 'measurement': latest.get('measurement'),
                         'detail': latest.get('detail', ''), 'history': history,
                         'tokens': latest.get('tokens'),
                         'elapsed_seconds': seconds_since(latest.get('step_started_at', latest.get('started_at')), latest.get('finished_at')),
                         'execution_seconds': seconds_since(latest.get('started_at'), latest.get('finished_at')),
                         'wait_seconds': seconds_since(latest.get('wait_started_at'))
                            if latest.get('state') == 'waiting_model' else 0})
        return rows

    def counts(self, part):
        rows = self.rows(part)
        ready = [r for r in rows if r.get('ready')]
        visible_run = self.snapshot.get('display_run_id', self.run_id)
        fresh = [r for r in ready if r.get('ready_run') == visible_run]
        return {'objects': len(rows), 'ready': len(ready), 'new': len(fresh), 'reused': len(ready) - len(fresh),
                'active': sum(r['state'] not in TERMINAL | {'queued', 'paused'} for r in rows),
                'queued': sum(r['state'] == 'queued' for r in rows),
                'failed': sum(r['state'] == 'failed' and not r.get('ready') for r in rows),
                'requests': sum(r['kind'] == 'request' and r.get('state') not in TERMINAL
                                for r in self.executions.values() if r['part'] == part and r.get('run_id') == visible_run),
                'tools': sum(self.is_tool(r) and r.get('state') not in TERMINAL
                             for r in self.executions.values() if r['part'] == part and r.get('run_id') == visible_run)}

    @staticmethod
    def is_tool(row):
        return row.get('kind') == 'operation' and bool(row.get('tool') or row.get('parent_id') and row.get('step') in {
            'read_source', 'write_source', 'patch_source', 'check_source', 'render_candidate',
            'inspect_candidate', 'read_evidence', 'submit_candidate'})

    def run_seconds(self):
        run = self.runs.get(self.run_id)
        if not run:
            return None
        end = run.get('finished_at')
        if not end and not self.snapshot.get('writer_active'):
            end = run['last_at']
        return seconds_since(run['started_at'], end)

    def requests_text(self, part=None, object_id=None):
        lines = []
        for row in self.executions.values():
            if row.get('run_id') != self.snapshot.get('display_run_id', self.run_id) or part and row['part'] != part:
                continue
            if object_id and row['object_key'][1] != object_id:
                continue
            if row['kind'] not in {'request', 'operation'}:
                continue
            kind = '工具调用' if self.is_tool(row) else '本地操作' if row['kind'] == 'operation' else '模型请求'
            elapsed = seconds_since(row['started_at'], row.get('finished_at'))
            lines.append(f"{kind} · {row.get('tool') or row['label']} · {row['object_key'][1]} · "
                         f"{STATE_LABELS.get(row['state'], row['state'])} · {elapsed:.0f} 秒")
            if row.get('detail'):
                lines.append('  '+str(row['detail']))
        return '\n'.join(lines) or '当前运行尚无模型请求或工具调用；旧记录在历史中。'

    def details(self, part, object_id=None):
        rows = self.rows(part, include_history=True)
        if object_id is not None:
            rows = [r for r in rows if r['id'] == object_id]
        lines = []
        for row in rows:
            lines.append(row['label'])
            for item in row['history']:
                outcome = item.get('outcome')
                unit = ('制作单元 '+str(item['unit_id'])+' · ') if item.get('unit_id') else ''
                lines.append(f"  {item['at']} · 运行 {item['run_id'][:12]} · {unit}{item['label']} · {STATE_LABELS.get(item.get('state'), item.get('state'))}"
                             + (' · ' + str(outcome) if outcome else '')
                             + (' · ' + item['detail'] if item.get('detail') else ''))
        return '\n'.join(lines) or '尚无执行记录；打开工作台不会开始制作。'
