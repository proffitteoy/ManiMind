"""Project-owned human checkpoints and bounded, resumable work lists."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
import hashlib
import json
import math
import os
from pathlib import Path

from .artifact_store import (output_path_for_key, read_project_output as _read,
                             write_project_output as _write)
from .execution_control import PROFILES, digest, ledger_summary, now, work_input_sha256, worker_limit
from .models import PipelineStage, SegmentModality, TaskStatus
from .production_assets import source_bindings as _sources, visual_bindings as _visual_bindings
from .runtime_store import _write_json, load_execution_task_snapshot, persist_plan_snapshot

CHECKPOINTS = ('facts', 'narrative', 'script', 'audio', 'storyboard', 'batch', 'final')
HUMAN_CHECKPOINTS = ('narrative','script','audio','final')
LISTENING_CHECKS = ('pronunciation','sentence_flow','voice_consistency','prosody')


def review_mode():
    mode = os.environ.get('MANIMIND_HUMAN_REVIEW', 'essential')
    if mode not in {'essential', 'stepwise'}:
        raise ValueError('invalid_human_review_mode:' + mode)
    return mode

def automatic_checkpoint(checkpoint):
    return checkpoint in {'storyboard', 'batch'} and review_mode() == 'essential'


def state_path(plan) -> Path:
    return Path(plan.runtime_layout.project_context_dir) / 'production-control.json'


def _legacy_control(plan) -> dict:
    path = state_path(plan)
    state = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {
        'version': 2, 'status': 'ready', 'action': 'facts', 'approvals': [],
        'revisions': {}, 'feedback': [], 'batch_size': 3, 'completed_batches': [],
        'narrative_first_required': True}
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


def require_creative_brief(plan, state) -> None:
    if state.get('narrative_first_required') and not plan.source_bundle.creative_brief:
        script=_read(plan,'narration.script')
        if script.get('production_quality',{}).get('human_authority'):
            from .production_quality import require_preproduction
            require_preproduction(script,plan)
            return
        raise ValueError('creative_brief_required_for_new_project:新项目请先填写核心问题 central_question '
                         '和传播目标 communication_goal；文字终端会引导填写。')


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
        if reference.get('resolved') or reference.get('authority')=='independent_review':
            continue
        path=Path(reference['path']).resolve()
        if not path.is_relative_to(root) or hashlib.sha256(path.read_bytes()).hexdigest()!=reference['sha256']:
            raise ValueError('feedback_reference_changed')
        records.append(json.loads(path.read_text(encoding='utf-8')))
    return records


def latest_visual_repair(plan, target):
    """A newer ordinary return supersedes an older structured title edit."""
    for feedback in reversed(active_feedback(plan)):
        repair = next((r for r in feedback.get('repairs', []) if r.get('shot_id')==target), None)
        if repair is not None:
            return repair
        if target in feedback.get('shot_targets', []) or target in {feedback.get('shot_id'),feedback.get('segment_id')}:
            return None
    return None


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


def _work_bindings(plan,action: str) -> dict:
    root=Path(__file__).resolve().parents[2]
    paths=[root/'src/manimind/prompt_system.py',root/'src/manimind/context_assembly.py',
           root/'src/manimind/contract_store.py',root/'src/manimind/shot_budget.py']
    if action in {'batch','samples','repair'}:
        paths.append(root/'src/manimind/shot_queue.py')
        paths.append(root/'src/manimind/candidate_protocol.py')
    paths+=list((root/'src/manimind/contracts').glob('*.json'))
    if action in {'facts','narrative','script'}:
        paths.append(root/'src/manimind/ingest.py')
        paths += [root/'src/manimind/contract_store.py',root/'src/manimind/artifact_store.py']
    if action=='facts':
        paths.append(root/'src/manimind/stages/summarize.py')
    if action=='script':
        paths+=list((root/'resources/skills/mathematician-humanizer').rglob('*.md'))
    project=Path(plan.runtime_layout.project_context_dir)
    draft=load_control(plan).get('script_draft')
    if draft and action in {'facts','script'}:
        paths.append(Path(draft))
    imported=load_control(plan).get('script_import')
    if imported and action=='script':
        paths.append(Path(imported['path']))
    paths.append(project/'execution-policy.json')
    if action!='facts':
        paths += [output_path_for_key(plan,'unused',f'{plan.project_id}.{key}')
                  for key in ('research.summary','formula.catalog','glossary')]
    if plan.source_bundle.creative_brief and action in {'narrative', 'script'}:
        paths.append(Path(__file__).with_name('stages')/'plan.py')
        paths.append(output_path_for_key(plan, 'unused', f'{plan.project_id}.narrative.options'))
    if action in {'audio','batch','samples','repair','captions','final'}:
        paths.append(output_path_for_key(plan,'unused',f'{plan.project_id}.narration.script'))
    if action == 'audio':
        paths += [root/'src/manimind/executor.py',root/'src/manimind/tts.py',root/'src/manimind/audio_timeline.py',
                  root/'src/manimind/audio_quality.py',root/'src/manimind/performance.py',root/'configs/speech-pronunciation.json']
        paths += [root/'src/manimind/stages/audio.py',root/'src/manimind/artifact_store.py',
                  root/'src/manimind/runtime_store.py',root/'src/manimind/task_board.py']
        if os.environ.get('MANIMIND_TTS_PROVIDER')=='vibevoice':
            from .performance import profile_path
            from .streaming_audio import enabled
            if not enabled():
                paths.append(profile_path())
            else:
                paths.append(root/'src/manimind/streaming_audio.py')
            paths.append(root/'src/manimind/local_speech.py')
            for name in ('MANIMIND_LOCAL_TTS_MODEL_DIR','MANIMIND_LOCAL_ASR_MODEL_DIR'):
                if os.environ.get(name): paths.append(Path(os.environ[name])/'manimind-model.json')
            if os.environ.get('MANIMIND_LOCAL_SPEECH_REFERENCE_AUDIO'):
                paths.append(Path(os.environ['MANIMIND_LOCAL_SPEECH_REFERENCE_AUDIO']))
    if action=='storyboard':
        paths.append(root/'src/manimind/stages/storyboard.py')
    if action in {'storyboard','batch','samples','repair','captions','final'}:
        paths += [project/'audio-timeline.json',project/'timing_manifest.json']
    if action in {'batch','captions','final'}:
        paths.append(root/'src/manimind/caption_track.py')
    if action in {'batch','samples','repair','final'}:
        paths.append(output_path_for_key(plan,'unused',f'{plan.project_id}.storyboard.master'))
    if action in {'final','delivery'}:
        paths += [root/'src/manimind/post_produce.py',
                  output_path_for_key(plan,'unused',f'{plan.project_id}.visual.transitions')]
    if action in {'batch','samples','repair'}:
        paths += [root/'src/manimind'/name for name in (
            'agent_harness.py', 'llm_client.py', 'execution_control.py', 'request_admission.py',
            'worker_adapters.py', 'visual_quality.py')]
        paths += [root/'src/manimind/stages/dispatch.py',root/'src/manimind/artifact_store.py',
                  root/'src/manimind/task_board.py']
        paths.append(root/'pyproject.toml')
        paths.append(root/'scripts/manim_layout.py')
    if action=='final':
        paths += [root/'src/manimind/stages/review.py',root/'src/manimind/review_evidence.py']
        paths.append(output_path_for_key(plan,'unused',f'{plan.project_id}.review.evidence'))
    if action in {'facts','narrative','script','audio','storyboard','batch','samples','repair','final'}:
        paths.append(root/'src/manimind/trace_store.py')
    paths.append(root/'src/manimind/production_graph.py')
    if action in {'facts','narrative','script','audio','storyboard','batch','samples','repair','final'}:
        paths += [root/'src/manimind/role_executor.py',root/'src/manimind/contract_store.py']
    if action in {'facts','narrative','script'}:
        paths.append(root/'src/manimind/stages/plan.py')
    if action == 'delivery':
        paths += [root/'src/manimind/stages/package.py',root/'src/manimind/post_produce.py',
                  root/'src/manimind/artifact_store.py']
    bindings={**_sources(plan),**{str(p):hashlib.sha256(p.read_bytes()).hexdigest() for p in paths if p.is_file()}}
    if action=='audio' and os.environ.get('MANIMIND_TTS_PROVIDER')=='vibevoice':
        bindings['local_speech_configuration']=work_input_sha256('local_speech_configuration')
        from .streaming_audio import enabled
        if enabled():
            bindings['stream_speech_settings']=work_input_sha256('stream_speech_settings')
            bindings.update(_visual_bindings())
    if action in {'storyboard','batch','samples','repair','final'}:
        bindings.update(_visual_bindings())
    if action in {'audio','storyboard','batch','samples','repair'}:
        from .visual_preparation import enabled
        if action == 'audio' and enabled():
            bindings.update(_visual_bindings())
        preparation = root/'src/manimind/visual_preparation.py'
        bindings[str(preparation)] = hashlib.sha256(preparation.read_bytes()).hexdigest()
        if action != 'audio':
            from .visual_preparation import input_files
            bindings.update(input_files(plan))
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


def _media_valid(plan,task_id: str, *, evidence=None, control=None, issues=None) -> bool:
    from .production_quality import require_media_quality
    entries=[e for e in (evidence if evidence is not None else _read(plan,'review.evidence').get('render_evidence',[])) if e.get('task_id')==task_id]
    if len(entries)!=1:
        if issues is not None:
            issues[task_id.removeprefix('render.').rsplit('.',1)[0]] = '镜头回执缺失或重复'
        return False
    try:
        require_media_quality(entries)
        from .production_assets import read_version
        reference=(control if control is not None else load_control(plan)).get('media_versions',{}).get(entries[0]['segment_id'])
        if reference:
            files=read_version(reference)['files']
            for name,value in files.items():
                if Path(name).name in {'card-wall-index.html','swiss-index.html'}:continue
                if not Path(name).is_file() or hashlib.sha256(Path(name).read_bytes()).hexdigest()!=value['sha256']:
                    if issues is not None:
                        issues[entries[0]['segment_id']] = '产物文件缺失或已修改：'+Path(name).name
                    return False
    except (ValueError,OSError,KeyError,RuntimeError) as exc:
        if issues is not None:
            issues[entries[0]['segment_id']] = str(exc)
        return False
    return True


def work_list(plan, action: str | None = None, targets: list[str] | None = None, *,
              shot_id: str | None = None, new_revision: bool = False, read_only: bool = False,
              repairs: list[dict] | None = None) -> dict:
    """Offline task estimates; finite limits exist only in explicit policy."""
    state = load_control(plan)
    action = action or state.get('action', 'facts')
    narrative_first = bool(plan.source_bundle.creative_brief or state.get('narrative_first_required'))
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
        from .ingest import source_chunks
        from .stages.summarize import research_merge_count
        count=len(source_chunks(plan, persist=False) if read_only else source_chunks(plan))
        add('summarize', 'explore.references', 'research',count)
        add('summarize', 'summarize.research', 'research',research_merge_count(count))
    if action == 'narrative' or action == 'facts' and narrative_first:
        add('plan', 'plan.research_brief', 'script', recipes=['narrative-options'])
    elif action in {'facts', 'script'}:
        if not narrative_first:
            add('plan', 'plan.research_brief', 'script')
        add('plan', 'plan.storyboard', 'script', 2+2*corrections,
            recipes=['continuous-script', 'coordinator-storyboard', 'script-repair', 'humanizer-editorial'])
        add('plan', 'plan.storyboard', 'text_audit', 2+2*corrections, recipes=['script-preflight'])
        if action=='script' and state.get('script_import'):
            rows=[]
    elif action == 'audio':
        _read(plan, 'narration.script')
        timing_path = Path(plan.runtime_layout.project_context_dir)/'timing_manifest.json'
        provider = os.environ.get('MANIMIND_TTS_PROVIDER','powershell_sapi')
        if provider not in {'pocket_tts','f5_tts'}:
            add('plan','audio.spoken-reading','script',1+corrections,'audio',recipes=['spoken-reading'])
            add('plan','audio.spoken-reading-audit','text_audit',1+corrections,'audio',recipes=['spoken-reading-audit'])
            add('plan','audio.prosody','script',1+corrections,'audio',recipes=['prosody'])
            add('plan','audio.prosody-audit','text_audit',1+corrections,'audio',recipes=['prosody-audit'])
        add('plan', 'audio.complete_narration', 'tts',1,'audio')
        rows[-1]['synthesis_scope']='complete_narration'
        if provider not in {'remote_speech','elevenlabs'}:
            rows[-1].update(max_sends=0,estimated_sends=0,max_input_bytes=0,max_output_tokens=0,max_images=0,local_compute=True)
        if provider in {'pocket_tts','f5_tts'}:
            rows[-1]['blocking_reason']='当前后端依赖独立短块生成，不支持整稿连续配音。'
        from .visual_preparation import enabled
        if enabled():
            add('plan', 'plan.visual-preparation', 'script', recipes=['visual-preparation'])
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
    if action in {'batch','captions','final'}:
        add('post_produce','captions.render','manim',1,'captions')
        rows[-1].update(max_sends=0,estimated_sends=0,max_input_bytes=0,max_output_tokens=0,max_images=0,local_compute=True)
    def reuse(row,reason):
        row.update(planned_operations=0,max_sends=0,estimated_sends=0,max_input_bytes=0,max_output_tokens=0,max_images=0,reuse=reason)
    if action=='facts' and not new_revision and not state.get('rebuild_facts') and all(_read(plan,k) for k in ('research.summary','glossary','formula.catalog')):
        if (Path(plan.runtime_layout.project_context_dir)/'humanizer-evidence.json').is_file():
            for row in rows:
                if row['stage']=='summarize':reuse(row,'existing_verified_source_candidates')
    if action=='script' and not new_revision and not state.get('rewrite_script') and not state.get('script_import'):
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
    if action == 'audio':
        from .visual_preparation import read_preparation
        if read_preparation(plan):
            for row in rows:
                if row['task_id'] == 'plan.visual-preparation':reuse(row, 'bound_visual_drafts')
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
    for row in rows:
        if row['profile']!='html' or row['stage']!='dispatch':
            continue
        requests = [(next((r for r in repairs if r['shot_id']==t),None) if repairs is not None
                     else latest_visual_repair(plan,t)) for t in row.get('targets', [])]
        if row['profile']=='html' and requests and all(r and r.get('kind')=='title_only' for r in requests):
            row.update(execution_kind='title_only', estimated_sends=0, max_sends=0,
                       max_input_bytes=0, max_output_tokens=0, max_images=0)
    cfg=(None if rows and all(r.get('execution_kind')=='title_only' for r in rows)
         else load_llm_runtime_config(require_secrets=False))
    known,unknown={},0
    for row in rows:
        if row.get('execution_kind')=='title_only':
            row.update(route={'name':'programmatic'},known_cost_upper={},unknown_cost_sends=0)
            continue
        profile=row['profile']
        if row['task_id']=='audio.spoken-reading-audit':
            selected=cfg.review
            route,model=selected.route_name,selected.model
            endpoint=selected.endpoint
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
            endpoint=selected.endpoint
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
    if action == 'audio' and any(row['task_id'] == 'plan.visual-preparation' for row in rows):
        result['visual_preparation'] = {'enabled': True, 'scope': 'remote untimed plan, code and SVG drafts only',
            'local_heavy_work': 'TTS completes before ASR; rendering follows measured audio and listening',
            'authority': 'reference only; no changes to the manuscript or production approvals'}
    if action in {'batch','samples','repair'}:
        result['candidate_protocol'] = 0 if policy.get('candidate_protocol')=='legacy' else 1
        result['visual_checkpoint'] = {'enabled':True, 'require_frame_reads':True,
                                      'scope':'inspect current rendered evidence; image routes read current frames before inspection',
                                      'authority':'no AI content approval or user approval'}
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


def manuscript_status(plan, *, require_current=False):
    """Compare the saved working file with the imported text without changing either."""
    script=_read(plan,'narration.script')
    text=script.get('full_narration','')
    if not text:
        return {}
    if script.get('editable_path'):
        path=Path(script['editable_path'])
    else:
        from .production_quality import fingerprint,script_content
        base=fingerprint(script_content(script['script_outline'],script['narrative_contract']))
        path=Path(plan.runtime_layout.output_dir)/'manuscripts'/base/'讲稿.md'
        if not path.is_file():
            return {}
    result={'path':str(path),'imported_characters':len(text),
            'imported_sha256':hashlib.sha256(text.encode('utf-8')).hexdigest(),'matches':False}
    try:
        raw=path.read_bytes()
        saved=raw.decode('utf-8-sig')
        sha=hashlib.sha256(raw).hexdigest()
        ending=' / '.join(line.strip() for line in saved.rstrip().splitlines()[-2:])[-120:]
        result.update(matches=saved==text,characters=len(saved),sha256=sha,ending=ending)
        result['message']=(f'讲稿：已同步 · {len(saved):,} 字符 · 版本 {sha[:12]}' if result['matches'] else
            f'讲稿：文件已修改，尚未导入 · 已保存 {len(saved):,} / 已导入 {len(text):,} 字符')+'\n结尾：'+ending
    except (OSError,UnicodeError) as exc:
        result.update(message='讲稿文件无法读取，请先保存 UTF-8 文件并重新导入。',detail=str(exc))
    if require_current and not result['matches']:
        raise ValueError('manuscript_not_imported:讲稿文件已修改或无法读取，请先保存并导入最新讲稿，再确认配音。')
    return result


def status(plan, *, view=None) -> dict:
    from .production_graph import snapshot
    state = load_control(plan)
    saved = snapshot(plan)
    checkpoint_id = saved.config['configurable']['checkpoint_id'] if saved and saved.values else None
    next_action = state.get('action', 'facts')
    targets = state.get('targets', [])
    storyboard_issue = None
    if state['status'] == 'waiting_for_human':
        next_action = state['next_action']
    if (state.get('checkpoint') == 'storyboard' and not state.get('samples_verified')
            and (state['status'] == 'waiting_for_human'
                 or state['status'] == 'blocked' and state.get('action') == 'samples')):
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
    elif state['status']=='waiting_for_human' and automatic_checkpoint(state.get('checkpoint')):
        actions = ['continue','return']
    if state.get('audio_master'):
        actions += ['realign', 'update_timing']
        if _read(plan,'storyboard.master').get('shots'):
            actions.append('update_transitions')
    busy = state['status'] == 'running' and writer_active(plan)
    if state['status'] == 'running':
        actions = ['cancel'] if busy else ['continue','cancel','return']
    if state['status']=='complete':actions=['return']
    from .execution_control import pending_requests
    pending = pending_requests(plan)
    unsettled = pending_requests(plan, costs=True)
    if (pending or unsettled) and not busy:
        actions.append('reconcile_request')
    script=script_for_editing(plan,state) if state['status']!='running' else {}
    audio_status={'status':'missing','speech_policy':dict(plan.speech_policy)}
    if (Path(plan.runtime_layout.project_context_dir)/'timing_manifest.json').is_file():
        from .production_quality import require_audio_timing
        try:
            require_audio_timing(plan,_read(plan,'narration.script'))
        except (ValueError,RuntimeError,OSError,KeyError) as exc:
            audio_status.update(status='unavailable',detail=str(exc),
                message='当前口播版本尚无有效音轨；历史录音保留，需在音频阶段建立匹配版本。')
        else:
            audio_status['status']='valid'
    blocking_requests=[]
    if not busy and next_action=='audio' and (state.get('redo_audio') or audio_status['status']!='valid'):
        from .stages.audio import audio_request_blockers
        blocking_requests=audio_request_blockers(pending)
    if (state['status']!='running' and script.get('full_narration') and script.get('narrative_contract')
            and (state.get('checkpoint')=='script' or state.get('action')=='script'
                 or any(a['checkpoint']=='script' for a in state.get('approvals',[])))):
        actions.append('import_script')
    # Build estimates on a detached plan: a read must not rebuild the caller's DAG.
    from copy import deepcopy
    view = deepcopy(plan) if view is None else view
    sync_routes(view)
    from .production_graph import restore_tasks
    if saved and saved.values:
        restore_tasks(view,state)
    else:
        load_execution_task_snapshot(view)
    from .runtime import derive_current_stage
    rendered_tasks = [t.id for t in view.execution_tasks
                      if t.stage == PipelineStage.DISPATCH and t.status == TaskStatus.COMPLETED]
    review_status = next((t.status.value for t in view.execution_tasks if t.id == 'review.outputs'), 'pending')
    evidence = output_path_for_key(view, state.get('session_id') or 'unused', f'{view.project_id}.review.evidence')
    output=Path(plan.runtime_layout.output_dir).resolve()
    links={}
    for key,value in {**state.get('preview',{}),**({'audio':state['audio_master']} if state.get('audio_master') else {})}.items():
        if isinstance(value,str) and Path(value).is_file() and Path(value).resolve().is_relative_to(output):
            from urllib.parse import quote
            links[key]='/outputs/'+quote(plan.project_id)+'/'+quote(Path(value).resolve().relative_to(output).as_posix())
    return {**state, 'human_review_mode':review_mode(),
            'human_checkpoints':list(HUMAN_CHECKPOINTS if review_mode()=='essential' else CHECKPOINTS[1:]), 'project_id': plan.project_id, 'session_id': state.get('session_id'),
            'task_results': [task.to_dict() for task in view.execution_tasks],
            'current_stage': derive_current_stage(view).value, 'rendered_tasks': rendered_tasks,
            'review_status': review_status, 'review_evidence': str(evidence) if evidence.is_file() else None,
            'audio_status':audio_status, 'manuscript':manuscript_status(plan),
            'phase': {'facts':'research','batch':'render','samples':'storyboard',
                             'repair':'render'}.get(state.get('action'),state.get('action')),
            'checkpoint_id':checkpoint_id, 'target_version':version_token(state), 'available_actions':actions,
            'updated_at':saved.created_at if saved else None,
            'current_versions':state.get('versions',{}),
            'current_shots':state.get('media_versions',{}),
            'pending_requests':pending, 'blocking_requests':blocking_requests,
            'unsettled_requests':unsettled,
            'narrative_options': _read(plan, 'narrative.options')
                if state.get('checkpoint') == 'narrative' and state['status'] == 'waiting_for_human' else None,
            'issues':state.get('warnings',[]) + ([state['failure']] if state.get('failure') else [])
                     + ([{'message':audio_status['message'],'detail':audio_status['detail']}]
                        if audio_status['status']=='unavailable' else [])
                     + ([{'message':'当前分镜未通过制作校验，继续时会重做；若缺实测时间，请先重新对齐。',
                          'detail':storyboard_issue}] if storyboard_issue else []),
            'artifacts':state.get('preview',{}), 'links':links,
            'shots':_read(plan,'storyboard.master').get('shots',[]),
            'costs':ledger_summary(Path(plan.runtime_layout.project_context_dir),read_only=True),
            'work_list':work_list(view,next_action,targets,read_only=True)}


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
    phases = [work_list(plan,action,read_only=True) for action in ('facts','script','audio','storyboard')]
    phases.append(work_list(plan,'batch',[s.id for s in plan.segments],read_only=True))
    phases.append(work_list(plan,'captions',read_only=True))
    phases.append(work_list(plan,'final',read_only=True))
    return {'project_id':plan.project_id,'phases':phases,
            'totals':{key:None if any(p['totals'][key] is None for p in phases) else sum(p['totals'][key] for p in phases)
                      for key in ('max_sends','max_input_bytes','max_output_tokens','max_images','estimated_sends')},
            'ledger':ledger_summary(Path(plan.runtime_layout.project_context_dir),read_only=True),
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




def require_prior_approvals(plan, state: dict) -> None:
    for approval in state['approvals']:
        if approval.get('authority')=='automated_checks' and approval['checkpoint'] not in {'storyboard','batch'}:
            raise RuntimeError('invalid_automatic_checkpoint')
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


def revalidate_batch_coverage(plan, state: dict) -> None:
    """Recover missing technical checks for completed media; never grant human approval."""
    covered = {sid for a in state['approvals'] if a['checkpoint'] in {'batch','storyboard'}
               for sid in a.get('targets',[]) if sid not in a.get('revoked_samples',[])}
    missing = [s.id for s in plan.segments if s.id not in covered]
    if not missing:
        return
    if not automatic_checkpoint('batch'):
        raise RuntimeError('batch_approval_coverage_required')
    require_prior_approvals(plan,state)
    checks = []
    for sid in missing:
        tasks = [t for t in plan.execution_tasks if t.stage==PipelineStage.DISPATCH and t.id.startswith('render.'+sid+'.')]
        if len(tasks)!=1 or tasks[0].status!=TaskStatus.COMPLETED or not _media_valid(plan,tasks[0].id):
            raise RuntimeError('batch_media_validation_required:'+sid)
        checks.append({'checkpoint':'batch','targets':[sid],
                       'binding':checkpoint_binding(plan,'batch',[sid],state),
                       'session_id':state['session_id'],'authority':'automated_checks',
                       'validated_at':now(),'reason':'completed_media_revalidated',
                       'version_refs':{key:ref for key,ref in state.get('versions',{}).items()
                                       if key in {'script','spoken','audio','storyboard','preview'}}})
    state['approvals'].extend(checks)


def require_delivery_approval(plan) -> None:
    state = load_control(plan)
    required = set(CHECKPOINTS) - {'facts','batch'}
    if not (plan.source_bundle.creative_brief or state.get('narrative_first_required')):
        required.discard('narrative')
    script=_read(plan,'narration.script')
    if script.get('production_quality',{}).get('human_authority'):
        from .production_quality import require_preproduction
        require_preproduction(script,plan)
        required.discard('narrative')
    if state.get('action')!='delivery' or not required.issubset({a['checkpoint'] for a in state['approvals']}):
        raise RuntimeError('production_checkpoints_required')
    covered = {sid for a in state['approvals'] if a['checkpoint'] in {'batch','storyboard'}
               for sid in a.get('targets',[]) if sid not in a.get('revoked_samples',[])}
    if covered != {s.id for s in plan.segments}:
        raise RuntimeError('batch_approval_coverage_required')
    require_prior_approvals(plan,state)


def save_timeline(plan, segment_id: str, sentences: list, bookmarks: list, confirmed: bool) -> dict:
    from .audio_timeline import timeline_path
    current = status(plan)
    if not current.get('versions',{}).get('audio'):
        raise RuntimeError('complete_recording_required')
    command(plan,action='update_timing',checkpoint_id=current['checkpoint_id'],
        target_version=current['target_version'],entries=[{'segment_id':segment_id,
            'sentences':sentences,'bookmarks':bookmarks,'confirmed':confirmed}])
    return json.loads(timeline_path(plan).read_text(encoding='utf-8'))


def samples(plan,session_id: str,source_manifest: str) -> dict:
    current = status(plan)
    if current.get('checkpoint')!='storyboard' or current['status']!='waiting_for_human':
        raise RuntimeError('samples_require_storyboard_checkpoint')
    if current['work_list']['action']=='samples' and not _sample_targets(plan):
        raise RuntimeError('sample_media_choices_required')
    # The terminal's legacy entry must use the same revalidation and frozen
    # work list as the API, including re-planning an invalid old storyboard.
    return command(plan,action='continue',checkpoint_id=current['checkpoint_id'],
        target_version=current['target_version'],session_id=session_id,source_manifest=source_manifest)


def _sample_targets(plan) -> list[str]:
    targets,types=[],set()
    for choice in _read(plan,'storyboard.master').get('media_choices',[]):
        if choice['renderer'] not in types and len(targets)<2:
            targets.append(choice['segment_id']);types.add(choice['renderer'])
    return targets


def wait_for_review(plan, state: dict, checkpoint: str, next_action: str, targets=None) -> dict:
    state.update(status='waiting_for_human', checkpoint=checkpoint, next_action=next_action,
                 targets=targets or [], active_work=None, error=None)
    from .production_assets import capture_versions
    capture_versions(plan,state)
    state['binding'] = checkpoint_binding(plan, checkpoint, targets, state)
    if automatic_checkpoint(checkpoint):
        state['task_results'] = [task.to_dict() for task in plan.execution_tasks]
        _apply_decision(plan, state, state['session_id'], decision='approve', _automatic=True)
    return state


def begin_stage(plan, state):
    """Apply command/approval constraints before a Graph stage can produce work."""
    if state.get('action')=='audio':
        manuscript_status(plan,require_current=True)
    require_creative_brief(plan, state)
    load_execution_task_snapshot(plan)
    sync_routes(plan)
    require_prior_approvals(plan, state)
    active_feedback(plan)
    # Local producers such as delivery do not enter request_task. Recheck the
    # original frozen list here too; never replace or extend an old work list.
    from .execution_control import RequestBlocked
    for name, expected in (state.get('active_work') or {}).get('bindings', {}).items():
        if work_input_sha256(name) != expected:
            raise RequestBlocked('work_inputs_changed:' + name)


def commit_storyboard(plan, session_id, master, previous, source_manifest):
    """Commit a verified storyboard and apply the existing route invalidation."""
    records = []
    if master.get('stream_adoptions'):
        from .streaming_audio import ready_candidates, adopt_media
        records = [r for r in ready_candidates(plan) if r['reference'] in master['stream_adoptions']]
        if len(records)!=len(master['stream_adoptions']):
            raise ValueError('stream_adoption_evidence_changed')
    from .post_produce import transition_plan
    transitions=(transition_plan(plan,master['transitions'],shots=master['shots'])
                 if 'transitions' in master else None)
    # Edit metadata has its own identity so it cannot revoke unchanged shots.
    master={key:value for key,value in master.items() if key!='transitions'}
    # Save only the fully verified view; manuscript approval stays independent.
    _write(plan,'storyboard.master',master)
    if transitions is not None:
        _write(plan,'visual.transitions',transitions)
    sync_routes(plan)
    changed={r['shot_id'] for r in master['shots'] if r not in previous.get('shots',[])}
    for task in plan.execution_tasks:
        if (task.stage==PipelineStage.DISPATCH and task.id.split('.')[1] in changed
                or task.stage in {PipelineStage.REVIEW,PipelineStage.POST_PRODUCE,PipelineStage.PACKAGE}):
            task.status=TaskStatus.PENDING
    if records:
        adopt_media(plan,session_id,records)
    persist_plan_snapshot(plan=plan,session_id=session_id,source_manifest=source_manifest)


def prepare_dispatch(plan, state):
    """Freeze the current batch before any worker or caption thread starts."""
    action = state['action']
    state['batch_size'] = worker_limit('MANIMIND_BATCH_SIZE')
    targets = state.get('targets') or next_dispatch_targets(plan,state)
    # Keep the original exact targets frozen before starting either producer.
    state['active_work'] = work_list(plan,action,targets)
    plan.production_context.update(state)
    for sid in targets:
        for task in plan.execution_tasks:
            if task.id.startswith('render.'+sid+'.') and task.status==TaskStatus.COMPLETED and not _media_valid(plan,task.id):
                task.status=TaskStatus.PENDING
    pending=[sid for sid in targets if any(t.id.startswith('render.'+sid+'.') and t.status!=TaskStatus.COMPLETED
                                         for t in plan.execution_tasks)]
    return targets, pending


def next_dispatch_targets(plan, state):
    """Freeze all authorized ready shots; explicit batch/review limits still apply."""
    pending = _pending_segments(plan)
    mode = os.environ.get('MANIMIND_DISPATCH_MODE','rolling')
    if mode not in {'rolling','batch'}:
        raise ValueError('invalid_dispatch_mode:'+mode)
    if mode=='batch' or review_mode()=='stepwise' or 'MANIMIND_BATCH_SIZE' in os.environ:
        return pending[:state.get('batch_size',worker_limit('MANIMIND_BATCH_SIZE'))]
    return pending


def batch_preview_targets(plan, action, targets):
    """Include only completed, valid neighbors of a targeted visual repair."""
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
    return preview_targets


def _record_failure(plan, state, exc):
    from .bootstrap import sanitize_identifier
    from .failure import failure_summary
    from .execution_control import redact_log
    import traceback
    summary = failure_summary(exc)
    summary['context'].setdefault('part',state['action'])
    path = (Path(plan.runtime_layout.session_context_root)/sanitize_identifier(state['session_id'])/
            'failures'/f'{digest([now(),str(exc)])[:20]}.json')
    _write_json(path, {'exception':type(exc).__name__,'detail':redact_log(str(exc)),
        'traceback':redact_log(traceback.format_exc()),'failure':summary,
        'request':getattr(exc,'metadata',{}),
        **({'audio_diagnostic':exc.audio_diagnostic} if hasattr(exc,'audio_diagnostic') else {}),
        **({'quality_diagnostic':exc.quality_diagnostic} if hasattr(exc,'quality_diagnostic') else {})})
    state.update(status='blocked',error=type(exc).__name__+':'+str(exc).split(':',1)[0][:120],
                 error_ref=str(path),active_work=None,failure=summary,
                 error_type=type(exc).__name__,error_message=redact_log(str(exc)))


def advance(plan, session_id: str, source_manifest: str) -> dict:
    current = status(plan)
    if current['status'] in {'waiting_for_human','complete'}:
        return current
    return command(plan,action='continue',checkpoint_id=current['checkpoint_id'],
        target_version=current['target_version'],session_id=session_id,source_manifest=source_manifest)


def _pending_segments(plan) -> list[str]:
    return [s.id for s in plan.segments if any(t.stage==PipelineStage.DISPATCH and t.id.startswith('render.'+s.id+'.')
            and t.status!=TaskStatus.COMPLETED for t in plan.execution_tasks)]


def rework_preview(plan, checkpoint: str, segment_id: str | None = None, shot_id: str | None = None,
                   repairs: list[dict] | None = None) -> dict:
    """Resolve a return's concrete scope without changing revisions or approvals."""
    if checkpoint not in CHECKPOINTS:
        raise ValueError('checkpoint_required')
    from .production_assets import resolve_shots
    board=_read(plan,'storyboard.master')
    visual=checkpoint in {'batch','final'}
    if repairs is not None:
        if (not visual or segment_id or shot_id or not isinstance(repairs,list) or not repairs
                or any(not isinstance(row,dict) or (row.get('kind') != 'title_only' and
                       (set(row)!=({'kind','shot_id','reason'} if row.get('kind')=='timing_only' else {'shot_id','reason'}) or not isinstance(row['shot_id'],str)
                        or not isinstance(row['reason'],str) or not row['reason'].strip())) for row in repairs)):
            raise ValueError('visual_repairs_required:shot_id_and_reason_per_target')
        from .production_assets import shot_view
        timing_shots = (shot_view(plan,board.get('shots', []))
                        if any(row.get('kind')=='timing_only' for row in repairs) else [])
        for repair in repairs:
            if repair.get('kind') == 'timing_only':
                shot = next((row for row in timing_shots if row.get('shot_id')==repair['shot_id']), {})
                duration = shot.get('duration_seconds')
                if (shot.get('renderer')!='manim' or type(duration) not in (int,float)
                        or not math.isfinite(duration) or duration<=0):
                    raise ValueError('timing_only_requires_measured_manim_shot')
            if repair.get('kind') == 'title_only':
                from .swiss_production import title_only_slots
                source = Path(plan.runtime_layout.output_dir)/'html'/str(repair.get('shot_id', ''))/str(repair.get('shot_id', ''))/'slots.json'
                if not any(row.get('shot_id')==repair.get('shot_id') and row.get('renderer')=='html'
                           for row in board.get('shots', [])):
                    raise ValueError('title_only_requires_html_shot')
                title_only_slots(repair, source.read_bytes())
        if len({row['shot_id'] for row in repairs})!=len(repairs):
            raise ValueError('duplicate_visual_repair_target')
        if not board.get('shots'):
            raise ValueError('batch_visual_repairs_require_independent_shots')
        requested={resolve_shots(plan,shot_id=row['shot_id'])[0] for row in repairs}
        targets=[row['shot_id'] for row in board['shots'] if row['shot_id'] in requested]
        physical=None
    elif visual and not (segment_id or shot_id):
        raise ValueError('visual_return_requires_segment_or_shot')
    elif board.get('shots'):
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
            'work_list':work_list(plan,action,targets,shot_id=physical or '',new_revision=True,read_only=True,repairs=repairs)}


def validate_decision(plan,state,answer):
    """Pure admission checks happen before supplying a LangGraph resume value."""
    checkpoint=answer.get('checkpoint') or state.get('checkpoint')
    decision=answer.get('decision')
    if answer.get('_automatic') and not automatic_checkpoint(checkpoint):
        raise ValueError('automatic_checkpoint_not_allowed')
    if checkpoint not in CHECKPOINTS:raise ValueError('checkpoint_required')
    if decision in {'approve','approved'}:
        if checkpoint=='facts':raise ValueError('facts_is_internal_not_human_checkpoint')
        if state['status']!='waiting_for_human' or checkpoint!=state.get('checkpoint'):
            raise ValueError('checkpoint_not_waiting')
        actual=checkpoint_binding(plan,checkpoint,state.get('targets') or None,state)
        if state.get('binding')!=actual or answer.get('binding') not in (None,actual):
            raise ValueError('checkpoint_artifacts_changed')
        if checkpoint == 'narrative':
            from .context_assembly import narrative_decision
            narrative_decision(plan, _read(plan, 'narrative.options'), route_id=answer.get('route_id'),
                route=answer.get('route'), content_selection=answer.get('content_selection'))
        if checkpoint=='audio':
            from .production_quality import require_audio_timing
            require_audio_timing(plan,_read(plan,'narration.script'))
            checks=answer.get('listening_checks') or {}
            if checks.get('whole_recording') is not True and not all(checks.get(k) is True for k in LISTENING_CHECKS):
                raise ValueError('audio_listening_confirmation_required:whole_recording')
        if checkpoint=='script':
            manuscript_status(plan,require_current=True)
            from .production_quality import require_preproduction
            require_preproduction(_read(plan,'narration.script'),plan)
        if checkpoint=='storyboard' and not state.get('samples_verified') and not answer.get('_automatic'):
            raise ValueError('representative_samples_required')
        if checkpoint in {'storyboard', 'batch'} and state.get('targets'):
            board = _read(plan, 'storyboard.master')
            if board.get('shots'):
                from .production_assets import shot_view
                durations = {row['segment_id']: row['duration_seconds'] for row in shot_view(plan, board['shots'])}
                for entry in _read(plan, 'review.evidence').get('render_evidence', []):
                    sid = entry.get('segment_id')
                    actual = entry.get('metadata', {}).get('visual_quality', {}).get('duration_seconds')
                    if sid in state['targets'] and sid in durations and actual is not None:
                        if type(actual) not in (int, float) or not math.isfinite(actual) or actual <= 0 or abs(actual-durations[sid]) > 1:
                            raise ValueError(f'shot_duration_mismatch:{sid}:{actual}:{durations[sid]}:请在画面阶段修正时长后继续')
        if checkpoint=='final':
            from .review_workflow import require_current_review_draft
            require_current_review_draft(plan,state.get('session_id','manual-session'))
    elif decision=='return':
        if not answer.get('reason','').strip() and not (answer.get('repairs') and
                all(isinstance(r,dict) and r.get('kind')=='title_only' for r in answer['repairs'])):
            raise ValueError('return_feedback_required')
        rework_preview(plan,checkpoint,answer.get('segment_id'),answer.get('shot_id'),answer.get('repairs'))
        active={'repair':'batch','samples':'storyboard','delivery':'final'}.get(state['action'],state['action'])
        available={state.get('checkpoint'),active,*(a['checkpoint'] for a in state.get('approvals',[]))}
        if state.get('facts_binding'):available.add('facts')
        if checkpoint not in available:raise ValueError('checkpoint_not_available:'+checkpoint)
        if answer.get('script_import'):
            if checkpoint!='script':raise ValueError('script_import_checkpoint_required')
            imported=_load_script_import(plan,answer['script_import'])
            from .production_quality import fingerprint,script_content
            script=script_for_editing(plan,state)
            if imported['base_sha256']!=fingerprint(script_content(script['script_outline'],script['narrative_contract'])):
                raise ValueError('script_import_base_changed:请重新打开当前讲稿后再导入')
    else:raise ValueError('unsupported_checkpoint_decision')


def _apply_decision(plan, state: dict, session_id: str, *, decision: str, checkpoint: str | None = None,
           reason: str = '', segment_id: str | None = None, shot_id: str | None = None,
           binding: str | None = None, timing_only: bool = False, listening_checks: dict | None = None,
           script_import: dict | None = None, route_id: str | None = None,
           route: dict | None = None, content_selection: list | None = None,
           repairs: list[dict] | None = None, _automatic: bool = False) -> dict:
    current = state.get('checkpoint')
    checkpoint = checkpoint or current
    if checkpoint not in CHECKPOINTS:
        raise ValueError('checkpoint_required')
    if _automatic and decision in {'approve','approved'} and not automatic_checkpoint(checkpoint):
        raise ValueError('automatic_checkpoint_not_allowed')
    if decision in {'approve','approved'}:
        if checkpoint=='facts':
            raise ValueError('facts_is_internal_not_human_checkpoint')
        if state['status'] != 'waiting_for_human' or checkpoint != current:
            raise ValueError('checkpoint_not_waiting')
        actual = checkpoint_binding(plan,checkpoint,state.get('targets') or None)
        if state['binding'] != actual or (binding and binding != actual):
            raise ValueError('checkpoint_artifacts_changed')
        if checkpoint == 'narrative':
            from .context_assembly import narrative_decision
            from .production_assets import version
            selected = narrative_decision(plan, _read(plan, 'narrative.options'), route_id=route_id,
                route=route, content_selection=content_selection)
            state.setdefault('versions', {})['narrative'] = version(plan, 'narrative', selected)
            state['rewrite_script'] = True
            state['reaudit_script'] = False
            state.pop('script_draft', None)
        if checkpoint == 'audio':
            from .production_quality import require_audio_timing
            require_audio_timing(plan,_read(plan,'narration.script'))
            if (listening_checks or {}).get('whole_recording') is not True and any((listening_checks or {}).get(key) is not True for key in LISTENING_CHECKS):
                raise ValueError('audio_listening_confirmation_required:whole_recording')
        if checkpoint=='script':
            from .production_quality import require_preproduction
            require_preproduction(_read(plan,'narration.script'),plan)
        if checkpoint=='storyboard' and not state.get('samples_verified') and not _automatic:
            raise ValueError('representative_samples_required')
        if checkpoint == 'facts':
            load_execution_task_snapshot(plan)
            for task_id, owner in [('explore.references','explorer'),('summarize.research','lead')]:
                if next(t for t in plan.execution_tasks if t.id==task_id).status!=TaskStatus.COMPLETED:
                    complete_task(plan,session_id,task_id,owner)
        state['approvals'].append({'checkpoint':checkpoint,'binding':actual,'targets':state.get('targets',[]),
                                  'session_id':session_id,
            'authority':'automated_checks' if _automatic else 'human',
            **({'validated_at':now()} if _automatic else {'approved_at':now()}),
            'version_refs':{key:ref for key,ref in state.get('versions',{}).items()
                if key in ({'narrative'} if checkpoint=='narrative' else {'script'} if checkpoint=='script' else {'script','spoken','audio'} if checkpoint=='audio'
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
            if feedback.get('resolved'):
                continue
            if (feedback['checkpoint']==checkpoint
                or (checkpoint=='batch' and feedback.get('segment_id') in state.get('targets',[]))):
                if checkpoint=='batch' and feedback['checkpoint']=='batch':
                    requested = feedback.get('shot_targets')
                    if requested is None and feedback.get('path'):
                        path = Path(feedback['path']).resolve()
                        root = Path(plan.runtime_layout.session_context_root).resolve()
                        if not path.is_relative_to(root) or hashlib.sha256(path.read_bytes()).hexdigest()!=feedback['sha256']:
                            raise ValueError('feedback_reference_changed')
                        requested = json.loads(path.read_text(encoding='utf-8')).get('shot_targets')
                    if requested:
                        finished = set(feedback.get('resolved_shot_targets',[])) | set(state.get('targets',[]))
                        feedback['resolved_shot_targets'] = [sid for sid in requested if sid in finished]
                        feedback['resolved'] = len(feedback['resolved_shot_targets'])==len(requested)
                        continue
                feedback['resolved']=True
        state.update(status='ready',action=state['next_action'],active_work=None,shot_id=None)
        if checkpoint in {'batch','storyboard'}:
            load_execution_task_snapshot(plan)
            sync_routes(plan)
            state['batch_size'] = worker_limit('MANIMIND_BATCH_SIZE')
            pending = _pending_segments(plan)
            targets = next_dispatch_targets(plan,state)
            state['targets'] = targets
            state['action'] = 'batch' if targets else 'captions'
        if checkpoint == 'final':
            from .review_workflow import _record_final_approval
            _record_final_approval(plan,state.get('session_id',session_id),reason=reason)
            state.update(status='ready',action='delivery')
    elif decision == 'return':
        if not reason.strip() and repairs and all(isinstance(r,dict) and r.get('kind')=='title_only' for r in repairs):
            reason='更新明确指定的标题'
        if not reason.strip():
            raise ValueError('return_feedback_required')
        scope=rework_preview(plan,checkpoint,segment_id,shot_id,repairs)
        targets=scope['segment_targets']
        active = {'repair':'batch','samples':'storyboard','delivery':'final'}.get(state['action'],state['action'])
        available = {current, active, *(a['checkpoint'] for a in state['approvals'])}
        if state.get('facts_binding'):available.add('facts')
        if checkpoint not in available:
            raise ValueError('checkpoint_not_available:'+checkpoint)
        title_edits = {r['shot_id']: r['changes']['title'] for r in repairs or [] if r.get('kind')=='title_only'}
        if title_edits:
            board = _read(plan, 'storyboard.master')
            for key in ('shots', 'swiss_shots', 'storyboard_outline'):
                for row in board.get(key, []):
                    identity = row.get('shot_id', row.get('segment_id'))
                    if identity in title_edits:
                        row['title'] = title_edits[identity]
            _write(plan, 'storyboard.master', board)
            sync_routes(plan)
        if checkpoint=='audio' and timing_only:
            state['alignment_requested']=True
            return state
        target = shot_id or segment_id or checkpoint
        state['revisions'][target] = state['revisions'].get(target,0)+1
        from .bootstrap import sanitize_identifier
        for old in state['feedback']:
            upstream=checkpoint in {'facts','narrative','script','audio','storyboard'} and CHECKPOINTS.index(old['checkpoint'])>=CHECKPOINTS.index(checkpoint)
            if upstream or old.get('target')==target:
                old.update(resolved=True,resolution='superseded')
        folder=Path(plan.runtime_layout.session_context_root)/sanitize_identifier(session_id)/'review-returns'
        record={'decision':'return','reason':reason,'segment_id':segment_id,'shot_id':shot_id,
                'shot_targets':targets if checkpoint in {'batch','final'} else [],
                'checkpoint':checkpoint,'target':target,'at':now(),
                **({'authority':'independent_review'} if _automatic else {}),
                'target_roles':['planner','coordinator','reviewer','html_worker','manim_worker','svg_worker']}
        if repairs is not None:
            record['repairs'] = repairs
        path=folder/f'feedback-{len(state["feedback"]):04d}-{digest(record)[:12]}.json'
        _write_json(path,record);_write_json(folder/'latest.json',record)
        state['feedback'].append({'checkpoint':checkpoint,'target':target,'segment_id':segment_id,
                                  'path':str(path),'sha256':hashlib.sha256(path.read_bytes()).hexdigest(),
                                  **({'shot_targets':targets} if checkpoint in {'batch','final'} else {}),
                                  **({'authority':'independent_review'} if _automatic else {}),
                                  'resolved':False,'at':record['at']})
        action = checkpoint if checkpoint in {'facts','narrative','script','audio','storyboard'} else 'repair'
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
        elif action in {'facts','narrative','script'}:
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
        if action in {'facts','narrative','script','audio','storyboard'}:
            state.get('versions',{}).pop('storyboard',None)
        if action == 'script':
            # A revision request is explicit; the approved old prose must
            # not be silently returned as a completed new script.
            state['rewrite_script'] = True
        if action in {'facts','narrative'}:
            state.get('versions', {}).pop('narrative', None)
        if action in {'facts','narrative','script'}:
            state.pop('script_import',None)
        if script_import:
            state.update(script_import=script_import,rewrite_script=False,reaudit_script=False,redo_audio=True)
            state.pop('script_draft',None)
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
    decision = kwargs.pop('decision',None)
    if decision not in {'approve','approved','return'}:
        raise ValueError('unsupported_checkpoint_decision')
    current = status(plan)
    return command(plan,action='approve' if decision=='approved' else decision,
        checkpoint_id=current['checkpoint_id'],target_version=current['target_version'],
        session_id=session_id,**kwargs)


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
    """Check one command protocol; cancellation signals an active writer first."""
    from . import production_graph as graph
    if '_automatic' in payload:
        raise ValueError('automatic_decision_is_internal')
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
        if action=='use_script':
            from . import humanizer
            from .bootstrap import sanitize_identifier
            from .production_quality import fingerprint,script_content,validate_script
            from .stages.plan import adopt_human_script
            if state['status']=='running' or current.get('pending_requests'):
                raise ValueError('human_manuscript_requires_stopped_project')
            source=Path(payload['path']).resolve()
            raw=source.read_bytes()
            if hashlib.sha256(raw).hexdigest()!=payload.get('sha256'):
                raise ValueError('human_manuscript_source_changed:请保存后重新选择讲稿文件')
            text=raw.decode('utf-8-sig')
            narrative={'central_question':plan.source_bundle.creative_brief.get('central_question') or plan.title,
                'throughline':'以用户讲稿原文的段落顺序为准','ending_answer':'以用户讲稿原文结尾为准'}
            script={'project_id':plan.project_id,'task_id':'plan.storyboard',
                'output_key':f'{plan.project_id}.narration.script','full_narration':text,
                'narrative_contract':narrative,'script_outline':humanizer.text_outline(text,narrative),
                'writing_version':3,'human_edited':True,'editable_path':str(source),'focus_coverage':[]}
            if validate_script(script['script_outline'],narrative):
                raise ValueError('human_manuscript_contract_invalid')
            record={'writer':'human via use_script','consumer_roles':['production_control'],
                'scope':'short_term','lifecycle':'exact human manuscript submission; retained as version provenance',
                'invalidation':'new submission or changed manuscript base','source_path':str(source),
                'source_sha256':payload['sha256'],
                'base_sha256':fingerprint(script_content(script['script_outline'],narrative)),'script':script}
            path=Path(plan.runtime_layout.session_context_root)/sanitize_identifier(session_id)/'script-imports'/f'{digest(record)}.json'
            _write_json(path,record)
            reference={'path':str(path),'sha256':hashlib.sha256(path.read_bytes()).hexdigest()}
            state=graph.migrate(plan)
            adopt_human_script(plan,reference)
            for task in plan.execution_tasks:
                if task.stage in {PipelineStage.PLAN,PipelineStage.DISPATCH,PipelineStage.REVIEW,
                                  PipelineStage.POST_PRODUCE,PipelineStage.PACKAGE} and task.id!='plan.research_brief':
                    task.status=TaskStatus.PENDING
            for key in ('script_import','script_draft','checkpoint','binding','error_ref','error_message','failure'):
                state.pop(key,None)
            state.update(session_id=session_id,source_manifest=source_manifest,action='script',
                approvals=[],versions={},active_work=None,rewrite_script=False,reaudit_script=False,redo_audio=True,
                completed_batches=[],media_versions={},current_shots={},preview={},delivery={},agent_work_refs={},
                task_results=[task.to_dict() for task in plan.execution_tasks])
            wait_for_review(plan,state,'script','audio')
            graph.update(plan,state)
            persist_plan_snapshot(plan=plan,session_id=session_id,source_manifest=source_manifest)
            return status(plan)
        if action == 'continue':
            require_creative_brief(plan, state)
        if action=='return':
            # Reject invalid rework before migration can create a checkpoint.
            validate_decision(plan,state,{'decision':action,**payload})
        if action not in available:
            if action=='approve':
                validate_decision(plan,state,{'decision':action,**payload})
            raise ValueError('production_action_not_available:'+action)
        if action=='import_script':
            from copy import deepcopy
            from . import humanizer
            from .production_quality import fingerprint,script_content,validate_script
            from .bootstrap import sanitize_identifier
            script=deepcopy(script_for_editing(plan,state))
            base=fingerprint(script_content(script['script_outline'],script['narrative_contract']))
            if payload.get('base_sha256')!=base:
                raise ValueError('script_import_base_changed:请重新打开当前讲稿后再导入')
            text=payload.get('text')
            if not isinstance(text,str) or not text.strip():
                raise ValueError('script_import_empty:讲稿正文不能为空')
            if text==script['full_narration'] and script.get('production_quality',{}).get('human_authority'):
                raise ValueError('script_import_unchanged:正文未修改，无需导入')
            script.update(project_id=plan.project_id,task_id='plan.storyboard',output_key=f'{plan.project_id}.narration.script',
                full_narration=text,writing_version=3,production_quality={},focus_coverage=[],
                script_outline=humanizer.text_outline(text,script['narrative_contract'],
                    segment_ids=[r['segment_id'] for r in script['script_outline']]),
                human_edited=True)
            script.pop('llm_generation',None)
            if validate_script(script['script_outline'],script['narrative_contract']):
                raise ValueError('script_import_contract_invalid')
            record={'writer':'human via import_script','consumer_roles':['production_control'],
                'scope':'short_term','lifecycle':'exact human manuscript submission; retained as version provenance',
                'invalidation':'new submission or changed manuscript base',
                'base_sha256':base,'script':script}
            path=Path(plan.runtime_layout.session_context_root)/sanitize_identifier(session_id)/'script-imports'/f'{digest(record)}.json'
            _write_json(path,record)
            answer={'decision':'return','checkpoint':'script','reason':'用户亲自定稿，正文以用户版本为准，不交模型否决或改写。',
                'script_import':{'path':str(path),'sha256':hashlib.sha256(path.read_bytes()).hexdigest()}}
            validate_decision(plan,state,answer)
        state=graph.migrate(plan)
        if action=='continue':
            if state.get('status') in {'blocked','cancelled'} and state.get('action') in {'batch','samples','repair'}:
                state['shot_retry_authorization'] = digest(['explicit_continue',now(),session_id])
                graph.update(plan,state)
            if payload.get('script_draft'):
                state['script_draft']=payload['script_draft']
                graph.update(plan,state)
            if (state.get('checkpoint')=='storyboard' and not state.get('samples_verified')
                    and (state['status']=='waiting_for_human'
                         or state['status']=='blocked' and state.get('action')=='samples')):
                # Old accepted drafts must pass today's checks before rendering.
                # Replan invalid drafts through the normal graph and harness.
                replan=current['work_list']['action']=='storyboard'
                state.update(status='ready',action='storyboard' if replan else 'samples',
                             targets=[] if replan else _sample_targets(plan),samples_verified=False)
                graph.update(plan,state)
            elif state['status']=='waiting_for_human' and automatic_checkpoint(state.get('checkpoint')):
                graph.decide(plan, {'session_id':session_id, 'decision':'approve', '_automatic':True})
            (Path(plan.runtime_layout.project_context_dir)/'stop-requested').unlink(missing_ok=True)
            graph.advance(plan,session_id,source_manifest)
        elif action in {'approve','return'}:
            graph.decide(plan,{'session_id':session_id,'decision':action,**payload})
        elif action=='import_script':
            graph.decide(plan,{'session_id':session_id,**answer})
        elif action=='update_transitions':
            from .post_produce import transition_plan
            from .production_assets import version
            if not isinstance(payload.get('transitions'),list):
                raise ValueError('transition_list_required')
            record=transition_plan(plan,payload.get('transitions'),authority='human via update_transitions')
            _write(plan,'visual.transitions',record)
            state.setdefault('versions',{})['transitions']=version(plan,'transitions',record)
            state['approvals']=[row for row in state['approvals'] if row['checkpoint']!='final']
            for row in state.get('task_results',[]):
                if row['id'] in {'review.outputs','post_produce.outputs','package.delivery'}:
                    row['status']='pending'
            state.get('versions',{}).pop('preview',None)
            state['preview']={}
            if state['action'] in {'final','delivery'}:
                state.update(status='ready',action='final',active_work=None)
            graph.update(plan,state)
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
                    from .stages.audio import analyze_complete_audio as _analyze_complete_audio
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
            'unresolved_sends':ledger_summary(Path(plan.runtime_layout.project_context_dir),read_only=True).get('unresolved_sends',0)}


def pending_script(plan, current):
    """Read the last candidate and matching audit; never create an approval."""
    from .bootstrap import sanitize_identifier
    from .contract_store import normalize_storyboard_outline as _normalize_storyboard_outline
    from .production_quality import fingerprint, script_content, preserve_formula_math
    folder = Path(plan.runtime_layout.session_context_root)/sanitize_identifier(current.get('session_id','manual-session'))/'script-preparation'
    records = []
    for path in folder.glob('*.json'):
        try:
            record = json.loads(path.read_text(encoding='utf-8'))
            recorded_at = record.get('recorded_at_ns')
            if type(recorded_at) is not int or recorded_at < 0:
                recorded_at = path.stat().st_mtime_ns
            records.append((recorded_at, record))
        except (ValueError,OSError):
            continue
    records = [record for _, record in sorted(records, key=lambda row:row[0], reverse=True)]
    if current.get('script_import'):
        try:
            draft=_load_script_import(plan,current['script_import'])['script']
            identity=fingerprint(script_content(draft['script_outline'],draft['narrative_contract']))
            audit=next((r['response'] for r in records if r.get('recipe')=='script-preflight'
                        and r.get('response',{}).get('candidate_sha256')==identity),{})
            return draft,audit
        except (OSError,ValueError,KeyError):
            return {},{}
    for index,record in enumerate(records):
        if record.get('recipe') not in {'continuous-script','coordinator-storyboard','script-repair','humanizer-editorial'}:
            continue
        draft = record.get('response',{})
        formula_error = None
        try:
            if isinstance(draft.get('full_narration'),str) and (record.get('writing_version')==3 or not draft.get('script_outline')):
                from .humanizer import text_outline
                from .ingest import extract_formulas as _extract_formulas
                rows = text_outline(draft['full_narration'],draft['narrative_contract'],
                    _extract_formulas(draft['full_narration']),[s.id for s in plan.segments])
            else:
                rows = _normalize_storyboard_outline(plan,draft.get('script_outline'))
            if record['recipe']=='humanizer-editorial' and record.get('writing_version')!=3 and draft.get('script_outline'):
                previous=next((r['response'] for r in records[index+1:]
                               if r.get('recipe') in {'script-repair','coordinator-storyboard'}),None)
                if previous:
                    try:
                        preserve_formula_math(_normalize_storyboard_outline(plan,previous.get('script_outline')),rows)
                    except ValueError as exc:
                        formula_error = str(exc)
            identity = fingerprint(script_content(rows,draft['narrative_contract']))
        except (ValueError,KeyError,TypeError):
            continue
        audit = next((r['response'] for r in records if r.get('recipe')=='script-preflight'
                      and r.get('response',{}).get('candidate_sha256')==identity), {})
        if formula_error:
            audit={'summary':'本地公式保护检查未通过，尚未进入最终模型审核。',
                   'evidence_checks':[{'name':'protected_formulas','status':'block','evidence':formula_error}]}
        return {**draft,'script_outline':rows}, audit
    return {}, {}


def script_for_editing(plan, state):
    if state.get('script_import'):
        try:
            return _load_script_import(plan,state['script_import'])['script']
        except (OSError,ValueError,KeyError):
            # Reading status must stay possible so a damaged submission can
            # be replaced. The production node still rejects its strict SHA.
            return _read(plan,'narration.script')
    if state.get('action')=='script':
        draft,_=pending_script(plan,state)
        if draft.get('full_narration'):
            return {**_read(plan,'narration.script'),**draft}
    return _read(plan,'narration.script')


def _load_script_import(plan, reference):
    path=Path(reference['path']).resolve()
    sessions=Path(plan.runtime_layout.session_context_root).resolve()
    if not path.is_relative_to(sessions) or not path.is_file():
        raise ValueError('script_import_missing_or_outside_sessions')
    data=path.read_bytes()
    if hashlib.sha256(data).hexdigest()!=reference['sha256']:
        raise ValueError('script_import_changed:提交后的讲稿快照已改变，请重新导入')
    return json.loads(data)


def _retire_visual_review_feedback(plan, state):
    """Retire legacy AI vetoes without cancelling an explicit user repair request."""
    automatic = [row for row in state.get('feedback', [])
                 if not row.get('resolved') and row.get('authority') == 'independent_review']
    if not automatic:
        return
    targets = {row.get('segment_id') or row.get('target') for row in automatic}
    for row in automatic:
        row.update(resolved=True, resolution='automatic_visual_review_removed')
    state.pop('visual_repair_attempts', None)
    if (state.get('action') not in {'repair','final'}
            or any(not row.get('resolved') for row in state.get('feedback', []))):
        return
    from .production_quality import require_media_quality
    from .artifact_store import output_path_for_key
    from .production_assets import capture_versions
    import shutil
    evidence = _read(plan, 'review.evidence')
    output = Path(plan.runtime_layout.output_dir).resolve()
    versions = Path(plan.runtime_layout.project_context_dir)/'versions/media'
    for entry in evidence.get('render_evidence', []):
        sid = entry.get('segment_id')
        if sid not in targets:
            continue
        try:
            require_media_quality([entry])
        except (ValueError, OSError, RuntimeError, KeyError):
            restored = False
            for candidate in sorted(versions.glob('*.json'), key=lambda p:p.stat().st_mtime, reverse=True):
                prior = json.loads(candidate.read_text(encoding='utf-8'))
                if prior.get('shot_id') != sid or not prior.get('files'):
                    continue
                files = prior['files']
                current_videos = {str(Path(name).resolve()) for name in entry.get('artifact_files', [])
                                  if str(name).endswith('.mp4')}
                if not current_videos.intersection(str(Path(name).resolve()) for name in files):
                    continue
                if any(not Path(name).resolve().is_relative_to(output)
                       or not Path(item['path']).resolve().is_relative_to(output/'versions/media')
                       or not Path(item['path']).is_file()
                       or hashlib.sha256(Path(item['path']).read_bytes()).hexdigest() != item['sha256']
                       for name,item in files.items()):
                    continue
                for name, item in files.items():
                    destination = Path(name)
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(item['path'], destination)
                previous = {**entry, 'metadata':prior['evidence'], 'artifact_files':list(files)}
                try:
                    require_media_quality([previous])
                except (ValueError, OSError, RuntimeError, KeyError):
                    continue
                entry.update(previous)
                restored = True
                break
            if not restored:
                raise ValueError('valid_existing_media_required:'+str(sid))
        for task in plan.execution_tasks:
            if task.id == entry.get('task_id'):
                task.status = TaskStatus.COMPLETED
                task.blocked_reason = None
    _write_json(output_path_for_key(plan,state.get('session_id','manual-session'),
                f'{plan.project_id}.review.evidence'), evidence)
    state['task_results'] = [task.to_dict() for task in plan.execution_tasks]
    capture_versions(plan, state)
    # The removed AI return invalidated these previously finished batches.
    # Restore only a freshly checked technical scope, never a human/AI verdict.
    covered = {sid for approval in state.get('approvals', [])
               if approval.get('checkpoint') in {'storyboard','batch'}
               for sid in approval.get('targets', []) if sid not in approval.get('revoked_samples', [])}
    for sid in sorted(targets-covered):
        state.setdefault('approvals', []).append({
            'checkpoint':'batch', 'targets':[sid],
            'binding':checkpoint_binding(plan,'batch',[sid],state),
            'session_id':state.get('session_id','manual-session'),
            'authority':'automated_checks', 'validated_at':now(),
            'reason':'automatic_visual_review_removed; existing media integrity revalidated'})
    state.update(action='captions', targets=[], active_work=None, failure=None,
                 error=None, error_message=None, error_type=None)
