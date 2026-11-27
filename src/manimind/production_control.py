"""Project-owned human checkpoints and bounded, resumable work lists."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
from typing import Any
from functools import wraps

from .artifact_store import output_path_for_key
from .context_assembly import PromptSectionCache
from .execution_control import PROFILES, digest, ledger_summary, now
from .models import PipelineStage, SegmentModality, TaskStatus
from .runtime_store import _write_json, load_execution_task_snapshot, persist_plan_snapshot

CHECKPOINTS = ('facts', 'script', 'audio', 'storyboard', 'batch', 'final')
HUMAN_CHECKPOINTS = CHECKPOINTS[1:]
LISTENING_CHECKS = ('pronunciation','sentence_flow','voice_consistency','prosody')


def state_path(plan) -> Path:
    return Path(plan.runtime_layout.project_context_dir) / 'production-control.json'


def load_control(plan) -> dict:
    path = state_path(plan)
    state = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {
        'version': 2, 'status': 'ready', 'action': 'facts', 'approvals': [],
        'revisions': {}, 'feedback': [], 'batch_size': 2, 'completed_batches': []}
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
    if action in {'audio','batch','samples','repair','final'}:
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
    if action in {'storyboard','batch','samples','repair','final'}:
        paths += [project/'audio-timeline.json',project/'timing_manifest.json']
    if action in {'batch','samples','repair','final'}:
        paths.append(output_path_for_key(plan,'unused',f'{plan.project_id}.storyboard.master'))
    if action=='final':
        paths.append(output_path_for_key(plan,'unused',f'{plan.project_id}.review.evidence'))
    bindings={**_sources(plan),**{str(p):hashlib.sha256(p.read_bytes()).hexdigest() for p in paths if p.is_file()}}
    if action=='audio' and os.environ.get('MANIMIND_TTS_PROVIDER')=='vibevoice':
        bindings['local_speech_configuration']=digest({name:os.environ.get(name) for name in (
            'MANIMIND_LOCAL_SPEECH_PYTHON','MANIMIND_LOCAL_TTS_MODEL_DIR','MANIMIND_LOCAL_ASR_MODEL_DIR',
            'MANIMIND_LOCAL_SPEECH_REFERENCE_AUDIO','MANIMIND_AUDIO_TRANSCRIPT_COMMAND','MANIMIND_LOCAL_SPEECH_TIMEOUT')})
    if action in {'storyboard','batch','samples','repair','final'}:
        bindings.update(_visual_bindings())
    return bindings


def checkpoint_binding(plan, checkpoint: str, targets: list[str] | None = None, control: dict | None = None) -> str:
    from .audio_timeline import narration_identity, timeline_path
    facts = {key: _read(plan, key) for key in ('research.summary', 'glossary', 'formula.catalog')}
    value: dict[str, Any] = {'sources': _sources(plan), 'facts': facts}
    if checkpoint != 'facts':
        script = _read(plan, 'narration.script')
        value['text'] = narration_identity(script)
        value['narrative_contract'] = script['narrative_contract']
        quality = script.get('production_quality', {})
        value['audits'] = {k:quality.get(k) for k in ('source_sha256','policy_sha256','mathematical_audit','final_audit')}
    if checkpoint in {'audio', 'storyboard', 'batch', 'final'}:
        reading=Path(plan.runtime_layout.project_context_dir)/'spoken-narration.json'
        value['spoken_narration_sha256']=hashlib.sha256(reading.read_bytes()).hexdigest() if reading.is_file() else None
        path = timeline_path(plan)
        value['timeline'] = json.loads(path.read_text(encoding='utf-8')) if path.exists() else None
        if value['timeline']:
            value['waves'] = {sid: hashlib.sha256(Path(span['audio_path']).read_bytes()).hexdigest()
                              for sid, span in value['timeline']['segments'].items()}
        master=(control or load_control(plan)).get('audio_master')
        if master:
            value['audio_master'] = hashlib.sha256(Path(master).read_bytes()).hexdigest()
    if checkpoint in {'storyboard', 'batch', 'final'}:
        value['storyboard'] = _read(plan, 'storyboard.master')
        value['visual_rules']=_visual_bindings()
    if checkpoint in {'batch', 'final'} or (checkpoint=='storyboard' and targets):
        evidence = _read(plan, 'review.evidence').get('render_evidence', [])
        selected = [e for e in evidence if targets is None or e.get('segment_id') in targets]
        value['media'] = {p: hashlib.sha256(Path(p).read_bytes()).hexdigest()
                          for e in selected for p in e.get('artifact_files', [])
                          if Path(p).is_file() and Path(p).name not in {'card-wall-index.html','swiss-index.html'}}
    if checkpoint == 'final':
        from .artifact_store import review_input_bindings
        value['review'] = review_input_bindings(plan, load_control(plan).get('session_id', 'manual-session'))
    return digest(value)


def sync_routes(plan) -> None:
    """Approved/draft media choices determine task ownership, not formula presence."""
    from .workflow import build_worker_tasks, build_execution_tasks, build_review_checkpoints, build_agent_profiles
    rows = _read(plan, 'narration.script').get('script_outline', [])
    if rows and ([r['segment_id'] for r in rows] != [s.id for s in plan.segments]
                 or _read(plan,'narration.script').get('writing_version')==3):
        sync_script_segments(plan, rows)
    choices = _read(plan, 'storyboard.master').get('media_choices')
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
            task.status, task.blocked_reason = previous.status, previous.blocked_reason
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
            task.status = old[task.id].status
    plan.agent_profiles = build_agent_profiles(plan.project_id,plan.tasks)
    plan.review_checkpoints = build_review_checkpoints(plan.project_id,plan.tasks)


def _media_valid(plan,task_id: str) -> bool:
    from .production_quality import require_media_quality
    entries=[e for e in _read(plan,'review.evidence').get('render_evidence',[]) if e.get('task_id')==task_id]
    if len(entries)!=1:return False
    try:
        require_media_quality(entries)
    except (ValueError,OSError,KeyError,RuntimeError):
        return False
    return True


def work_list(plan, action: str | None = None, targets: list[str] | None = None, *,
              shot_id: str | None = None, new_revision: bool = False) -> dict:
    """Offline upper bounds include all calls, not just one smaller prompt."""
    state = load_control(plan)
    action = action or state.get('action', 'facts')
    targets = targets or state.get('targets', [])
    rows = []
    policy_path = Path(plan.runtime_layout.project_context_dir)/'execution-policy.json'
    policy = json.loads(policy_path.read_text(encoding='utf-8')) if policy_path.exists() else {}
    def add(stage, task, profile, count=1, target='', recipes=None):
        resources = {**PROFILES[profile],**policy.get('profiles',{}).get(profile,{})}
        rows.append({'stage':stage, 'task_id':task, 'targets':[target], 'profile':profile,
                     'resources':resources,
                     'max_operations':count, 'recipes':recipes,
                     'max_sends':count*2, 'max_input_bytes':resources['input_bytes']*count*2,
                     'max_output_tokens':resources['output_tokens']*count*2,
                     'max_images':resources['images']*count*2})
    if action == 'facts':
        from .executor import _source_chunks, _research_merge_count
        count=len(_source_chunks(plan))
        add('summarize', 'explore.references', 'research',count)
        add('summarize', 'summarize.research', 'research',_research_merge_count(count))
    if action in {'facts', 'script'}:
        add('plan', 'plan.research_brief', 'script')
        add('plan', 'plan.storyboard', 'script', 4,
            recipes=['continuous-script', 'coordinator-storyboard', 'script-repair', 'humanizer-editorial'])
        add('plan', 'plan.storyboard', 'text_audit', 4, recipes=['script-preflight'])
    elif action == 'audio':
        script = _read(plan, 'narration.script')
        timing_path = Path(plan.runtime_layout.project_context_dir)/'timing_manifest.json'
        provider = os.environ.get('MANIMIND_TTS_PROVIDER','powershell_sapi')
        if provider not in {'pocket_tts','f5_tts'}:
            add('plan','audio.spoken-reading','script',1,'audio',recipes=['spoken-reading'])
            add('plan','audio.spoken-reading-audit','text_audit',1,'audio',recipes=['spoken-reading-audit'])
        add('plan', 'audio.complete_narration', 'tts',1,'audio')
        rows[-1]['synthesis_scope']='complete_narration'
        if provider not in {'remote_speech','elevenlabs'}:
            rows[-1].update(max_sends=0,max_input_bytes=0,max_output_tokens=0,local_compute=True)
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
        row.update(max_operations=0,max_sends=0,max_input_bytes=0,max_output_tokens=0,max_images=0,reuse=reason)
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
        if not row['max_sends']:continue
        price=_price(policy,route,model,endpoint)
        _,reserved=request_reservation(row['resources'],row['resources']['input_bytes'],row['resources']['images'],price)
        if reserved is None:
            row['unknown_cost_sends']=row['max_sends'];unknown+=row['max_sends']
        else:
            amount=reserved*row['max_sends']
            row['known_cost_upper']={price['currency']:amount}
            known[price['currency']]=known.get(price['currency'],0)+amount
    result = {'action':action, 'targets':targets, 'allowed':rows,
              'bindings':_work_bindings(plan,action),
              'totals':{k:sum(r[k] for r in rows) for k in ('max_sends','max_input_bytes','max_output_tokens','max_images')},
              'pricing':{'known_cost_upper':known,'unknown_cost_sends':unknown,'budget':policy.get('budget'),
                         'basis':'Configured channel prices and worst-case resources; unknown is not zero.'}}
    result['work_id'] = digest({'work':result, 'revision':state['revisions'], 'sources':_sources(plan)})
    return result


def status(plan) -> dict:
    state = load_control(plan)
    from .failure import failure_summary
    if state['status']=='running':
        try:
            with project_lock(plan):
                state={**state,'status':'blocked','error':'interrupted_run','failure':failure_summary('interrupted_run')}
        except RuntimeError as exc:
            if str(exc)!='project_execution_in_progress':
                raise
    if state['status']=='blocked' and not state.get('failure'):
        state={**state,'failure':failure_summary(state.get('error') or 'unknown')}
    load_execution_task_snapshot(plan)
    sync_routes(plan)
    next_action=state.get('action','facts')
    targets=state.get('targets',[])
    if state['status']=='waiting_for_human':
        next_action=state['next_action']
        if state.get('checkpoint')=='storyboard' and not state.get('samples_verified'):
            next_action='samples';targets=_sample_targets(plan)
        elif next_action=='batch':
            targets=_pending_segments(plan)[:state['batch_size']]
            if not targets and state.get('checkpoint')=='storyboard':targets=state.get('targets',[])
            if not targets:next_action='final'
    return {**state, 'costs':ledger_summary(Path(plan.runtime_layout.project_context_dir)),
            'work_list':work_list(plan,next_action,targets)}


def full_work_list(plan) -> dict:
    sync_routes(plan)
    phases = [work_list(plan,action) for action in ('facts','script','audio','storyboard')]
    phases.append(work_list(plan,'batch',[s.id for s in plan.segments]))
    phases.append(work_list(plan,'final'))
    from .review_evidence import measure_review_packets
    try:
        evidence=_read(plan,'review.evidence').get('render_evidence',[])
        measured=(measure_review_packets(plan,_read(plan,'narration.script'),evidence)
                  if evidence else {'status':'pending_media_evidence'})
    except (ValueError,KeyError,OSError) as exc:
        measured={'status':'blocked_current_evidence','error':str(exc)}
    return {'project_id':plan.project_id,'phases':phases,'current_visual_packets':measured,
            'totals':{key:sum(p['totals'][key] for p in phases)
                      for key in ('max_sends','max_input_bytes','max_output_tokens','max_images')},
            'ledger':ledger_summary(Path(plan.runtime_layout.project_context_dir)),
            'pricing':{'known_cost_upper':{currency:sum(p['pricing']['known_cost_upper'].get(currency,0) for p in phases)
                        for currency in {currency for p in phases for currency in p['pricing']['known_cost_upper']}},
                       'unknown_cost_sends':sum(p['pricing']['unknown_cost_sends'] for p in phases)},
            'scope':'current artifact/manifest candidate; new approved media choices require a new frozen work list',
            'limitations':['Upper bounds include repairs; not a normal-call forecast or a monetary saving claim.',
                          'Missing future storyboard/shot assignments must be frozen before any workers can run.']}


def ensure_control(plan) -> None:
    with project_lock(plan):
        if not state_path(plan).exists():
            _write_json(state_path(plan),load_control(plan))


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
    if state['status']!='complete' or not set(HUMAN_CHECKPOINTS).issubset({a['checkpoint'] for a in state['approvals']}):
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
        if state['status']!='waiting_for_human' or state.get('checkpoint')!='audio':
            raise RuntimeError('return_to_audio_before_editing_timeline')
        result = update_timeline(plan,_read(plan,'narration.script'),segment_id,
                                 sentences=sentences,bookmarks=bookmarks,confirmed=confirmed)
        state['binding'] = checkpoint_binding(plan,'audio')
        _write_json(state_path(plan),state)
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
        _write_json(state_path(plan),state)
    return advance(plan,session_id,source_manifest)


def _sample_targets(plan) -> list[str]:
    targets,types=[],set()
    for choice in _read(plan,'storyboard.master').get('media_choices',[]):
        if choice['renderer'] not in types and len(targets)<2:
            targets.append(choice['segment_id']);types.add(choice['renderer'])
    return targets


def _wait(plan, state: dict, checkpoint: str, next_action: str, targets=None) -> dict:
    state.update(status='waiting_for_human', checkpoint=checkpoint, next_action=next_action,
                 targets=targets or [], active_work=None, error=None)
    state['binding'] = checkpoint_binding(plan, checkpoint, targets, state)
    _write_json(state_path(plan), state)
    return status(plan)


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
    from .executor import _call_json_role, _normalize_storyboard_outline
    from .prompt_system import PromptRecipe, swiss_shot_plan_recipe, visual_reference_context
    from .production_quality import fingerprint, script_content, validate_script
    from .audio_timeline import validate_timeline, bind_visual_beats, cut_times
    from .swiss_production import validate_shot_plan
    script = _read(plan, 'narration.script')
    previous_master=_read(plan,'storyboard.master')
    timeline = validate_timeline(plan, script)
    recipe = PromptRecipe('audio-visual-plan', '依据锁定声音安排画面和媒介', '分镜及媒介理由',
        '旁白和公式逐字不变；以实测句子和关键词时间安排画面。连续几何优先Manim，数据图优先SVG，简单流程和标题使用HTML。',
        'JSON包含script_outline、storyboard_master、handoff_notes、media_choices。media_choices逐段包含segment_id、renderer=html|manim|svg、reason、object_continuity。每个visual_beat必须含audio_anchor={sentence:零基句子索引}或{bookmark:已确认关键词名}；时间由程序从真实标记计算，不自行估算。')
    reply, _ = _call_json_role(plan=plan, session_id=session, cfg=cfg, role_id='coordinator',
        stage=PipelineStage.PLAN, task_id='plan.storyboard', recipe=recipe,
        payload={'candidate':{'narrative_contract':script['narrative_contract'],
                              'script_outline':[{key:row[key] for key in ('segment_id','narration','formulas')}
                                                for row in script['script_outline']]},
                 'audio_timeline':timeline, 'research_summary':_read(plan,'research.summary')},
        prompt_cache=PromptSectionCache())
    outline = _normalize_storyboard_outline(plan, reply.get('script_outline'))
    if script.get('writing_version')==3:
        from .humanizer import bind_text
        bind_text(script['full_narration'],outline)
    original = [(s['segment_id'],s['narration'],s['formulas']) for s in script['script_outline']]
    if [(s['segment_id'],s['narration'],s['formulas']) for s in outline] != original:
        raise ValueError('visual_plan_changed_locked_narration')
    for row in outline:
        span=timeline['segments'][row['segment_id']]
        row['duration_seconds'] = span['duration_seconds']
        row['allowed_cut_times']=cut_times(span)
        bind_visual_beats(row,span)
    if validate_script(outline, script['narrative_contract']):
        raise ValueError('visual_plan_contract_failed')
    quality = dict(script['production_quality'])
    quality.setdefault('audited_script', script_content(script['script_outline'],script['narrative_contract']))
    quality['script_sha256'] = fingerprint(script_content(outline, script['narrative_contract']))
    master = {**_read(plan,'storyboard.master'), **reply, 'script_outline':outline,
              'narrative_contract':script['narrative_contract'], 'production_quality':quality}
    choices = master.get('media_choices', [])
    for choice in choices:
        for row in outline:
            if row['segment_id'] == choice['segment_id']:
                row['modality'] = choice['renderer']
    master['planner_brief'] = {**master.get('planner_brief', {}), 'segment_priorities':[
        {'segment_id':c['segment_id'], 'primary_worker_path':c['renderer']} for c in choices]}
    # Modality is part of the visual plan, never the audio identity.
    quality['script_sha256'] = fingerprint(script_content(outline, script['narrative_contract']))
    script.update(script_outline=outline, production_quality=quality, planner_brief=master['planner_brief'])
    html_entries = [r for r in outline if r['modality'] == 'html']
    if html_entries:
        shots, _ = _call_json_role(plan=plan, session_id=session, cfg=cfg, role_id='coordinator',
            stage=PipelineStage.PLAN, task_id='plan.storyboard', recipe=swiss_shot_plan_recipe(),
            payload={'entries':html_entries, 'visual_references':visual_reference_context()}, prompt_cache=PromptSectionCache())
        validate_shot_plan(shots.get('swiss_shots'), html_entries)
        for shot in shots['swiss_shots']:
            span=timeline['segments'][shot['segment_id']]
            allowed=cut_times(span)
            if any(min(abs(time-value) for value in allowed)>1/span['sample_rate']
                   for time in (shot['start_seconds'],shot['end_seconds'])):
                raise ValueError('trusted_audio_cut_marker_required:'+shot['shot_id'])
        master['swiss_shots'] = shots['swiss_shots']
    _write(plan, 'narration.script', script)
    _write(plan, 'storyboard.master', master)
    sync_routes(plan)
    keys=('script_outline','media_choices','swiss_shots')
    if digest({k:previous_master.get(k) for k in keys}) != digest({k:master.get(k) for k in keys}):
        for task in plan.execution_tasks:
            if task.stage in {PipelineStage.DISPATCH,PipelineStage.REVIEW,PipelineStage.POST_PRODUCE,PipelineStage.PACKAGE}:
                task.status=TaskStatus.PENDING


def retry_block_reason(plan, state: dict) -> str | None:
    """An unchanged truncated work list needs a corrected contract, not replay."""
    if state.get('status') != 'blocked' or 'truncated' not in state.get('error', ''):
        return None
    ref = state.get('error_ref')
    if ref and Path(ref).is_file():
        failure = json.loads(Path(ref).read_text(encoding='utf-8'))
        if failure.get('work', {}).get('work_id') == work_list(plan)['work_id']:
            return '输出已截断，原样继续已拦截；需要修正任务契约或输出额度后再执行。'
    return None


def advance(plan, session_id: str, source_manifest: str) -> dict:
    """Execute one frozen work list, then return without waiting on stdin."""
    from . import executor as ex
    from .production_quality import require_audio_timing
    from .audio_timeline import build_timeline
    with project_lock(plan):
        state = load_control(plan)
        if state.get('checkpoint')=='facts' and state['status']=='waiting_for_human':
            state.update(status='ready',action='facts',version=2)
        if state['status'] in {'waiting_for_human','complete'}:
            return status(plan)
        # Acquiring the OS lock proves the previous writer is no longer alive.
        # Explicit resume keeps its ledger; sent/unknown requests remain blocked.
        reason = retry_block_reason(plan, state)
        if reason:
            raise RuntimeError(reason)
        (Path(plan.runtime_layout.project_context_dir)/'stop-requested').unlink(missing_ok=True)
        load_execution_task_snapshot(plan)
        sync_routes(plan)
        require_prior_approvals(plan,state)
        active_feedback(plan)
        action = state['action']
        state.update(status='running', session_id=session_id, active_work=work_list(plan), error=None,failure=None)
        _write_json(state_path(plan), state)
        persist_plan_snapshot(plan=plan, session_id=session_id, source_manifest=source_manifest)
        try:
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
                _write_json(state_path(plan),state)
            if action == 'script':
                if state.get('rewrite_script') or not _existing_script(plan,session_id,config()):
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
                try:
                    if state.get('redo_audio'):
                        raise RuntimeError('explicit_audio_return')
                    require_audio_timing(plan,script)
                    timing = json.loads((Path(plan.runtime_layout.project_context_dir)/'timing_manifest.json').read_text(encoding='utf-8'))
                except (OSError,ValueError,RuntimeError):
                    timing = ex._synthesize_and_build_timing(plan=plan,session_id=session_id,
                        storyboard_outline=script['script_outline'],handoff_notes=_read(plan,'storyboard.master').get('handoff_notes',{}),cfg=None,
                        only_segments=(state.get('targets') or [s.id for s in plan.segments]) if state.get('redo_audio') else None)
                    timing['script_sha256'] = script['production_quality']['script_sha256']
                    _write_json(Path(plan.runtime_layout.project_context_dir)/'timing_manifest.json',timing)
                build_timeline(plan,script,timing)
                from .post_produce import _join_locked_audio
                master_key=digest([(sid,row['wav_sha256']) for sid,row in timing['audio_quality']['segments'].items()])
                state['audio_master']=_join_locked_audio(plan,[s.id for s in plan.segments],
                    Path(plan.runtime_layout.output_dir)/'audio/master'/f'{master_key}.wav')
                from .production_quality import NARRATION_PROFILE
                provider=timing.get('tts_provider','unknown')
                state['preview']={'audio':state['audio_master'],'narration_profile':dict(NARRATION_PROFILE),
                    'voice_control':{'provider':provider,'text_direction_supported':provider=='remote_speech',
                        'note':'本地模型以参考音频控制声音，不声称支持文字语调指令。完整录音仍须实际转写、声学检查与人工试听。'}}
                state['redo_audio'] = False
                task = next(t for t in plan.execution_tasks if t.id=='plan.storyboard')
                if task.status != TaskStatus.COMPLETED:
                    ex._complete_task(plan,session_id,'plan.storyboard','coordinator')
                return _wait(plan,state,'audio','storyboard')
            if action == 'storyboard':
                _visual_plan(plan,session_id,config())
                persist_plan_snapshot(plan=plan,session_id=session_id,source_manifest=source_manifest)
                return _wait(plan,state,'storyboard','batch')
            if action in {'batch','samples','repair'}:
                targets = state.get('targets') or _pending_segments(plan)[:state['batch_size']]
                # Freeze exact targets before workers enter their threads.
                state['active_work'] = work_list(plan,action,targets)
                _write_json(state_path(plan),state)
                for sid in targets:
                    for task in plan.execution_tasks:
                        if task.id.startswith('render.'+sid+'.') and task.status==TaskStatus.COMPLETED and not _media_valid(plan,task.id):
                            task.status=TaskStatus.PENDING
                    if any(t.id.startswith('render.'+sid+'.') and t.status!=TaskStatus.COMPLETED for t in plan.execution_tasks):
                        ex.run_dispatch_stage(plan=plan,session_id=session_id,segment_id=sid,
                                              shot_id=state.get('shot_id') if action=='repair' else None)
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
            if action == 'final':
                ex.run_review_stage(plan=plan,session_id=session_id,cfg=config(),prompt_cache=PromptSectionCache())
                from .post_produce import export_review_video
                state['preview'] = export_review_video(plan,session_id)
                return _wait(plan,state,'final','delivery')
            raise ValueError('unknown_production_action:'+action)
        except BaseException as exc:
            from .bootstrap import sanitize_identifier
            from .failure import failure_summary
            from .execution_control import redact_log
            import traceback
            summary=failure_summary(exc)
            path=Path(plan.runtime_layout.session_context_root)/sanitize_identifier(session_id)/'failures'/f'{digest([now(),str(exc)])[:20]}.json'
            _write_json(path,{'exception':type(exc).__name__,'detail':redact_log(str(exc)),
                             'traceback':redact_log(traceback.format_exc()),'failure':summary,
                             'request':getattr(exc,'metadata',{}),'work':state.get('active_work'),
                             **({'audio_diagnostic':exc.audio_diagnostic} if hasattr(exc,'audio_diagnostic') else {})})
            state.update(status='blocked',error=type(exc).__name__+':'+str(exc).split(':',1)[0][:120],
                         error_ref=str(path),active_work=None,failure=summary)
            _write_json(state_path(plan),state)
            raise


def _pending_segments(plan) -> list[str]:
    return [s.id for s in plan.segments if any(t.stage==PipelineStage.DISPATCH and t.id.startswith('render.'+s.id+'.')
            and t.status!=TaskStatus.COMPLETED for t in plan.execution_tasks)]


def rework_preview(plan, checkpoint: str, segment_id: str | None = None, shot_id: str | None = None) -> dict:
    """Resolve a return's concrete scope without changing revisions or approvals."""
    if checkpoint not in CHECKPOINTS:
        raise ValueError('checkpoint_required')
    if segment_id and segment_id not in {s.id for s in plan.segments}:
        raise ValueError('unknown_segment')
    visual=checkpoint in {'batch','final'}
    if visual and not segment_id:
        raise ValueError('visual_return_requires_segment')
    if shot_id:
        if not visual or not segment_id:
            raise ValueError('shot_requires_visual_segment')
        shots=list(_read(plan,'storyboard.master').get('swiss_shots',[]))
        for entry in _read(plan,'review.evidence').get('render_evidence',[]):
            receipt=entry.get('metadata',{}).get('swiss_production') or {}
            shots += [{**s,'segment_id':entry['segment_id']} for s in receipt.get('shots',[])]
        if not any(s['shot_id']==shot_id and s['segment_id']==segment_id for s in shots):
            raise ValueError('unknown_physical_shot')
    targets=[segment_id] if segment_id and visual else [s.id for s in plan.segments]
    action='repair' if visual else checkpoint
    affected=(['target_media','adjacent_cuts','segment_preview','changed_unit_audit','final_review'] if visual
              else list(CHECKPOINTS[CHECKPOINTS.index(checkpoint):]))
    return {'checkpoint':checkpoint,'segment_targets':targets,'physical_shot':shot_id,
            'affected':affected,'audio_locked':visual or checkpoint=='storyboard',
            'work_list':work_list(plan,action,targets,shot_id=shot_id or '',new_revision=True)}


def decide(plan, session_id: str, *, decision: str, checkpoint: str | None = None,
           reason: str = '', segment_id: str | None = None, shot_id: str | None = None,
           binding: str | None = None, timing_only: bool = False, listening_checks: dict | None = None) -> dict:
    from .audio_timeline import validate_timeline
    with project_lock(plan):
        state = load_control(plan)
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
                validate_timeline(plan,_read(plan,'narration.script'))
                if any((listening_checks or {}).get(key) is not True for key in LISTENING_CHECKS):
                    raise ValueError('audio_listening_confirmation_required:pronunciation,sentence_flow,voice_consistency,prosody')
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
                                      'session_id':session_id,'approved_at':now()})
            if checkpoint=='audio':
                state['approvals'][-1]['listening_checks']={key:True for key in LISTENING_CHECKS}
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
                targets = _pending_segments(plan)[:state['batch_size']]
                state['targets'] = targets
                state['action'] = 'batch' if targets else 'final'
                if checkpoint=='storyboard' and not targets:
                    state['targets']=state['approvals'][-1]['targets']
                    state['action']='batch'
            if checkpoint == 'final':
                from .review_workflow import apply_human_review_decision
                apply_human_review_decision(plan,state.get('session_id',session_id),decision='approve',reason=reason,_checkpoint_internal=True)
                state.update(status='complete',action='delivery')
        elif decision == 'return':
            if not reason.strip():
                raise ValueError('return_feedback_required')
            rework_preview(plan,checkpoint,segment_id,shot_id)
            active = {'repair':'batch','samples':'storyboard','delivery':'final'}.get(state['action'],state['action'])
            available = {current, active, *(a['checkpoint'] for a in state['approvals'])}
            if checkpoint not in available:
                raise ValueError('checkpoint_not_available:'+checkpoint)
            target = shot_id or segment_id or checkpoint
            state['revisions'][target] = state['revisions'].get(target,0)+1
            from .bootstrap import sanitize_identifier
            for old in state['feedback']:
                upstream=checkpoint in {'facts','script','audio','storyboard'} and CHECKPOINTS.index(old['checkpoint'])>=CHECKPOINTS.index(checkpoint)
                if upstream or old.get('target')==target:
                    old.update(resolved=True,resolution='superseded')
            folder=Path(plan.runtime_layout.session_context_root)/sanitize_identifier(session_id)/'review-returns'
            record={'decision':'return','reason':reason,'segment_id':segment_id,'shot_id':shot_id,
                    'checkpoint':checkpoint,'target':target,'at':now(),
                    'target_roles':['coordinator','reviewer','html_worker','manim_worker','svg_worker']}
            path=folder/f'feedback-{len(state["feedback"]):04d}-{digest(record)[:12]}.json'
            _write_json(path,record);_write_json(folder/'latest.json',record)
            state['feedback'].append({'checkpoint':checkpoint,'target':target,'segment_id':segment_id,
                                      'path':str(path),'sha256':hashlib.sha256(path.read_bytes()).hexdigest(),
                                      'resolved':False,'at':record['at']})
            action = checkpoint if checkpoint in {'facts','script','audio','storyboard'} else 'repair'
            if action == 'repair' and not segment_id:
                raise ValueError('visual_return_requires_segment')
            load_execution_task_snapshot(plan)
            sync_routes(plan)
            affected = ['review.outputs','post_produce.outputs','package.delivery']
            if action == 'repair':
                affected += [t.id for t in plan.execution_tasks if t.id.startswith('render.'+segment_id+'.')]
                for approval in state['approvals']:
                    if approval['checkpoint']=='storyboard' and segment_id in approval.get('targets',[]):
                        approval.setdefault('revoked_samples',[]).append(segment_id)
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
            if action == 'script':
                # A revision request is explicit; the approved old prose must
                # not be silently returned as a completed new script.
                state['rewrite_script'] = True
            state.update(status='ready',action=action,targets=[segment_id] if segment_id else [],
                         shot_id=shot_id,active_work=None,error=None)
            persist_plan_snapshot(plan=plan,session_id=session_id,source_manifest='checkpoint_return')
            order = CHECKPOINTS.index('batch' if action=='repair' else checkpoint)
            state['approvals'] = [a for a in state['approvals'] if CHECKPOINTS.index(a['checkpoint']) < order
                                  or (a['checkpoint']=='batch' and segment_id not in a.get('targets',[]))]
        else:
            raise ValueError('unsupported_checkpoint_decision')
        _write_json(state_path(plan),state)
        return status(plan)
