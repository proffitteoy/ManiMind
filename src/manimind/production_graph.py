"""Project-owned LangGraph checkpoints; JSON files are compatibility views only.

The graph is the sole production-state writer. Its JSON-only state references
project versions and session evidence; request accounting remains independent.
"""
from __future__ import annotations

from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
import sqlite3
from typing import TypedDict

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from langsmith import tracing_context


class ProductionState(TypedDict):
    control: dict


ACTIONS = ('facts', 'narrative', 'script', 'audio', 'storyboard', 'samples', 'batch', 'repair', 'captions', 'final', 'delivery')


def database_path(plan) -> Path:
    return Path(plan.runtime_layout.project_context_dir) / 'production-state.sqlite3'


def execute_stage(plan, state):
    """Run current business directly; control owns only admission and commits."""
    from . import production_control as control, role_executor, ingest
    from .artifact_store import read_project_output
    from .context_assembly import PromptSectionCache
    from .models import TaskStatus
    from .stages import audio, summarize, plan as planning, storyboard, dispatch, review, package
    from .task_board import complete_task
    from .execution_control import progress_event, progress_operation, digest

    session_id = state['session_id']
    source_manifest = state.get('source_manifest', 'graph')
    control.begin_stage(plan, state)
    action = state['action']
    cfg = None
    def config():
        nonlocal cfg
        if cfg is None:
            cfg = role_executor.load_llm_runtime_config()
        return cfg
    if action == 'facts':
        if next(t for t in plan.execution_tasks if t.id=='ingest.sources').status != TaskStatus.COMPLETED:
            ingest.run_ingest_stage(plan=plan, session_id=session_id)
        if (not all(read_project_output(plan,key) for key in ('research.summary','glossary','formula.catalog'))
                or not (Path(plan.runtime_layout.project_context_dir)/'humanizer-evidence.json').is_file()
                or state.get('rebuild_facts')):
            summarize.run_summarize_stage(plan=plan,session_id=session_id,cfg=config(),
                prompt_cache=PromptSectionCache(),call_role=role_executor.call_json_role)
        state['rebuild_facts'] = False
        state['facts_binding'] = control.checkpoint_binding(plan,'facts')
        from .execution_control import progress_event, PART_LABELS
        progress_event('phase','phase',PART_LABELS['facts'],state='completed',action='facts')
        action = 'narrative' if plan.source_bundle.creative_brief else 'script'
        state['action'] = action
        plan.production_context.update(state)
        from .execution_control import progress_event, PART_LABELS
        progress_event('phase','phase',PART_LABELS[action],state='started',action=action)
    if action == 'narrative':
        planning.run_narrative_stage(plan=plan, session_id=session_id, cfg=config(), prompt_cache=PromptSectionCache())
        return control.wait_for_review(plan, state, 'narrative', 'script')
    if action == 'script':
        if state.get('script_import'):
            with progress_operation('script.import', '导入人工讲稿与本地校验', object_id='narration.script', object_label='完整讲稿'):
                planning.adopt_human_script(plan,state['script_import'])
            state.pop('script_import')
            state['reaudit_script']=False
        elif (read_project_output(plan,'narration.script').get('production_quality',{}).get('human_authority')
                and not state.get('rewrite_script')):
            from .production_quality import require_preproduction
            require_preproduction(read_project_output(plan,'narration.script'),plan)
            state['reaudit_script']=False
        elif state.get('reaudit_script'):
            planning.reaudit_preserved_script(plan,session_id,config())
            state['reaudit_script'] = False
        elif state.get('rewrite_script') or not planning.has_current_script(plan):
            planning.run_script_stage(plan=plan,session_id=session_id,cfg=config(),prompt_cache=PromptSectionCache(),
                                      script_draft=state.get('script_draft'))
        state['rewrite_script'] = False
        if (not read_project_output(plan,'narration.script').get('production_quality',{}).get('human_authority')
                and next(t for t in plan.execution_tasks if t.id=='plan.research_brief').status != TaskStatus.COMPLETED):
            complete_task(plan,session_id,'plan.research_brief','planner')
        progress_event('artifact', 'script.ready', '当前讲稿已就绪，等待用户确认', state='completed', ready=True,
            object_id='narration.script', object_label='完整讲稿', version=digest(read_project_output(plan,'narration.script')))
        return control.wait_for_review(plan,state,'script','audio')
    if action == 'audio':
        audio.run_audio_action(plan,state)
        from .production_assets import capture_versions
        capture_versions(plan,state)
        if any(a['checkpoint']=='audio' and a['binding']==control.checkpoint_binding(plan,'audio',control=state)
               for a in state['approvals']):
            state.update(status='ready',action='storyboard',targets=[],active_work=None)
            return
        return control.wait_for_review(plan,state,'audio','storyboard')
    if action == 'storyboard':
        cfg = config()
        script = read_project_output(plan,'narration.script')
        previous = read_project_output(plan,'storyboard.master')
        with progress_operation('storyboard.plan', '规划镜头与核对原文、录音绑定', object_id='storyboard.master', object_label='实测镜头规划'):
            master = storyboard.build_storyboard(plan=plan,session_id=session_id,cfg=cfg,
                script=script,previous=previous,call_role=role_executor.call_json_role)
            control.commit_storyboard(plan,session_id,master,previous,source_manifest)
        progress_event('artifact', 'storyboard.ready', '镜头规划已提交', state='completed', ready=True,
            object_id='storyboard.master', object_label='实测镜头规划', version=digest(master))
        task = next(t for t in plan.execution_tasks if t.id=='plan.storyboard')
        if script.get('production_quality',{}).get('human_authority'):
            task.blocked_by=[]  # User text replaces the AI research/writing dependency.
        if task.status != TaskStatus.COMPLETED:
            complete_task(plan,session_id,'plan.storyboard','coordinator')
        return control.wait_for_review(plan,state,'storyboard','batch')
    if action in {'batch','samples','repair'}:
        targets, pending = control.prepare_dispatch(plan,state)
        dispatch.run_dispatch_batch(plan=plan,session_id=session_id,action=action,pending=pending,
            shot_id=state.get('shot_id'),call_role=role_executor.call_json_role)
        from .post_produce import export_batch_preview
        preview_targets = control.batch_preview_targets(plan,action,targets)
        state['preview'] = ({'segments':preview_targets} if control.review_mode()=='essential'
                            else export_batch_preview(plan,session_id,preview_targets))
        state['preview']['producer_action'] = action
        state['preview']['input_binding'] = control.checkpoint_binding(plan, 'batch', preview_targets, state)
        if action=='samples': state['samples_verified'] = True
        return control.wait_for_review(plan,state,'storyboard' if action=='samples' else 'batch','batch',targets)
    if action == 'captions':
        from .caption_track import render_caption_track
        render_caption_track(plan,session_id)
        state.update(status='ready',action='final',active_work=None)
        return
    if action == 'final':
        control.revalidate_batch_coverage(plan,state)
        # Historical queued final nodes still prepare the caption part.
        from .caption_track import render_caption_track
        render_caption_track(plan,session_id)
        review.run_review_stage(plan=plan,session_id=session_id,cfg=None,prompt_cache=PromptSectionCache())
        from .post_produce import export_review_video
        state['preview'] = export_review_video(plan,session_id)
        state['preview']['producer_action'] = 'final'
        state['preview']['input_binding'] = control.checkpoint_binding(plan, 'final', control=state)
        return control.wait_for_review(plan,state,'final','delivery')
    if action == 'delivery':
        control.revalidate_batch_coverage(plan,state)
        state['delivery'] = package.run_delivery_stage(plan,session_id)
        state.update(status='complete',action='delivery',active_work=None)
        return
    raise ValueError('unknown_production_action:'+action)


@contextmanager
def graph_for(plan, *, readonly=False, errors=None):
    from . import production_control as control

    path = database_path(plan)
    if readonly:
        connection = sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True,
                                     check_same_thread=False)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(path, check_same_thread=False)
    saver = SqliteSaver(connection, serde=JsonPlusSerializer(pickle_fallback=False))
    # Existing databases have already been set up by the first checkpoint.
    # A status query must not create a database or change the journal mode.
    if readonly:
        saver.is_setup = True
    builder = StateGraph(ProductionState)

    def prepare(value):
        state = deepcopy(value['control'])
        state.update(status='running', error=None, failure=None, error_ref=None, error_type=None, error_message=None)
        plan.production_context = state
        try:
            control.sync_routes(plan)
            restore_tasks(plan, state, recover=True)
            control._retire_visual_review_feedback(plan, state)
            state['active_work'] = control.work_list(plan, state['action'], state.get('targets'))
            control.prepare_agent_work_refs(plan, state)
        except Exception as exc:
            if errors is not None:errors.append(exc)
            control._record_failure(plan,state,exc)
        finally:
            plan.production_context = None
        return {'control': state}

    def execute(value):
        state = deepcopy(value['control'])
        plan.production_context = state
        from .execution_control import progress_event, progress_scope, PART_LABELS
        action = state['action']
        with progress_scope(event_path=str(Path(plan.runtime_layout.project_context_dir)/'progress-events.jsonl')):
            progress_event('phase','phase',PART_LABELS[action],state='started',action=action)
            try:
                control.sync_routes(plan)
                restore_tasks(plan, state, recover=True)
                execute_stage(plan, state)
                completed_action = state.get('checkpoint') if state.get('status')=='waiting_for_human' else action
                progress_event('phase','phase',PART_LABELS.get(completed_action,PART_LABELS[action]),state='completed',action=completed_action)
                if state['status']=='complete':
                    from .production_assets import capture_versions
                    capture_versions(plan,state)
            except Exception as exc:
                failed_action=state.get('action',action)
                progress_event('phase','phase',PART_LABELS[failed_action],state='failed',action=failed_action,detail=str(exc)[:600])
                # interrupt() is confined to the separate human node, never caught here.
                if errors is not None:errors.append(exc)
                control._record_failure(plan, state, exc)
            finally:
                state['task_results'] = [t.to_dict() for t in plan.execution_tasks]
                plan.production_context = None
        return {'control': state}

    def human(value):
        state = deepcopy(value['control'])
        answer = interrupt({'checkpoint': state['checkpoint'], 'binding': state['binding'],
                            'targets': state.get('targets', []), 'preview': state.get('preview', {}),
                            'warnings': state.get('warnings', [])})
        plan.production_context = state
        try:
            if answer.get('decision')!='return':control.sync_routes(plan)
            restore_tasks(plan, state)
            control._apply_decision(plan, state, **answer)
        finally:
            state['task_results'] = [t.to_dict() for t in plan.execution_tasks]
            plan.production_context = None
        return {'control': state}

    builder.add_node('prepare', prepare)
    for action in ACTIONS:
        builder.add_node(action, execute)
        builder.add_conditional_edges(action, lambda value:
            'human' if value['control']['status'] == 'waiting_for_human' else
            'prepare' if value['control']['status'] == 'ready' else END,
            {'human': 'human', 'prepare': 'prepare', END: END})
    builder.add_node('human', human)
    builder.add_edge(START, 'prepare')
    builder.add_conditional_edges('prepare', lambda value:
        END if value['control']['status']=='blocked' else value['control']['action'],
        {**{action: action for action in ACTIONS}, END:END})
    builder.add_edge('human', END)
    graph = builder.compile(checkpointer=saver)
    try:
        with tracing_context(enabled=False):
            yield graph, {'configurable': {'thread_id': plan.project_id}, 'recursion_limit': 100}
    finally:
        connection.close()


def snapshot(plan):
    if not database_path(plan).is_file():
        return None
    with graph_for(plan, readonly=True) as (graph, config):
        return graph.get_state(config)


def read_checkpoint(plan):
    """Read the durable control, checkpoint ID and timestamp from one graph snapshot."""
    saved = snapshot(plan)
    if saved and saved.values:
        return deepcopy(saved.values['control']), saved.config['configurable']['checkpoint_id'], saved.created_at
    from .production_control import _legacy_control
    return _legacy_control(plan), None, None


def read(plan) -> dict:
    if getattr(plan,'production_context',None) is not None:
        return deepcopy(plan.production_context)
    return read_checkpoint(plan)[0]


def restore_tasks(plan, state, *, recover=False):
    """Only graph task results drive the rendering adapter's task view."""
    from .models import TaskStatus
    rows = {r['id']:r for r in state.get('task_results',[])}
    for task in plan.execution_tasks:
        row = rows.get(task.id)
        task.status = TaskStatus(row['status']) if row else TaskStatus.PENDING
        for name in ('blocked_reason', 'blocked_at', 'last_progress', 'last_progress_at'):
            setattr(task, name, row.get(name) if row else None)
    from .shot_queue import restore
    restore(plan,state,persist=recover)


def migrate_approvals(plan, state):
    """Verify old scope bindings before referencing their exact decisions.

    Original records are retained, including failed or obsolete approvals.
    Imported decisions point to the old record; no new human approval is made.
    """
    from .production_control import _read, checkpoint_binding, _media_valid
    from .production_assets import (legacy_checkpoint_identity, migrate_shots,
                                    capture_versions, checkpoint_identity)
    import hashlib
    import json
    from .models import PipelineStage, TaskStatus
    from .production_quality import require_preproduction, require_audio_timing
    from copy import deepcopy
    originals=deepcopy(state.get('approvals',[]))
    # The old passed reading remains an explicit historical version, even
    # when a skill now describes a different workflow. This never creates a
    # listening approval and never applies to changed text or a new take.
    try:
        timing=require_audio_timing(plan,_read(plan,'narration.script'),allow_historical_spoken=True)
    except (ValueError,RuntimeError,OSError,KeyError):
        pass
    else:
        reading=Path(plan.runtime_layout.project_context_dir)/'spoken-narration.json'
        state['legacy_recording']={'wav_sha256':timing['complete_audio_sha256'],
            'spoken_sha256':hashlib.sha256(reading.read_bytes()).hexdigest(),
            'text_sha256':hashlib.sha256(''.join(r['narration'] for r in _read(plan,'narration.script')['script_outline']).encode()).hexdigest()}
    state['legacy_approvals']=[*state.get('legacy_approvals',[]),*originals]
    valid=[]
    for record in originals:
        checkpoint=record.get('checkpoint')
        try:
            targets=None if checkpoint=='storyboard' else record.get('targets') or None
            if record.get('binding')!=legacy_checkpoint_identity(plan,checkpoint,targets,state):
                continue
            if checkpoint=='script':
                require_preproduction(_read(plan,'narration.script'),plan)
            if checkpoint=='audio':
                require_audio_timing(plan,_read(plan,'narration.script'))
                if not all(record.get('listening_checks',{}).get(k) is True for k in
                           ('pronunciation','sentence_flow','voice_consistency','prosody')):
                    continue
            if checkpoint in {'storyboard','batch','final'}:
                require_preproduction(_read(plan,'narration.script'),plan)
                require_audio_timing(plan,_read(plan,'narration.script'))
            samples=record.get('sample_bindings',{})
            if any(value!=legacy_checkpoint_identity(plan,'batch',[sid],state) for sid,value in samples.items()
                   if sid not in record.get('revoked_samples',[])):
                continue
            valid.append({**record,'binding':checkpoint_binding(plan,checkpoint,targets,state),
                          'legacy_binding':record['binding'],'migrated':True})
        except (ValueError,RuntimeError,OSError,KeyError):
            continue
    try:
        pending_verified=(state.get('status')=='waiting_for_human' and state.get('binding')==
            legacy_checkpoint_identity(plan,state.get('checkpoint'),state.get('targets') or None,state))
    except (ValueError,RuntimeError,OSError,KeyError):
        pending_verified=False
    converted=False
    if state.get('versions',{}).get('audio'):
        try:
            converted=migrate_shots(plan)
        except (ValueError,RuntimeError,OSError,KeyError) as exc:
            if state.get('action') not in {'facts','script','audio'}:
                valid=[a for a in valid if a['checkpoint'] in {'facts','script','audio'}]
                state.update(status='ready',action='storyboard',samples_verified=False)
                state.setdefault('warnings',[]).append('历史分镜需重新审核：'+str(exc))
    if converted:
        capture_versions(plan,state)
        for record in valid:
            targets=None if record['checkpoint']=='storyboard' else record.get('targets') or None
            record['binding']=checkpoint_identity(plan,record['checkpoint'],state,targets)
            if record.get('sample_bindings'):
                record['sample_bindings']={sid:checkpoint_identity(plan,'batch',state,[sid])
                                          for sid in record['sample_bindings']}
        if state.get('checkpoint')=='final' or any(a['checkpoint']=='final' for a in valid):
            valid=[a for a in valid if a['checkpoint']!='final']
            state.update(status='ready',action='final')
    state['approvals']=valid
    for task in plan.execution_tasks:
        from .artifact_store import has_output_key
        if task.stage==PipelineStage.DISPATCH and _media_valid(plan,task.id):
            task.status=TaskStatus.COMPLETED
        if (task.stage==PipelineStage.DISPATCH and not _media_valid(plan,task.id)
                or task.status==TaskStatus.COMPLETED and not all(has_output_key(plan,state.get('session_id','migration'),k)
                                                              for k in task.required_outputs if '.session.' not in k)):
            task.status=TaskStatus.PENDING
    script=_read(plan,'narration.script')
    if state.get('status')=='waiting_for_human':
        checkpoint=state.get('checkpoint')
        try:
            verified=pending_verified
        except (ValueError,OSError,KeyError):
            verified=False
        if verified:
            state['binding']=checkpoint_binding(plan,checkpoint,state.get('targets') or None,state)
        elif checkpoint=='script' and script:
            # Existing prose enters independent re-review. Never regenerate it
            # merely because its earlier approval cannot be proved equivalent.
            state.update(status='ready',action='script',reaudit_script=True)
        else:
            state.update(status='ready',action='script' if script else 'facts',reaudit_script=bool(script))
    approved={a['checkpoint'] for a in valid}
    if state.get('action') not in {'facts','script'} and 'script' not in approved:
        state.update(status='ready',action='script',reaudit_script=bool(script))
    if state.get('action') not in {'facts','script'} and not state.get('versions',{}).get('audio'):
        timing_path=Path(plan.runtime_layout.project_context_dir)/'timing_manifest.json'
        legacy_timing=json.loads(timing_path.read_text(encoding='utf-8')) if timing_path.is_file() else {}
        state.update(status='ready',action='audio',redo_audio=bool(legacy_timing)
                     and legacy_timing.get('synthesis_scope')!='complete_narration')
    if script and (not (Path(plan.runtime_layout.project_context_dir)/'humanizer-evidence.json').is_file()
                   or not all(_read(plan,key) for key in ('research.summary','glossary','formula.catalog'))):
        state.update(status='ready',action='facts',reaudit_script=True,rebuild_facts=True)
    state['migration']={'source_version':2,'model_calls':0,'preserved_approvals':len(originals),
                        'verified_approvals':len(valid),'status':'complete'}



def migrate(plan) -> dict:
    """Called only under the project lock; never calls models or approves content."""
    saved = snapshot(plan)
    if saved and saved.values:
        return deepcopy(saved.values['control'])
    from .production_control import _legacy_control, _export_projection
    from .production_assets import capture_versions
    state = _legacy_control(plan)
    old = Path(plan.runtime_layout.project_context_dir) / 'production-control.json'
    import shutil
    root=old.parent
    for source in [*root.glob('*.json'),*(root/'artifacts').rglob('*.json')]:
        backup=root/'legacy-v2'/source.relative_to(root)
        if not backup.exists():
            backup.parent.mkdir(parents=True,exist_ok=True)
            shutil.copyfile(source,backup)
    state.update(version=3, graph_version=1)
    plan.production_context = state
    try:
        try:
            capture_versions(plan, state)
        except (ValueError,OSError,KeyError) as exc:
            state.setdefault('warnings',[]).append('旧产物需要复查：'+str(exc))
        from .runtime_store import load_execution_task_snapshot
        load_execution_task_snapshot(plan)
        migrate_approvals(plan,state)
        try:
            capture_versions(plan,state)
        except (ValueError,OSError,KeyError) as exc:
            state.setdefault('warnings',[]).append('迁移后待复查产物：'+str(exc))
        state['task_results'] = [t.to_dict() for t in plan.execution_tasks]
    finally:
        plan.production_context = None
    # Seed at END; a bounded run starts with prepare. Importing a waiting
    # checkpoint is materialized as a genuine interrupt on the first advance.
    with graph_for(plan) as (graph, config):
        graph.update_state(config, {'control': state}, as_node='human')
    _export_projection(plan, state)
    return state


def advance(plan, session_id, source_manifest):
    from .production_control import _export_projection
    state = migrate(plan)
    if state['status'] in {'waiting_for_human', 'complete'}:
        return state
    state.update(session_id=session_id, source_manifest=source_manifest)
    errors=[]
    with graph_for(plan,errors=errors) as (graph, config):
        from .execution_control import repair_limit
        from .production_control import _read
        count=max(len(plan.segments),len(_read(plan,'storyboard.master').get('shots',[])))
        config['recursion_limit']=max(config['recursion_limit'],
            count*(8+6*repair_limit(plan))+100)
        saved = graph.get_state(config)
        legacy_ai_return = any(not row.get('resolved') and row.get('authority')=='independent_review'
                               for row in state.get('feedback', []))
        from .execution_control import progress_scope
        from uuid import uuid4
        import os
        with progress_scope(run_id=os.environ.get('MANIMIND_RUN_ID') or uuid4().hex):
            graph.invoke(None if saved.next and state['status'] == 'running' and not legacy_ai_return
                         else {'control': state}, config, durability='sync')
        result = graph.get_state(config).values['control']
    _export_projection(plan, result)
    if errors:raise errors[-1]
    if result['status'] == 'blocked' and result.get('error_message'):
        kind = ValueError if result.get('error_type') == 'ValueError' else RuntimeError
        raise kind(result['error_message'])
    return result


def decide(plan, answer):
    from .production_control import _apply_decision, _export_projection,validate_decision,sync_routes
    state = migrate(plan)
    with graph_for(plan) as (graph, config):
        saved = graph.get_state(config)
        plan.production_context=state
        try:
            if answer.get('decision')!='return':sync_routes(plan)
            restore_tasks(plan,state)
            validate_decision(plan,state,answer)
        finally:
            plan.production_context=None
        if saved.next==('human',) and any(task.error for task in saved.tasks):
            # A late filesystem/adapter failure may leave a resume value on an
            # errored task. Refresh the pure interrupt, never replay production.
            graph.update_state(config,{'control':state},as_node=state['action'])
            graph.invoke(None,config,durability='sync')
            saved=graph.get_state(config)
        if saved.next == ('human',):
            graph.invoke(Command(resume=answer), config, durability='sync')
        else:
            # Migrated checkpoints and explicit rework of completed work use
            # the same decision validator, without pretending an interrupt ran.
            plan.production_context = state
            try:
                from .production_control import sync_routes
                if answer.get('decision')!='return':sync_routes(plan)
                restore_tasks(plan,state)
                _apply_decision(plan, state, **answer)
            finally:
                state['task_results'] = [t.to_dict() for t in plan.execution_tasks]
                plan.production_context = None
            graph.update_state(config, {'control': state}, as_node='human')
        result = graph.get_state(config).values['control']
    _export_projection(plan, result)
    return result


def update(plan, state):
    """Persist an explicit non-generating command, already under the write lock."""
    from .production_control import _export_projection
    with graph_for(plan) as (graph, config):
        if state.get('status')=='waiting_for_human' and state.get('action') in ACTIONS:
            graph.update_state(config, {'control': state}, as_node=state['action'])
            # Refresh only the pure human interrupt after a metadata command.
            # Generation/rendering nodes are not replayed.
            graph.invoke(None,config,durability='sync')
        else:
            graph.update_state(config, {'control': state}, as_node='human')
    _export_projection(plan, state)
