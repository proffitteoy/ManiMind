"""Project-owned human checkpoints and bounded, resumable work lists."""
from __future__ import annotations

from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
from typing import Any
from functools import wraps

from .artifact_store import output_path_for_key
from .context_assembly import PromptSectionCache
from .execution_control import PROFILES, digest, ledger_summary, now, work_input_sha256, worker_limit
from .models import PipelineStage, SegmentModality, TaskStatus
from .runtime_store import _write_json, load_execution_task_snapshot, persist_plan_snapshot

CHECKPOINTS = ('facts', 'script', 'audio', 'storyboard', 'batch', 'final')
HUMAN_CHECKPOINTS = CHECKPOINTS[1:]
LISTENING_CHECKS = ('pronunciation','sentence_flow','voice_consistency','prosody')


def state_path(plan) -> Path:
    return Path(plan.runtime_layout.project_context_dir) / 'production-control.json'


def _legacy_control(plan) -> dict:
    path = state_path(plan)
    state = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {
        'version': 2, 'status': 'ready', 'action': 'facts', 'approvals': [],
        'revisions': {}, 'feedback': [], 'batch_size': 3, 'completed_batches': []}
    if state.get('checkpoint')=='facts' and state['status']=='waiting_for_human':
        state = {**state,'status':'ready','action':'facts','version':2}
    if state.get('version',1)==1 and state.get('action') not in {'facts','script'}:
        script_path=output_path_for_key(plan,'unused',f'{plan.project_id}.narration.script')
        script=json.loads(script_path.read_text(encoding='utf-8')) if script_path.is_file() else {}
        if script and script.get('writing_version')!=3:
            # Read-only migration preview. Persist only after explicit advance;
            # old decisions remain exact historical records, never new approvals.
            state={**state,'version':2,'status':'ready','action':'facts','checkpoint':None,
                'targets':[],'active_work':None,'rebuild_facts':True,
                'legacy_approvals':[*(state.get('legacy_approvals') or []),*state.get('approvals',[])],
                'approvals':[], 'rewrite_script':True}
            if script.get('project_id')==plan.project_id and isinstance(script.get('planner_brief'),dict):
                state['script_draft']=str(script_path)
    return state


def load_control(plan) -> dict:
    from .production_graph import read
    return read(plan)


def _export_projection(plan, state):
    """Compatibility output, never read by a migrated project's scheduler."""
    _write_json(state_path(plan), state)



def active_feedback(plan) -> list[dict]:
    records=[]
    references=load_control(plan).get('feedback',[])
    if not references:
        return records
    root=Path(plan.runtime_layout.session_context_root).resolve()
    for reference in references:
        if reference.get('resolved'):
            continue
        path=Path(reference['path']).resolve()
        if not path.is_relative_to(root) or hashlib.sha256(path.read_bytes()).hexdigest()!=reference['sha256']:
            raise ValueError('feedback_reference_changed')
        records.append(json.loads(path.read_text(encoding='utf-8')))
    return records


@contextmanager
def project_lock(plan):
    """OS lock releases on crash; the persistent running record does not."""
    root = Path(plan.runtime_layout.project_context_dir)
    root.mkdir(parents=True, exist_ok=True)
    with (root/'production.lock').open('a+b') as handle:
        handle.seek(0, 2)
        if not handle.tell():
            handle.write(b'0')
            handle.flush()
        handle.seek(0)
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError('project_execution_in_progress') from exc
        try:
            yield
        finally:
            handle.seek(0)
            if os.name == 'nt':
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle, fcntl.LOCK_UN)


def _read(plan, name: str) -> dict:
    path = output_path_for_key(plan, 'unused', f'{plan.project_id}.{name}')
    return json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}


def _write(plan, name: str, payload: dict) -> None:
    _write_json(output_path_for_key(plan, 'unused', f'{plan.project_id}.{name}'), payload)


def _sources(plan) -> dict:
    paths = plan.source_bundle.source_paths()
    return {str(p): hashlib.sha256(Path(p).read_bytes()).hexdigest() for p in paths}


def _visual_bindings() -> dict:
    from .swiss_production import SKILL
    root=Path(__file__).resolve().parents[2]
    paths=[root/'configs/visual-style.json',*[p for p in SKILL.rglob('*') if p.is_file()]]
    return {str(p):hashlib.sha256(p.read_bytes()).hexdigest() for p in paths}


def _work_bindings(plan,action: str) -> dict:
    root=Path(__file__).resolve().parents[2]
    paths=[root/'src/manimind/prompt_system.py',root/'src/manimind/context_assembly.py']
    paths+=list((root/'resources/prompts').rglob('*.md'))
    if action=='script':
        paths+=list((root/'resources/skills/mathematician-humanizer').rglob('*.md'))
    project=Path(plan.runtime_layout.project_context_dir)
    draft=load_control(plan).get('script_draft')
    if draft and action in {'facts','script'}:
        paths.append(Path(draft))
    paths.append(project/'execution-policy.json')
    if action!='facts':
        paths += [output_path_for_key(plan,'unused',f'{plan.project_id}.{key}')
                  for key in ('research.summary','formula.catalog','glossary')]
    if action in {'audio','batch','samples','repair','captions','final'}:
        paths.append(output_path_for_key(plan,'unused',f'{plan.project_id}.narration.script'))
    if action == 'audio':
        paths += [root/'src/manimind/executor.py',root/'src/manimind/tts.py',root/'src/manimind/audio_timeline.py',
                  root/'src/manimind/audio_quality.py',root/'configs/speech-pronunciation.json']
        if os.environ.get('MANIMIND_TTS_PROVIDER')=='vibevoice':
            paths.append(root/'src/manimind/local_speech.py')
            for name in ('MANIMIND_LOCAL_TTS_MODEL_DIR','MANIMIND_LOCAL_ASR_MODEL_DIR'):
                if os.environ.get(name): paths.append(Path(os.environ[name])/'manimind-model.json')
            if os.environ.get('MANIMIND_LOCAL_SPEECH_REFERENCE_AUDIO'):
                paths.append(Path(os.environ['MANIMIND_LOCAL_SPEECH_REFERENCE_AUDIO']))
    if action in {'storyboard','batch','samples','repair','captions','final'}:
        paths += [project/'audio-timeline.json',project/'timing_manifest.json']
    if action in {'batch','captions','final'}:
        paths.append(root/'src/manimind/caption_track.py')
    if action in {'batch','samples','repair','final'}:
        paths.append(output_path_for_key(plan,'unused',f'{plan.project_id}.storyboard.master'))
    if action in {'batch','samples','repair'}:
        paths += [root/'src/manimind'/name for name in (
            'agent_harness.py', 'llm_client.py', 'execution_control.py',
            'worker_adapters.py', 'visual_quality.py')]
        paths.append(root/'pyproject.toml')
    if action=='final':
        paths.append(output_path_for_key(plan,'unused',f'{plan.project_id}.review.evidence'))
    bindings={**_sources(plan),**{str(p):hashlib.sha256(p.read_bytes()).hexdigest() for p in paths if p.is_file()}}
    if action=='audio' and os.environ.get('MANIMIND_TTS_PROVIDER')=='vibevoice':
        bindings['local_speech_configuration']=work_input_sha256('local_speech_configuration')
    if action in {'storyboard','batch','samples','repair','final'}:
        bindings.update(_visual_bindings())
    return bindings


def checkpoint_binding(plan, checkpoint: str, targets=None, control=None) -> str:
    from .production_assets import checkpoint_identity
    return checkpoint_identity(plan, checkpoint, control or load_control(plan), targets)


def sync_routes(plan) -> None:
    """Approved/draft media choices determine task ownership, not formula presence."""
    from .workflow import build_worker_tasks, build_execution_tasks, build_review_checkpoints, build_agent_profiles
    board = _read(plan,'storyboard.master')
    if load_control(plan).get('action') in {'facts','script','audio'}:
        board={}
    if board.get('shots'):
        from .production_assets import shot_view
        rows=shot_view(plan,board['shots'])
        sync_script_segments(plan,rows)
    else:
        rows=_read(plan,'narration.script').get('script_outline',[])
        if rows:
            sync_script_segments(plan,rows)
    choices = board.get('media_choices')
    if not choices:
        return
    by_segment = {c['segment_id']: c for c in choices}
    if set(by_segment) != {s.id for s in plan.segments} or len(choices) != len(by_segment):
        raise ValueError('media_choice_coverage_required')
    workers = []
    for segment in plan.segments:
        choice = by_segment[segment.id]
        if choice.get('renderer') not in {'html', 'manim', 'svg'} or not str(choice.get('reason', '')).strip():
            raise ValueError('media_choice_reason_required')
        effective = replace(segment, modality=SegmentModality(choice['renderer']))
        workers.extend(w for w in build_worker_tasks(plan.project_id, effective)
                       if w.worker.value == choice['renderer'])
    old = {t.id: t for t in plan.execution_tasks}
    generated = build_execution_tasks(plan.project_id, workers)
    for task in generated:
        if task.id in old:
            previous = old[task.id]
            for name in ('status', 'blocked_reason', 'blocked_at', 'last_progress', 'last_progress_at'):
                setattr(task, name, getattr(previous, name))
    plan.tasks = workers
    plan.agent_profiles = build_agent_profiles(plan.project_id,workers)
    plan.execution_tasks = generated
    plan.review_checkpoints = build_review_checkpoints(plan.project_id, workers)


def sync_script_segments(plan, rows) -> None:
    from .models import SegmentSpec
    from .workflow import build_worker_tasks, build_execution_tasks, build_agent_profiles, build_review_checkpoints
    old = {t.id:t for t in plan.execution_tasks}
    plan.segments = [SegmentSpec(id=r['segment_id'],title=r.get('title',r['segment_id']),
        goal=r.get('goal') or r.get('purpose',''),narration=r['narration'],
        formulas=r.get('formulas',[]),modality=SegmentModality(r.get('modality','hybrid')),
        estimated_seconds=r.get('estimated_seconds',20)) for r in rows]
    plan.tasks = [task for segment in plan.segments for task in build_worker_tasks(plan.project_id,segment)]
    plan.execution_tasks = build_execution_tasks(plan.project_id,plan.tasks)
    for task in plan.execution_tasks:
        if task.id in old:
            for name in ('status', 'blocked_reason', 'blocked_at', 'last_progress', 'last_progress_at'):
                setattr(task, name, getattr(old[task.id], name))
    plan.agent_profiles = build_agent_profiles(plan.project_id,plan.tasks)
    plan.review_checkpoints = build_review_checkpoints(plan.project_id,plan.tasks)


def _media_valid(plan,task_id: str) -> bool:
    from .production_quality import require_media_quality
    entries=[e for e in _read(plan,'review.evidence').get('render_evidence',[]) if e.get('task_id')==task_id]
    if len(entries)!=1:return False
    try:
        require_media_quality(entries)
        from .production_assets import read_version
        reference=load_control(plan).get('media_versions',{}).get(entries[0]['segment_id'])
        if reference:
            files=read_version(reference)['files']
            for name,value in files.items():
                if Path(name).name in {'card-wall-index.html','swiss-index.html'}:continue
                if not Path(name).is_file() or hashlib.sha256(Path(name).read_bytes()).hexdigest()!=value['sha256']:
                    return False
    except (ValueError,OSError,KeyError,RuntimeError):
        return False
    return True


def work_list(plan, action: str | None = None, targets: list[str] | None = None, *,
              shot_id: str | None = None, new_revision: bool = False) -> dict:
    """Offline task estimates; finite limits exist only in explicit policy."""
    state = load_control(plan)
    action = action or state.get('action', 'facts')
    targets = targets or state.get('targets', [])
    rows = []
    policy_path = Path(plan.runtime_layout.project_context_dir)/'execution-policy.json'
    policy = json.loads(policy_path.read_text(encoding='utf-8')) if policy_path.exists() else {}
    from .execution_control import repair_limit
    corrections = repair_limit(plan)
    def add(stage, task, profile, count=1, target='', recipes=None):
        resources = {**PROFILES[profile],**policy.get('profiles',{}).get(profile,{})}
        explicit=policy.get('profiles',{}).get(profile,{})
        send_limit=policy.get('max_sends_per_operation')
        rows.append({'stage':stage, 'task_id':task, 'targets':[target], 'profile':profile,
                     'resources':resources,
                     'planned_operations':count, 'recipes':recipes,
                     'estimated_sends':count*(min(1+corrections,send_limit) if send_limit is not None else 1+corrections),
                     'max_sends':count*send_limit if send_limit is not None else None,
                     **{'max_'+key:explicit[key]*count*send_limit
                        if explicit.get(key) is not None and send_limit is not None else None
                        for key in ('input_bytes','output_tokens','images')}})
    if action == 'facts':
        from .executor import _source_chunks, _research_merge_count
        count=len(_source_chunks(plan))
        add('summarize', 'explore.references', 'research',count)
        add('summarize', 'summarize.research', 'research',_research_merge_count(count))
    if action in {'facts', 'script'}:
        add('plan', 'plan.research_brief', 'script')
        add('plan', 'plan.storyboard', 'script', 2+2*corrections,
            recipes=['continuous-script', 'coordinator-storyboard', 'script-repair', 'humanizer-editorial'])
        add('plan', 'plan.storyboard', 'text_audit', 2+2*corrections, recipes=['script-preflight'])
    elif action == 'audio':
        script = _read(plan, 'narration.script')
        timing_path = Path(plan.runtime_layout.project_context_dir)/'timing_manifest.json'
        provider = os.environ.get('MANIMIND_TTS_PROVIDER','powershell_sapi')
        if provider not in {'pocket_tts','f5_tts'}:
            add('plan','audio.spoken-reading','script',1+corrections,'audio',recipes=['spoken-reading'])
            add('plan','audio.spoken-reading-audit','text_audit',1+corrections,'audio',recipes=['spoken-reading-audit'])
        add('plan', 'audio.complete_narration', 'tts',1,'audio')
        rows[-1]['synthesis_scope']='complete_narration'
        if provider not in {'remote_speech','elevenlabs'}:
            rows[-1].update(max_sends=0,estimated_sends=0,max_input_bytes=0,max_output_tokens=0,max_images=0,local_compute=True)
        if provider in {'pocket_tts','f5_tts'}:
            rows[-1]['blocking_reason']='当前后端依赖独立短块生成，不支持整稿连续配音。'
        if timing_path.exists():
            for row in rows:
                row['reuse'] = 'verify_existing_waveform_first'
    elif action == 'storyboard':
        add('plan', 'plan.storyboard', 'script', 2, recipes=['audio-visual-plan', 'swiss-shot-plan'])
    elif action in {'batch', 'samples', 'repair'}:
        master = _read(plan, 'storyboard.master')
        shots = master.get('swiss_shots', [])
        if not shots:
            for entry in _read(plan,'review.evidence').get('render_evidence',[]):
                receipt=entry.get('metadata',{}).get('swiss_production')
                if receipt and Path(receipt['plan_path']).is_file():
                    shots += json.loads(Path(receipt['plan_path']).read_text(encoding='utf-8')).get('shots',[])
        for task in plan.execution_tasks:
            sid = task.id.rsplit('.',1)[0].removeprefix('render.')
            if task.stage != PipelineStage.DISPATCH or sid not in targets:
                continue
            local_shots = [s['shot_id'] for s in shots if s['segment_id'] == sid]
            chosen_shot = (state.get('shot_id') if shot_id is None else shot_id) if action == 'repair' else None
            for target in (local_shots or [sid]):
                if chosen_shot and target != chosen_shot:
                    continue
                add('dispatch', task.id, task.owner_role.removesuffix('_worker'), target=target)
    if action in {'batch','captions'}:
        add('post_produce','captions.render','manim',1,'captions')
        rows[-1].update(max_sends=0,estimated_sends=0,max_input_bytes=0,max_output_tokens=0,max_images=0,local_compute=True)
    elif action == 'final':
        # Every physical shot (or CE/SVG segment) has four required frames.
        # Packing can merge work, so one operation per unit is an upper bound.
        evidence = _read(plan, 'review.evidence').get('render_evidence', [])
        scripts={s['segment_id']:s for s in _read(plan,'narration.script').get('script_outline',[])}
        counts={'audit':0,'visual_audit':0}
        for entry in evidence:
            if entry.get('metadata',{}).get('dispatch_decision')=='skipped_by_plan':continue
            profile='audit' if scripts.get(entry['segment_id'],{}).get('formulas') else 'visual_audit'
            counts[profile]+=max(1,len(entry.get('metadata',{}).get('swiss_production',{}).get('shots',[])))
        for profile,count in counts.items():
            if count:add('review','review.outputs',profile,count,recipes=['visual-unit-review'])
        add('review','review.outputs','text_audit',1,recipes=['review-draft'])
    def reuse(row,reason):
        row.update(planned_operations=0,max_sends=0,estimated_sends=0,max_input_bytes=0,max_output_tokens=0,max_images=0,reuse=reason)
    if action=='facts' and not new_revision and not state.get('rebuild_facts') and all(_read(plan,k) for k in ('research.summary','glossary','formula.catalog')):
        if (Path(plan.runtime_layout.project_context_dir)/'humanizer-evidence.json').is_file():
            for row in rows:
                if row['stage']=='summarize':reuse(row,'existing_verified_source_candidates')
    if action=='script' and not new_revision and not state.get('rewrite_script'):
        from .production_quality import require_preproduction
        try:
            require_preproduction(_read(plan,'narration.script'),plan)
        except (ValueError,KeyError,OSError):
            pass
        else:
            for row in rows:reuse(row,'current_script_and_bound_audits')
    if action=='audio' and not new_revision and not state.get('redo_audio'):
        from .production_quality import require_audio_timing
        try:
            require_audio_timing(plan,_read(plan,'narration.script'))
        except (ValueError,RuntimeError,KeyError,OSError):
            pass
        else:
            for row in rows:reuse(row,'verified_existing_waveform')
    if action in {'batch','samples'}:
        completed={t.id for t in plan.execution_tasks if t.status==TaskStatus.COMPLETED}
        verified={}
        for row in rows:
            if row['task_id'] in completed:
                if row['task_id'] not in verified:verified[row['task_id']]=_media_valid(plan,row['task_id'])
                if verified[row['task_id']]:reuse(row,'verified_completed_media_reused_for_preview')
    from .llm_client import load_llm_runtime_config
    from .execution_control import _price, _valid_policy, request_reservation
    _valid_policy(policy)
    cfg=load_llm_runtime_config(require_secrets=False)
    known,unknown={},0
    for row in rows:
        profile=row['profile']
        if row['task_id']=='audio.spoken-reading-audit':
            selected=cfg.review
            route,model=selected.route_name,selected.model
            endpoint=selected.base_url+('/responses' if selected.wire_api=='responses' else '/chat/completions')
        elif profile=='tts':
            provider=os.environ.get('MANIMIND_TTS_PROVIDER','powershell_sapi').strip()
            model=(os.environ.get('ELEVENLABS_MODEL','eleven_multilingual_v2') if provider=='elevenlabs'
                   else os.environ.get('MANIMIND_SPEECH_MODEL','qwen3-tts-1.7b-customvoice'))
            endpoint=(f"https://api.elevenlabs.io/v1/text-to-speech/{os.environ.get('ELEVENLABS_VOICE_ID','<voice-id>')}/with-timestamps?output_format=pcm_24000"
                      if provider=='elevenlabs' else os.environ.get('MANIMIND_SPEECH_BASE_URL','http://127.0.0.1:17666').rstrip('/')+'/v1/audio/speech')
            route=provider
        else:
            selected=(cfg.review if profile in {'audit','text_audit','visual_audit'}
                      else cfg.primary if row['task_id']=='summarize.research' else cfg.worker)
            route,model=selected.route_name,selected.model
            endpoint=selected.base_url+('/responses' if selected.wire_api=='responses' else '/chat/completions')
        row['route']={'name':route,'model':model,'endpoint':endpoint} if not row.get('local_compute') else {'name':'local'}
        row['known_cost_upper']={}
        row['unknown_cost_sends']=0
        if row['max_sends']==0:continue
        price=_price(policy,route,model,endpoint)
        _,reserved=request_reservation(row['resources'],row['resources']['input_bytes'],row['resources']['images'],price)
        if reserved is None or row['max_sends'] is None or row['max_input_bytes'] is None or row['max_images'] is None:
            row['unknown_cost_sends']=row['estimated_sends'];unknown+=row['estimated_sends']
        else:
            amount=reserved*row['max_sends']
            row['known_cost_upper']={price['currency']:amount}
            known[price['currency']]=known.get(price['currency'],0)+amount
    result = {'action':action, 'targets':targets, 'allowed':rows,
              'bindings':_work_bindings(plan,action),
              'totals':{k:None if any(r[k] is None for r in rows) else sum(r[k] for r in rows)
                        for k in ('max_sends','max_input_bytes','max_output_tokens','max_images','estimated_sends')},
              'pricing':{'known_cost_upper':known,'unknown_cost_sends':unknown,'budget':policy.get('budget'),
                         'basis':'Only explicit finite limits yield an upper bound; estimated_sends is a planning estimate, not an enforced limit.'}}
    result['work_id'] = digest({'work':result, 'revision':state['revisions'], 'sources':_sources(plan)})
    return result


def _agent_work_binding(plan, state, row, target):
    """Freeze a dispatch slot; the runner additionally binds its exact prompt/tools."""
    segment = row['task_id'].rsplit('.', 1)[0].removeprefix('render.')
    revisions = state.get('revisions', {})
    return {'version': 1, 'project_id': plan.project_id,
            'project_root': str(Path(plan.runtime_layout.project_context_dir).resolve()),
            'stage': row['stage'], 'task_id': row['task_id'], 'target': target,
            'role': row['profile'] + '_worker', 'resources': row['resources'],
            'route': row['route'], 'inputs': state['active_work'].get('bindings', {}),
            'revision': [revisions.get(segment, 0), revisions.get(target, 0)]}


def prepare_agent_work_refs(plan, state):
    """Graph-only writer of stable references to short-term worker workspaces."""
    from .bootstrap import sanitize_identifier
    from .execution_control import RequestBlocked

    sessions = Path(plan.runtime_layout.session_context_root).resolve()
    refs = state.setdefault('agent_work_refs', {})
    for row in (state.get('active_work') or {}).get('allowed', []):
        if row['stage'] != 'dispatch' or row['profile'] not in {'manim', 'svg', 'html'} or row.get('reuse'):
            continue
        for target in row['targets']:
            key = digest([row['stage'], row['task_id'], target])
            binding = _agent_work_binding(plan, state, row, target)
            slot_id = digest(binding)
            previous = refs.get(key)
            same = previous is not None and previous.get('slot_id') == slot_id
            origin = previous.get('origin_session') if same else sanitize_identifier(state['session_id'])
            if not isinstance(origin, str) or sanitize_identifier(origin) != origin:
                raise RequestBlocked('agent_work_reference_invalid')
            directory = (sessions / origin / 'agent-work' / slot_id).resolve()
            if not directory.is_relative_to(sessions):
                raise RequestBlocked('agent_work_reference_outside_sessions')
            if same and Path(previous.get('path', '')).resolve() != directory:
                raise RequestBlocked('agent_work_reference_invalid')
            path = directory / 'binding.json'
            if same and not path.is_file():
                raise RequestBlocked('agent_work_binding_missing')
            if path.is_file():
                raw = path.read_bytes()
                if json.loads(raw) != binding or (same and hashlib.sha256(raw).hexdigest() != previous.get('binding_sha256')):
                    raise RequestBlocked('agent_work_binding_changed')
            else:
                _write_json(path, binding)
            refs[key] = {'slot_id': slot_id, 'origin_session': origin, 'path': str(directory),
                         'binding_sha256': hashlib.sha256(path.read_bytes()).hexdigest()}


def resolve_agent_work_reference(plan, scope):
    """Read and validate a frozen slot; workers never create project references."""
    from .execution_control import RequestBlocked
    from .production_graph import database_path
    from .bootstrap import sanitize_identifier

    if getattr(plan, 'production_context', None) is None and not database_path(plan).is_file():
        return None
    state = load_control(plan)
    work = state.get('active_work') or {}
    identity = scope['identity']
    row = next((value for value in work.get('allowed', [])
                if value['stage'] == identity['stage'] and value['task_id'] == identity['task_id']
                and identity['target'] in value['targets']
                and value['resources'] == scope['profile']), None)
    if row is None or (scope.get('work') or {}).get('work_id') != work.get('work_id'):
        raise RequestBlocked('agent_work_not_prepared')
    for name, sha in work.get('bindings', {}).items():
        if work_input_sha256(name) != sha:
            raise RequestBlocked('work_inputs_changed:' + name)
    key = digest([identity['stage'], identity['task_id'], identity['target']])
    reference = state.get('agent_work_refs', {}).get(key)
    if not isinstance(reference, dict):
        raise RequestBlocked('agent_work_not_prepared')
    binding = _agent_work_binding(plan, state, row, identity['target'])
    slot_id = digest(binding)
    origin = reference.get('origin_session')
    if (reference.get('slot_id') != slot_id or not isinstance(origin, str)
            or sanitize_identifier(origin) != origin):
        raise RequestBlocked('agent_work_reference_invalid')
    sessions = Path(plan.runtime_layout.session_context_root).resolve()
    directory = (sessions / origin / 'agent-work' / slot_id).resolve()
    if not directory.is_relative_to(sessions) or Path(reference.get('path', '')).resolve() != directory:
        raise RequestBlocked('agent_work_reference_outside_sessions')
    path = directory / 'binding.json'
    if not path.is_file():
        raise RequestBlocked('agent_work_binding_missing')
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != reference.get('binding_sha256') or json.loads(raw) != binding:
        raise RequestBlocked('agent_work_binding_changed')
    return dict(reference)


def status(plan) -> dict:
    from .production_graph import snapshot
    state = load_control(plan)
    saved = snapshot(plan)
    checkpoint_id = saved.config['configurable']['checkpoint_id'] if saved and saved.values else None
    next_action = state.get('action', 'facts')
    targets = state.get('targets', [])
    storyboard_issue = None
    if state['status'] == 'waiting_for_human':
        next_action = state['next_action']
        if state.get('checkpoint') == 'storyboard' and not state.get('samples_verified'):
            next_action, targets = 'samples', _sample_targets(plan)
            board = _read(plan,'storyboard.master')
            if board.get('shots'):
                from .production_assets import shot_view
                try:
                    shot_view(plan,board['shots'],require_complete=True)
                    if board.get('handoff_notes',{}).get('blocking_issues'):
                        raise ValueError('storyboard_blocking_issues:'+json.dumps(board['handoff_notes']['blocking_issues'],ensure_ascii=False))
                except ValueError as exc:
                    storyboard_issue = str(exc)
                    next_action, targets = 'storyboard', []
    actions = ([] if state['status'] == 'running' else
               ['approve', 'return'] if state['status'] == 'waiting_for_human' else
               ['continue', 'return'] if state['status'] != 'complete' else ['continue', 'return'])
    if state.get('checkpoint')=='storyboard' and not state.get('samples_verified'):
        actions = ['continue','return']
    if state.get('audio_master'):
        actions += ['realign', 'update_timing']
    busy = state['status'] == 'running' and writer_active(plan)
    if state['status'] == 'running':
        actions = ['cancel'] if busy else ['continue','cancel','return']
    if state['status']=='complete':actions=['return']
    from .execution_control import pending_requests
    pending = pending_requests(plan)
    unsettled = pending_requests(plan, costs=True)
    if (pending or unsettled) and not busy:
        actions.append('reconcile_request')
    # Build estimates on a detached plan: a read must not rebuild the caller's DAG.
    from copy import deepcopy
    view = deepcopy(plan)
    sync_routes(view)
    from .production_graph import restore_tasks
    if saved and saved.values:restore_tasks(view,state)
    output=Path(plan.runtime_layout.output_dir).resolve()
    links={}
    for key,value in {**state.get('preview',{}),**({'audio':state['audio_master']} if state.get('audio_master') else {})}.items():
        if isinstance(value,str) and Path(value).is_file() and Path(value).resolve().is_relative_to(output):
            from urllib.parse import quote
            links[key]='/outputs/'+quote(plan.project_id)+'/'+quote(Path(value).resolve().relative_to(output).as_posix())
    return {**state, 'phase': {'facts':'research','batch':'render','samples':'storyboard',
                             'repair':'render'}.get(state.get('action'),state.get('action')),
            'checkpoint_id':checkpoint_id, 'target_version':version_token(state), 'available_actions':actions,
            'updated_at':saved.created_at if saved else None,
            'current_versions':state.get('versions',{}),
            'current_shots':state.get('media_versions',{}),
            'pending_requests':pending,
            'unsettled_requests':unsettled,
            'issues':state.get('warnings',[]) + ([state['failure']] if state.get('failure') else [])
                     + ([{'message':'当前分镜未通过制作校验，继续时会重做；若缺实测时间，请先重新对齐。',
                          'detail':storyboard_issue}] if storyboard_issue else []),
            'artifacts':state.get('preview',{}), 'links':links,
            'shots':_read(plan,'storyboard.master').get('shots',[]),
            'costs':ledger_summary(Path(plan.runtime_layout.project_context_dir)),
            'work_list':work_list(view,next_action,targets)}


def writer_active(plan):
    """Probe an existing OS lock without creating state or changing a task."""
    path=Path(plan.runtime_layout.project_context_dir)/'production.lock'
    if not path.is_file():return False
    with path.open('r+b') as handle:
        try:
            if os.name=='nt':
                import msvcrt
                msvcrt.locking(handle.fileno(),msvcrt.LK_NBLCK,1)
                msvcrt.locking(handle.fileno(),msvcrt.LK_UNLCK,1)
            else:
                import fcntl
                fcntl.flock(handle,fcntl.LOCK_EX|fcntl.LOCK_NB)
                fcntl.flock(handle,fcntl.LOCK_UN)
            return False
        except OSError:return True


def full_work_list(plan) -> dict:
    from copy import deepcopy
    plan=deepcopy(plan)
    sync_routes(plan)
    phases = [work_list(plan,action) for action in ('facts','script','audio','storyboard')]
    phases.append(work_list(plan,'batch',[s.id for s in plan.segments]))
    phases.append(work_list(plan,'captions'))
    phases.append(work_list(plan,'final'))
    from .review_evidence import measure_review_packets
    try:
        evidence=_read(plan,'review.evidence').get('render_evidence',[])
        measured=(measure_review_packets(plan,_read(plan,'narration.script'),evidence)
                  if evidence else {'status':'pending_media_evidence'})
    except (ValueError,KeyError,OSError) as exc:
        measured={'status':'blocked_current_evidence','error':str(exc)}
    return {'project_id':plan.project_id,'phases':phases,'current_visual_packets':measured,
            'totals':{key:None if any(p['totals'][key] is None for p in phases) else sum(p['totals'][key] for p in phases)
                      for key in ('max_sends','max_input_bytes','max_output_tokens','max_images','estimated_sends')},
            'ledger':ledger_summary(Path(plan.runtime_layout.project_context_dir)),
            'pricing':{'known_cost_upper':{currency:sum(p['pricing']['known_cost_upper'].get(currency,0) for p in phases)
                        for currency in {currency for p in phases for currency in p['pricing']['known_cost_upper']}},
                       'unknown_cost_sends':sum(p['pricing']['unknown_cost_sends'] for p in phases)},
            'scope':'current artifact/manifest candidate; new approved media choices require a new frozen work list',
            'limitations':['Null upper bounds are not configured; estimated sends are planning information, not admission gates.',
                          'Missing future storyboard/shot assignments must be frozen before any workers can run.']}


def ensure_control(plan) -> None:
    from .production_graph import migrate
    with project_lock(plan):
        migrate(plan)


def locked_delivery(function):
    @wraps(function)
    def call(plan,*args,**kwargs):
        with project_lock(plan):
            return function(plan,*args,**kwargs)
    return call


def require_prior_approvals(plan, state: dict) -> None:
    for approval in state['approvals']:
        if approval['checkpoint']=='facts':
            continue  # Historical fact approvals are not new human approvals.
        if approval['checkpoint']=='audio' and any(approval.get('listening_checks',{}).get(key) is not True for key in LISTENING_CHECKS):
            raise RuntimeError('audio_listening_confirmation_required')
        actual = checkpoint_binding(plan,approval['checkpoint'],
            None if approval['checkpoint']=='storyboard' else approval.get('targets') or None)
        if actual != approval['binding']:
            raise RuntimeError('approved_artifacts_changed:'+approval['checkpoint'])
        for sid,binding in approval.get('sample_bindings',{}).items():
            if sid not in approval.get('revoked_samples',[]) and checkpoint_binding(plan,'batch',[sid])!=binding:
                raise RuntimeError('approved_sample_changed:'+sid)


def require_delivery_approval(plan) -> None:
    state = load_control(plan)
    if state.get('action')!='delivery' or not (set(HUMAN_CHECKPOINTS)-{'batch'}).issubset({a['checkpoint'] for a in state['approvals']}):
        raise RuntimeError('production_checkpoints_required')
    covered = {sid for a in state['approvals'] if a['checkpoint'] in {'batch','storyboard'}
               for sid in a.get('targets',[]) if sid not in a.get('revoked_samples',[])}
    if covered != {s.id for s in plan.segments}:
        raise RuntimeError('batch_approval_coverage_required')
    require_prior_approvals(plan,state)


def save_timeline(plan, segment_id: str, sentences: list, bookmarks: list, confirmed: bool) -> dict:
    from .audio_timeline import update_timeline
    with project_lock(plan):
        state = load_control(plan)
        if not state.get('versions',{}).get('audio'):
            raise RuntimeError('complete_recording_required')
        result = update_timeline(plan,_read(plan,'narration.script'),segment_id,
                                 sentences=sentences,bookmarks=bookmarks,confirmed=confirmed)
        from .production_assets import capture_versions
        from .production_graph import update
        capture_versions(plan,state)
        update(plan,state)
        return result


def samples(plan,session_id: str,source_manifest: str) -> dict:
    with project_lock(plan):
        state = load_control(plan)
        if state.get('checkpoint')!='storyboard' or state['status']!='waiting_for_human':
            raise RuntimeError('samples_require_storyboard_checkpoint')
        targets=_sample_targets(plan)
        if not targets:
            raise RuntimeError('sample_media_choices_required')
        state.update(status='ready',action='samples',targets=targets)
        from .production_graph import update
        update(plan,state)
        from .production_graph import advance as graph_advance
        graph_advance(plan,session_id,source_manifest)
    return status(plan)


def _sample_targets(plan) -> list[str]:
    targets,types=[],set()
    for choice in _read(plan,'storyboard.master').get('media_choices',[]):
        if choice['renderer'] not in types and len(targets)<2:
            targets.append(choice['segment_id']);types.add(choice['renderer'])
    return targets


def _wait(plan, state: dict, checkpoint: str, next_action: str, targets=None) -> dict:
    state.update(status='waiting_for_human', checkpoint=checkpoint, next_action=next_action,
                 targets=targets or [], active_work=None, error=None)
    from .production_assets import capture_versions
    capture_versions(plan,state)
    state['binding'] = checkpoint_binding(plan, checkpoint, targets, state)
    return state


def _existing_script(plan, session, cfg) -> bool:
    from .production_quality import require_preproduction
    script = _read(plan,'narration.script')
    if not script or script.get('writing_version')!=3:
        return False
    try:
        require_preproduction(script,plan)
    except (ValueError,KeyError,OSError):
        return False
    return True


def _visual_plan(plan, session, cfg) -> None:
    from .executor import _call_json_role
    from .prompt_system import PromptRecipe, swiss_shot_plan_recipe, visual_reference_context
    from .audio_timeline import validate_timeline
    from .production_assets import shot_view
    from .swiss_production import validate_shot_plan
    script = _read(plan, 'narration.script')
    previous = _read(plan,'storyboard.master')
    # Full-storyboard planning requires measured paragraph ranges, but does not
    # require confirmed sentence subtitles or repeat the listening approval.
    timeline = validate_timeline(plan,script,require_confirmed=False)
    text=script.get('full_narration') or ''.join(r['narration'] for r in script['script_outline'])
    catalog=_read(plan,'formula.catalog').get('items',[])
    formulas=[{**f,'id':f.get('id','formula-'+digest(f)[:16])} for f in catalog]
    from .audio_timeline import measured_markers, measured_audio_words
    markers=sorted(measured_markers(plan,script))
    recipe=PromptRecipe('audio-visual-plan','为已批准正文和完整录音规划独立镜头','镜头与媒介理由',
        '正文与录音只读。一个段落可多镜，一个镜头可跨相邻段落。公式从来源目录引用，不添加到段落。'
        '镜头采样范围必须使用提供的实测标记；镜头按顺序完整且不重不漏覆盖正文和录音。'
        '缺定位时报告阻断，不估计时间，也不通过切换媒介绕过。保留已有稳定shot_id，HTML镜头最长45秒；'
        '所有媒介的单个视觉节拍最长45秒，长Manim镜头必须有多个实测锚点和具体动作。',
        'JSON包含shots数组、storyboard_master、handoff_notes。每镜包含shot_id、text_spans=[{start_char,end_char}]（Unicode半开区间）、'
        'start_sample、end_sample（完整WAV半开采样范围）、renderer=html|manim|svg、title、reason、formula_refs、visual_beats、worker_instructions。')
    def validate(value):
        try:
            shot_view(plan,value.get('shots'),require_complete=True)
            if value.get('handoff_notes',{}).get('blocking_issues'):
                raise ValueError('storyboard_blocking_issues:'+json.dumps(value['handoff_notes']['blocking_issues'],ensure_ascii=False))
        except (KeyError,TypeError,AttributeError) as exc:
            raise ValueError('independent_shot_contract_invalid:'+str(exc)) from exc
        return value
    reply,_=_call_json_role(plan=plan,session_id=session,cfg=cfg,role_id='coordinator',
        stage=PipelineStage.PLAN,task_id='plan.storyboard',recipe=recipe,
        payload={'full_text':text,'blocks':script['script_outline'],'formula_catalog':formulas,
                 'audio_timeline':timeline,'measured_sample_markers':markers,
                 'measured_audio_words':measured_audio_words(plan),
                 'previous_shots':previous.get('shots',[]),'research_summary':_read(plan,'research.summary')},
        prompt_cache=PromptSectionCache(),validate=validate)
    validate(reply)
    outline=shot_view(plan,reply['shots'],require_complete=True)
    choices=[{'segment_id':r['segment_id'],'renderer':r['modality'],
              'reason':r.get('reason') or '依据实测音轨和正文引用','object_continuity':r.get('object_continuity','')} for r in outline]
    master={**reply,'script_outline':outline,'media_choices':choices,
            'planner_brief':{**script.get('planner_brief',{}),'segment_priorities':[{'segment_id':c['segment_id'],
                'primary_worker_path':c['renderer']} for c in choices]}}
    html=[r for r in outline if r['modality']=='html']
    if html:
        def validate_html(value):
            validate_shot_plan(value.get('swiss_shots'),html)
            return value
        value,_=_call_json_role(plan=plan,session_id=session,cfg=cfg,role_id='coordinator',
            stage=PipelineStage.PLAN,task_id='plan.storyboard',recipe=swiss_shot_plan_recipe(),
            payload={'entries':html,'visual_references':visual_reference_context()},
            prompt_cache=PromptSectionCache(),validate=validate_html)
        validate_html(value);master['swiss_shots']=value['swiss_shots']
    # Write the rendering view only after both harness-validated operations.
    # The manuscript file (and its approval identity) is never rewritten.
    _write(plan,'storyboard.master',master)
    sync_routes(plan)
    changed={r['shot_id'] for r in master['shots'] if r not in previous.get('shots',[])}
    for task in plan.execution_tasks:
        if (task.stage==PipelineStage.DISPATCH and task.id.split('.')[1] in changed
                or task.stage in {PipelineStage.REVIEW,PipelineStage.POST_PRODUCE,PipelineStage.PACKAGE}):
            task.status=TaskStatus.PENDING


def _perform_stage(plan, state):
    from . import executor as ex
    from .production_quality import require_audio_timing
    from .audio_timeline import build_timeline
    session_id, source_manifest = state['session_id'], state.get('source_manifest','graph')
    load_execution_task_snapshot(plan)
    sync_routes(plan)
    require_prior_approvals(plan,state)
    active_feedback(plan)
    action = state['action']
    cfg = None
    def config():
        nonlocal cfg
        if cfg is None:
            cfg = ex.load_llm_runtime_config()
        return cfg
    if action == 'facts':
        if next(t for t in plan.execution_tasks if t.id=='ingest.sources').status!=TaskStatus.COMPLETED:
            ex.run_ingest_stage(plan=plan,session_id=session_id)
        if (not all(_read(plan,key) for key in ('research.summary','glossary','formula.catalog'))
                or not (Path(plan.runtime_layout.project_context_dir)/'humanizer-evidence.json').is_file()
                or state.get('rebuild_facts')):
            ex.run_summarize_stage(plan=plan,session_id=session_id,cfg=config(),prompt_cache=PromptSectionCache())
        state['rebuild_facts'] = False
        state['facts_binding'] = checkpoint_binding(plan,'facts')
        action = 'script'
        state['action'] = 'script'
        plan.production_context.update(state)
    if action == 'script':
        if state.get('reaudit_script'):
            ex.reaudit_preserved_script(plan,session_id,config())
            state['reaudit_script']=False
        elif state.get('rewrite_script') or not _existing_script(plan,session_id,None):
            ex.run_plan_stage(plan=plan,session_id=session_id,cfg=config(),prompt_cache=PromptSectionCache(),
                              synthesize_audio=False,script_draft=state.get('script_draft'))
        state['rewrite_script'] = False
        if next(t for t in plan.execution_tasks if t.id=='plan.research_brief').status!=TaskStatus.COMPLETED:
            ex._complete_task(plan,session_id,'plan.research_brief','planner')
        return _wait(plan,state,'script','audio')
    if action == 'audio':
        script = _read(plan,'narration.script')
        from .production_quality import require_preproduction
        require_preproduction(script,plan)
        timing_path=Path(plan.runtime_layout.project_context_dir)/'timing_manifest.json'
        reuse=False
        reading_path=Path(plan.runtime_layout.project_context_dir)/'spoken-narration.json'
        if reading_path.is_file():
            reading=json.loads(reading_path.read_text(encoding='utf-8'))
            source=''.join(r['narration'] for r in script['script_outline'])
            if reading.get('source_sha256')!=hashlib.sha256(source.encode()).hexdigest():
                state['redo_audio']=True
        if not state.get('redo_audio') and timing_path.is_file():
            require_audio_timing(plan,script)
            reuse=True
        if reuse:
            timing=json.loads(timing_path.read_text(encoding='utf-8'))
            if not timing.get('audio_quality'):
                timing=ex._analyze_complete_audio(plan,session_id,timing=timing)
        else:
            timing=ex._synthesize_and_build_timing(plan=plan,session_id=session_id,
                storyboard_outline=script['script_outline'],handoff_notes={},cfg=None,
                only_segments=state.get('targets') if state.get('redo_audio') else None)
        state['audio_master']=timing['complete_audio_path']
        state['warnings']=list(timing.get('audio_quality',{}).get('issues',[]))
        try:
            build_timeline(plan,script,timing)
        except (ValueError,RuntimeError) as exc:
            from .audio_timeline import narration_identity,timeline_path
            diagnostic={'detail':str(exc),'complete_audio_sha256':timing['complete_audio_sha256'],
                        'writer':'alignment','lifecycle':'this alignment attempt'}
            from .bootstrap import sanitize_identifier
            reference=Path(plan.runtime_layout.session_context_root)/sanitize_identifier(session_id)/'artifacts'/('alignment-'+digest(diagnostic)+'.json')
            _write_json(reference,diagnostic)
            _write_json(timeline_path(plan),{'version':2,'narration_sha256':narration_identity(script),
                'complete_audio_sha256':timing['complete_audio_sha256'],'segments':{},
                'gaps':[r['segment_id'] for r in script['script_outline']]})
            state['warnings'].append('时间映射无效，录音保留供完整试听；诊断：'+str(reference))
        if timing.get('alignment_status')=='partial':
            state['warnings'].append('时间映射尚有缺口；保留录音，补齐句级时间后交付。')
        from .production_quality import NARRATION_PROFILE
        provider=timing.get('tts_provider','unknown')
        state['preview']={'audio':state['audio_master'],'narration_profile':dict(NARRATION_PROFILE),
            'voice_control':{'provider':provider,'text_direction_supported':provider=='remote_speech',
                'note':'本地模型以参考音频控制声音，不声称支持文字语调指令。完整录音仍须实际转写、声学检查与人工试听。'}}
        state['redo_audio'] = False
        task = next(t for t in plan.execution_tasks if t.id=='plan.storyboard')
        if task.status != TaskStatus.COMPLETED:
            ex._complete_task(plan,session_id,'plan.storyboard','coordinator')
        from .production_assets import capture_versions
        capture_versions(plan,state)
        if any(a['checkpoint']=='audio' and a['binding']==checkpoint_binding(plan,'audio',control=state)
               for a in state['approvals']):
            state.update(status='ready',action='storyboard',targets=[],active_work=None)
            return
        return _wait(plan,state,'audio','storyboard')
    if action == 'storyboard':
        _visual_plan(plan,session_id,config())
        persist_plan_snapshot(plan=plan,session_id=session_id,source_manifest=source_manifest)
        return _wait(plan,state,'storyboard','batch')
    if action in {'batch','samples','repair'}:
        state['batch_size'] = worker_limit('MANIMIND_BATCH_SIZE')
        targets = state.get('targets') or _pending_segments(plan)[:state['batch_size']]
        # Freeze exact targets before workers enter their threads.
        state['active_work'] = work_list(plan,action,targets)
        plan.production_context.update(state)
        for sid in targets:
            for task in plan.execution_tasks:
                if task.id.startswith('render.'+sid+'.') and task.status==TaskStatus.COMPLETED and not _media_valid(plan,task.id):
                    task.status=TaskStatus.PENDING
        pending=[sid for sid in targets if any(t.id.startswith('render.'+sid+'.') and t.status!=TaskStatus.COMPLETED
                                             for t in plan.execution_tasks)]
        if pending:
            from .caption_track import _inputs, render_caption_track
            caption_ready = False
            if action=='batch':
                try:
                    _inputs(plan)
                except (ValueError, FileNotFoundError) as exc:
                    ex._log_progress(session_id,'captions','提前渲染暂缓，最终字幕门禁仍需通过：'+str(exc))
                else:
                    caption_ready = True
            with ThreadPoolExecutor(max_workers=1) as pool:
                captions = (pool.submit(render_caption_track,plan,session_id,prepare_review_frames=False)
                            if caption_ready else None)
                ex.run_dispatch_stage(plan=plan,session_id=session_id,segment_ids=pending,
                                      segment_id=pending[0] if state.get('shot_id') else None,
                                      shot_id=state.get('shot_id') if action=='repair' else None)
                if captions is not None:
                    captions.result()
        from .post_produce import export_batch_preview
        preview_targets=list(targets)
        if action=='repair':
            order=[s.id for s in plan.segments]
            for sid in targets:
                for index in (order.index(sid)-1,order.index(sid)+1):
                    if 0<=index<len(order):
                        neighbor=order[index]
                        tasks=[t for t in plan.execution_tasks if t.stage==PipelineStage.DISPATCH and t.id.startswith('render.'+neighbor+'.')]
                        if tasks and all(t.status==TaskStatus.COMPLETED and _media_valid(plan,t.id) for t in tasks):
                            preview_targets.append(neighbor)
            preview_targets=[sid for sid in order if sid in preview_targets]
        preview = export_batch_preview(plan,session_id,preview_targets)
        state['preview'] = preview
        if action=='samples':state['samples_verified']=True
        return _wait(plan,state,'storyboard' if action=='samples' else 'batch','batch',targets)
    if action == 'captions':
        from .caption_track import render_caption_track
        render_caption_track(plan,session_id)
        state.update(status='ready',action='final',active_work=None)
        return
    if action == 'final':
        # Older checkpoints can resume directly at final; they must also create
        # the caption part before the independent image review.
        from .caption_track import render_caption_track
        render_caption_track(plan,session_id)
        ex.run_review_stage(plan=plan,session_id=session_id,cfg=config(),prompt_cache=PromptSectionCache())
        from .post_produce import export_review_video
        state['preview'] = export_review_video(plan,session_id)
        return _wait(plan,state,'final','delivery')
    if action == 'delivery':
        from .post_produce import _finalize_delivery
        timing=json.loads((Path(plan.runtime_layout.project_context_dir)/'timing_manifest.json').read_text(encoding='utf-8'))
        state['delivery'] = _finalize_delivery(plan,session_id,tts_provider=timing.get('tts_provider','powershell_sapi'))
        state.update(status='complete',action='delivery',active_work=None)
        return
    raise ValueError('unknown_production_action:'+action)

def _record_failure(plan, state, exc):
    from .bootstrap import sanitize_identifier
    from .failure import failure_summary
    from .execution_control import redact_log
    import traceback
    summary = failure_summary(exc)
    path = (Path(plan.runtime_layout.session_context_root)/sanitize_identifier(state['session_id'])/
            'failures'/f'{digest([now(),str(exc)])[:20]}.json')
    _write_json(path, {'exception':type(exc).__name__,'detail':redact_log(str(exc)),
        'traceback':redact_log(traceback.format_exc()),'failure':summary,
        'request':getattr(exc,'metadata',{}),
        **({'audio_diagnostic':exc.audio_diagnostic} if hasattr(exc,'audio_diagnostic') else {})})
    state.update(status='blocked',error=type(exc).__name__+':'+str(exc).split(':',1)[0][:120],
                 error_ref=str(path),active_work=None,failure=summary,
                 error_type=type(exc).__name__,error_message=redact_log(str(exc)))


def advance(plan, session_id: str, source_manifest: str) -> dict:
    from .production_graph import advance as graph_advance
    with project_lock(plan):
        (Path(plan.runtime_layout.project_context_dir)/'stop-requested').unlink(missing_ok=True)
        graph_advance(plan, session_id, source_manifest)
    return status(plan)


def _pending_segments(plan) -> list[str]:
    return [s.id for s in plan.segments if any(t.stage==PipelineStage.DISPATCH and t.id.startswith('render.'+s.id+'.')
            and t.status!=TaskStatus.COMPLETED for t in plan.execution_tasks)]


def rework_preview(plan, checkpoint: str, segment_id: str | None = None, shot_id: str | None = None) -> dict:
    """Resolve a return's concrete scope without changing revisions or approvals."""
    if checkpoint not in CHECKPOINTS:
        raise ValueError('checkpoint_required')
    from .production_assets import resolve_shots
    board=_read(plan,'storyboard.master')
    visual=checkpoint in {'batch','final'}
    if visual and not (segment_id or shot_id):
        raise ValueError('visual_return_requires_segment_or_shot')
    if board.get('shots'):
        targets=resolve_shots(plan,segment_id,shot_id) if visual else resolve_shots(plan)
        physical=None
    else:
        if segment_id and segment_id not in {s.id for s in plan.segments}:
            raise ValueError('unknown_segment')
        if shot_id:
            shots=board.get('swiss_shots',[])
            if not any(r['shot_id']==shot_id and r['segment_id']==segment_id for r in shots):
                raise ValueError('unknown_physical_shot')
        targets=[segment_id] if segment_id and visual else [s.id for s in plan.segments]
        physical=shot_id
    action='repair' if visual else checkpoint
    affected=(['target_media','adjacent_cuts','segment_preview','changed_unit_audit','final_review'] if visual
              else list(CHECKPOINTS[CHECKPOINTS.index(checkpoint):]))
    return {'checkpoint':checkpoint,'segment_targets':targets,'physical_shot':physical,'shot_targets':targets,
            'affected':affected,'audio_locked':visual or checkpoint=='storyboard',
            'work_list':work_list(plan,action,targets,shot_id=physical or '',new_revision=True)}


def validate_decision(plan,state,answer):
    """Pure admission checks happen before supplying a LangGraph resume value."""
    checkpoint=answer.get('checkpoint') or state.get('checkpoint')
    decision=answer.get('decision')
    if checkpoint not in CHECKPOINTS:raise ValueError('checkpoint_required')
    if decision in {'approve','approved'}:
        if checkpoint=='facts':raise ValueError('facts_is_internal_not_human_checkpoint')
        if state['status']!='waiting_for_human' or checkpoint!=state.get('checkpoint'):
            raise ValueError('checkpoint_not_waiting')
        actual=checkpoint_binding(plan,checkpoint,state.get('targets') or None,state)
        if state.get('binding')!=actual or answer.get('binding') not in (None,actual):
            raise ValueError('checkpoint_artifacts_changed')
        if checkpoint=='audio':
            from .production_quality import require_audio_timing
            require_audio_timing(plan,_read(plan,'narration.script'))
            checks=answer.get('listening_checks') or {}
            if checks.get('whole_recording') is not True and not all(checks.get(k) is True for k in LISTENING_CHECKS):
                raise ValueError('audio_listening_confirmation_required:whole_recording')
        if checkpoint=='script':
            from .production_quality import require_preproduction
            require_preproduction(_read(plan,'narration.script'),plan)
        if checkpoint=='storyboard' and not state.get('samples_verified'):
            raise ValueError('representative_samples_required')
        if checkpoint=='final':
            from .review_workflow import require_current_review_draft
            require_current_review_draft(plan,state.get('session_id','manual-session'))
    elif decision=='return':
        if not answer.get('reason','').strip():raise ValueError('return_feedback_required')
        rework_preview(plan,checkpoint,answer.get('segment_id'),answer.get('shot_id'))
        active={'repair':'batch','samples':'storyboard','delivery':'final'}.get(state['action'],state['action'])
        available={state.get('checkpoint'),active,*(a['checkpoint'] for a in state.get('approvals',[]))}
        if state.get('facts_binding'):available.add('facts')
        if checkpoint not in available:raise ValueError('checkpoint_not_available:'+checkpoint)
    else:raise ValueError('unsupported_checkpoint_decision')


def _apply_decision(plan, state: dict, session_id: str, *, decision: str, checkpoint: str | None = None,
           reason: str = '', segment_id: str | None = None, shot_id: str | None = None,
           binding: str | None = None, timing_only: bool = False, listening_checks: dict | None = None) -> dict:
    from .audio_timeline import validate_timeline
    current = state.get('checkpoint')
    checkpoint = checkpoint or current
    if checkpoint not in CHECKPOINTS:
        raise ValueError('checkpoint_required')
    if decision in {'approve','approved'}:
        if checkpoint=='facts':
            raise ValueError('facts_is_internal_not_human_checkpoint')
        if state['status'] != 'waiting_for_human' or checkpoint != current:
            raise ValueError('checkpoint_not_waiting')
        actual = checkpoint_binding(plan,checkpoint,state.get('targets') or None)
        if state['binding'] != actual or (binding and binding != actual):
            raise ValueError('checkpoint_artifacts_changed')
        if checkpoint == 'audio':
            from .production_quality import require_audio_timing
            require_audio_timing(plan,_read(plan,'narration.script'))
            if (listening_checks or {}).get('whole_recording') is not True and any((listening_checks or {}).get(key) is not True for key in LISTENING_CHECKS):
                raise ValueError('audio_listening_confirmation_required:whole_recording')
        if checkpoint=='script':
            from .production_quality import require_preproduction
            require_preproduction(_read(plan,'narration.script'),plan)
        if checkpoint=='storyboard' and not state.get('samples_verified'):
            raise ValueError('representative_samples_required')
        if checkpoint == 'facts':
            from . import executor as ex
            load_execution_task_snapshot(plan)
            for task_id, owner in [('explore.references','explorer'),('summarize.research','lead')]:
                if next(t for t in plan.execution_tasks if t.id==task_id).status!=TaskStatus.COMPLETED:
                    ex._complete_task(plan,session_id,task_id,owner)
        state['approvals'].append({'checkpoint':checkpoint,'binding':actual,'targets':state.get('targets',[]),
                                  'session_id':session_id,'approved_at':now(),
            'version_refs':{key:ref for key,ref in state.get('versions',{}).items()
                if key in ({'script'} if checkpoint=='script' else {'script','spoken','audio'} if checkpoint=='audio'
                           else {'script','spoken','audio','storyboard','preview'})}})
        if checkpoint=='batch' and state.get('targets'):
            record=state['approvals'].pop()
            state['approvals'].extend({**record,'targets':[sid],
                'binding':checkpoint_binding(plan,'batch',[sid],state)} for sid in state['targets'])
        if checkpoint=='audio':
            state['approvals'][-1]['listening_checks']={'whole_recording':True,**{key:True for key in LISTENING_CHECKS}}
        if checkpoint=='storyboard':
            approval=state['approvals'][-1]
            approval['binding']=checkpoint_binding(plan,'storyboard')
            approval['sample_bindings']={sid:checkpoint_binding(plan,'batch',[sid]) for sid in state.get('targets',[])}
        for feedback in state['feedback']:
            if (feedback['checkpoint']==checkpoint
                or (checkpoint=='batch' and feedback.get('segment_id') in state.get('targets',[]))):
                feedback['resolved']=True
        state.update(status='ready',action=state['next_action'],active_work=None,shot_id=None)
        if checkpoint in {'batch','storyboard'}:
            load_execution_task_snapshot(plan)
            sync_routes(plan)
            state['batch_size'] = worker_limit('MANIMIND_BATCH_SIZE')
            targets = _pending_segments(plan)[:state['batch_size']]
            state['targets'] = targets
            state['action'] = 'batch' if targets else 'captions'
        if checkpoint == 'final':
            from .review_workflow import apply_human_review_decision
            apply_human_review_decision(plan,state.get('session_id',session_id),decision='approve',reason=reason,_checkpoint_internal=True)
            state.update(status='ready',action='delivery')
    elif decision == 'return':
        if not reason.strip():
            raise ValueError('return_feedback_required')
        scope=rework_preview(plan,checkpoint,segment_id,shot_id)
        targets=scope['segment_targets']
        active = {'repair':'batch','samples':'storyboard','delivery':'final'}.get(state['action'],state['action'])
        available = {current, active, *(a['checkpoint'] for a in state['approvals'])}
        if state.get('facts_binding'):available.add('facts')
        if checkpoint not in available:
            raise ValueError('checkpoint_not_available:'+checkpoint)
        if checkpoint=='audio' and timing_only:
            state['alignment_requested']=True
            return state
        target = shot_id or segment_id or checkpoint
        state['revisions'][target] = state['revisions'].get(target,0)+1
        from .bootstrap import sanitize_identifier
        for old in state['feedback']:
            upstream=checkpoint in {'facts','script','audio','storyboard'} and CHECKPOINTS.index(old['checkpoint'])>=CHECKPOINTS.index(checkpoint)
            if upstream or old.get('target')==target:
                old.update(resolved=True,resolution='superseded')
        folder=Path(plan.runtime_layout.session_context_root)/sanitize_identifier(session_id)/'review-returns'
        record={'decision':'return','reason':reason,'segment_id':segment_id,'shot_id':shot_id,
                'shot_targets':targets if checkpoint in {'batch','final'} else [],
                'checkpoint':checkpoint,'target':target,'at':now(),
                'target_roles':['coordinator','reviewer','html_worker','manim_worker','svg_worker']}
        path=folder/f'feedback-{len(state["feedback"]):04d}-{digest(record)[:12]}.json'
        _write_json(path,record);_write_json(folder/'latest.json',record)
        state['feedback'].append({'checkpoint':checkpoint,'target':target,'segment_id':segment_id,
                                  'path':str(path),'sha256':hashlib.sha256(path.read_bytes()).hexdigest(),
                                  'resolved':False,'at':record['at']})
        action = checkpoint if checkpoint in {'facts','script','audio','storyboard'} else 'repair'
        state['action']=action
        load_execution_task_snapshot(plan)
        sync_routes(plan)
        from .production_graph import restore_tasks
        restore_tasks(plan,state)
        affected = ['review.outputs','post_produce.outputs','package.delivery']
        if action == 'repair':
            affected += [t.id for t in plan.execution_tasks if any(t.id.startswith('render.'+sid+'.') for sid in targets)]
            for sid in targets:
                if sid != target: state['revisions'][sid]=state['revisions'].get(sid,0)+1
            for approval in state['approvals']:
                if approval['checkpoint']=='storyboard':
                    approval.setdefault('revoked_samples',[]).extend(sid for sid in targets if sid in approval.get('targets',[]))
        elif action in {'facts','script'}:
            affected += [t.id for t in plan.execution_tasks if t.stage in {PipelineStage.PLAN,PipelineStage.DISPATCH}]
            if action == 'facts':
                state['rebuild_facts'] = True
        elif action in {'audio','storyboard'}:
            affected += [t.id for t in plan.execution_tasks if t.stage==PipelineStage.DISPATCH]
            if action == 'audio':
                affected.append('plan.storyboard')
                state['redo_audio'] = not timing_only
                if not timing_only:
                    for sid in ([segment_id] if segment_id else [s.id for s in plan.segments]):
                        state['revisions']['audio:'+sid] = state['revisions'].get('audio:'+sid,0)+1
            state['samples_verified']=False
        for task in plan.execution_tasks:
            if task.id in affected:
                task.status = TaskStatus.PENDING
        for sid in (targets if action=='repair' else list(state.get('media_versions',{}))):
            state.get('media_versions',{}).pop(sid,None)
        for key in ('preview','delivery'):
            state.get('versions',{}).pop(key,None)
        state['preview']={}
        if action in {'facts','script','audio','storyboard'}:
            state.get('versions',{}).pop('storyboard',None)
        if action == 'script':
            # A revision request is explicit; the approved old prose must
            # not be silently returned as a completed new script.
            state['rewrite_script'] = True
        state.update(status='ready',action=action,targets=targets if action=='repair' else [],
                     shot_id=scope['physical_shot'],active_work=None,error=None)
        persist_plan_snapshot(plan=plan,session_id=session_id,source_manifest='checkpoint_return')
        order = CHECKPOINTS.index('batch' if action=='repair' else checkpoint)
        state['approvals'] = [a for a in state['approvals'] if CHECKPOINTS.index(a['checkpoint']) < order
                              or (a['checkpoint']=='batch' and not set(targets).intersection(a.get('targets',[])))]
    else:
        raise ValueError('unsupported_checkpoint_decision')
    from .production_assets import capture_versions
    if decision in {'approve','approved'}:capture_versions(plan,state)
    return state


def decide(plan, session_id: str, **kwargs) -> dict:
    from .production_graph import decide as graph_decide
    with project_lock(plan):
        if kwargs.get('decision')=='return':
            state=load_control(plan)
            checkpoint=kwargs.get('checkpoint') or state.get('checkpoint')
            rework_preview(plan,checkpoint,kwargs.get('segment_id'),kwargs.get('shot_id'))
            active={'repair':'batch','samples':'storyboard','delivery':'final'}.get(state['action'],state['action'])
            available={state.get('checkpoint'),active,*(a['checkpoint'] for a in state.get('approvals',[]))}
            if state.get('facts_binding'):available.add('facts')
            if checkpoint not in available:
                raise ValueError('checkpoint_not_available:'+str(checkpoint))
        graph_decide(plan, {'session_id':session_id, **kwargs})
    return status(plan)


def version_token(state):
    return digest({'versions':{key:ref['version'] for key,ref in state.get('versions',{}).items()},
                   'media':{key:ref['version'] for key,ref in state.get('media_versions',{}).items()}})


def _check_command(plan, checkpoint_id, target_version):
    from .production_graph import snapshot
    saved=snapshot(plan)
    actual=saved.config['configurable']['checkpoint_id'] if saved and saved.values else None
    state=load_control(plan)
    if checkpoint_id!=actual or target_version!=version_token(state):
        raise ValueError('stale_production_checkpoint_or_version')
    return state


def command(plan, *, action, checkpoint_id, target_version, session_id='manual-session',
            source_manifest='production-command', **payload):
    """All public production commands use optimistic concurrency and one lock."""
    from . import production_graph as graph
    if action == 'reconcile_request':
        from .execution_control import reconcile_request
        required = {'attempt_id', 'operation_id', 'request_hash', 'resolution', 'evidence'}
        if not required.issubset(payload) or set(payload) - required - {'response', 'accept_duplicate_cost', 'settlement'}:
            raise ValueError('reconciliation_payload_invalid')
        with project_lock(plan):
            _check_command(plan, checkpoint_id, target_version)
            reconcile_request(plan, session_id, **payload)
        return status(plan)
    if action=='cancel':
        _check_command(plan,checkpoint_id,target_version)
        root=Path(plan.runtime_layout.project_context_dir)
        root.mkdir(parents=True,exist_ok=True)
        (root/'stop-requested').write_text(now(),encoding='utf-8')
        try:
            with project_lock(plan):
                state=graph.migrate(plan)
                state.update(status='cancelled',active_work=None)
                graph.update(plan,state)
        except RuntimeError as exc:
            if str(exc)!='project_execution_in_progress':raise
        return status(plan)
    current=status(plan)
    available=current['available_actions']
    with project_lock(plan):
        state=_check_command(plan,checkpoint_id,target_version)
        if action not in available:
            raise ValueError('production_action_not_available:'+action)
        state=graph.migrate(plan)
        if action=='continue':
            if state.get('checkpoint')=='storyboard' and state['status']=='waiting_for_human':
                # Old accepted drafts must pass today's checks before rendering.
                # Replan invalid drafts through the normal graph and harness.
                replan=current['work_list']['action']=='storyboard'
                state.update(status='ready',action='storyboard' if replan else 'samples',
                             targets=[] if replan else _sample_targets(plan),samples_verified=False)
                graph.update(plan,state)
            (Path(plan.runtime_layout.project_context_dir)/'stop-requested').unlink(missing_ok=True)
            graph.advance(plan,session_id,source_manifest)
        elif action in {'approve','return'}:
            graph.decide(plan,{'session_id':session_id,'decision':action,**payload})
        elif action in {'realign','update_timing'}:
            from .audio_timeline import build_timeline,update_timeline,update_ranges,validate_timeline
            from .production_assets import capture_versions
            script=_read(plan,'narration.script')
            from .production_quality import require_audio_timing
            require_audio_timing(plan,script)
            root=Path(plan.runtime_layout.project_context_dir)
            originals={root/name:(root/name).read_bytes() if (root/name).is_file() else None
                       for name in ('timing_manifest.json','audio-timeline.json')}
            try:
                if action=='realign':
                    from .executor import _analyze_complete_audio
                    timing=_analyze_complete_audio(plan,session_id)
                    build_timeline(plan,script,timing)
                else:
                    if payload.get('ranges'):
                        update_ranges(plan,script,payload['ranges'])
                    for row in payload.get('entries',[]):
                        update_timeline(plan,script,row['segment_id'],sentences=row['sentences'],
                                        bookmarks=row.get('bookmarks',[]),confirmed=row.get('confirmed',False))
                validate_timeline(plan,script,require_confirmed=False,allow_partial=True)
            except Exception:
                for path,data in originals.items():
                    if data is None:path.unlink(missing_ok=True)
                    else:
                        temporary=path.with_suffix('.rollback.tmp');temporary.write_bytes(data);temporary.replace(path)
                raise
            capture_versions(plan,state)
            state['alignment_requested']=False
            graph.update(plan,state)
        else:
            raise ValueError('unknown_production_command:'+action)
    return status(plan)


def migration_preview(plan):
    """Read-only inspection; no versions, SQLite files or ledger writes."""
    from .production_graph import database_path
    from .production_assets import legacy_checkpoint_identity
    state=load_control(plan)
    if database_path(plan).is_file():
        return {'migrated':True,'checkpoint_id':status(plan)['checkpoint_id'],'migration':state.get('migration')}
    records=[]
    for record in state.get('approvals',[]):
        try:
            valid=record.get('binding')==legacy_checkpoint_identity(plan,record['checkpoint'],
                None if record['checkpoint']=='storyboard' else record.get('targets') or None,state)
        except (ValueError,RuntimeError,OSError,KeyError):
            valid=False
        records.append({'checkpoint':record['checkpoint'],'binding_matches':valid,'original':record})
    return {'migrated':False,'read_only':True,'project_id':plan.project_id,'approvals':records,
            'media':'原始文件保留；旧分块录音只作历史产物','model_calls':0,
            'unresolved_sends':ledger_summary(Path(plan.runtime_layout.project_context_dir)).get('unresolved_sends',0)}
