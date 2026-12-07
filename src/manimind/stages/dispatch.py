"""并发 worker 派发业务及兼容 runner。"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import replace
import json
import os
from pathlib import Path
from typing import Any

from ..artifact_store import (
    output_path_for_key,
    load_plan_context,
    load_summarize_context,
    read_output_payload,
    require_output_payload,
    write_output_key,
    write_role_output,
)
from ..bootstrap import sanitize_identifier
from ..context_assembly import PromptSectionCache
from ..execution_control import worker_limit, bounded_map, progress_event
from ..llm_client import load_llm_runtime_config
from ..models import EventType, ExecutionTask, PipelineStage, ProjectPlan
from ..ownership import ensure_role_can_write_key
from ..runtime_store import log_progress, persist_agent_message
from ..task_board import complete_skipped_task, complete_task
from ..worker_adapters import WorkerExecutionError, render_with_worker


def _segment_id_from_task(task: ExecutionTask) -> str:
    if not task.id.startswith("render."):
        raise ValueError(f"invalid_render_task_id:{task.id}")
    worker_suffix = "." + task.owner_role.replace("_worker", "")
    if task.id.endswith(worker_suffix):
        return task.id[len("render.") : -len(worker_suffix)]
    return task.id[len("render.") :]


def _segment_by_id(plan: ProjectPlan, segment_id: str):
    for segment in plan.segments:
        if segment.id == segment_id:
            return segment
    raise KeyError(f"unknown_segment:{segment_id}")


def _worker_kind_from_role(role_id: str) -> str:
    if not role_id.endswith("_worker"):
        return role_id
    return role_id[: -len("_worker")]


def _planned_primary_worker_path(
    planner_brief: dict[str, Any],
    segment_id: str,
) -> str | None:
    priorities = planner_brief.get("segment_priorities")
    if not isinstance(priorities, list):
        return None
    for item in priorities:
        if not isinstance(item, dict):
            continue
        if item.get("segment_id") != segment_id:
            continue
        candidate = item.get("primary_worker_path")
        if not isinstance(candidate, str):
            return None
        normalized = candidate.strip().lower()
        if normalized in {"html", "manim", "svg", "hybrid"}:
            return normalized
        return None
    return None


def run_dispatch_stage(
    *,
    plan: ProjectPlan,
    session_id: str,
    call_role,
    segment_id: str | None = None,
    shot_id: str | None = None,
    segment_ids: list[str] | None = None,
    performance=None,
) -> dict[str, Any]:
    from ..production_quality import require_preproduction,require_audio_timing
    script_payload = require_output_payload(plan, session_id, f"{plan.project_id}.narration.script")
    if (plan.production_context or {}).get('stream_candidate'):
        from ..streaming_audio import require_candidate
        require_candidate(plan)
    else:
        require_preproduction(script_payload,plan)
        require_audio_timing(plan,script_payload)
    summarize_context = load_summarize_context(plan, session_id)
    plan_context = load_plan_context(plan, session_id)
    planner_brief = plan_context["planner_brief"]
    storyboard_outline = plan_context["storyboard_outline"]
    handoff_notes = plan_context["handoff_notes"]
    shared_context = {
        "research_summary": summarize_context["research_summary"],
        "glossary_terms": summarize_context["glossary_terms"],
        "formula_catalog": summarize_context["formula_catalog"],
        "style_guide": summarize_context["style_guide"],
        "planner_brief": planner_brief,
        "storyboard_outline": storyboard_outline,
        "handoff_notes": handoff_notes,
        "narrative_contract": script_payload["narrative_contract"],
        "visual_master": plan_context.get('storyboard_master'),
        '_target_shot': shot_id,
    }
    if shot_id:
        previous = read_output_payload(plan,session_id,f'{plan.project_id}.review.evidence') or {}
        existing = {}
        specs={}
        for entry in previous.get('render_evidence',[]):
            receipt = entry.get('metadata',{}).get('swiss_production',{})
            if entry.get('segment_id') == segment_id and receipt:
                from ..swiss_production import sha
                path = Path(receipt['plan_path'])
                if sha(path) != receipt['plan_sha256']:
                    raise ValueError('existing_shot_plan_changed')
                existing.update({s['shot_id']:s for s in receipt['shots']})
                specs.update({s['shot_id']:s for s in json.loads(path.read_text(encoding='utf-8'))['shots']})
        if shot_id not in existing:
            raise ValueError('unknown_or_unrendered_shot:'+shot_id)
        shared_context['_existing_shots'] = existing
        shared_context['_existing_shot_specs'] = specs

    # 实测声音之后的第0步，仍由协调角色规划；不回写或编辑已认可稿件。
    from ..swiss_production import validate_shot_plan, write_index
    from ..prompt_system import swiss_shot_plan_recipe, visual_reference_context
    html_entries = [row for row in storyboard_outline
                    if (not segment_id or row['segment_id'] == segment_id)
                    and _planned_primary_worker_path(planner_brief, row['segment_id']) != 'manim'
                    and _planned_primary_worker_path(planner_brief, row['segment_id']) != 'svg'
                    and any(t.owner_role == 'html_worker' and _segment_id_from_task(t) == row['segment_id']
                            for t in plan.execution_tasks if t.stage == PipelineStage.DISPATCH)]
    current_master = require_output_payload(plan,session_id,f'{plan.project_id}.storyboard.master')
    locked_shots = [s for s in current_master.get('swiss_shots', [])
                    if any(e['segment_id']==s['segment_id'] for e in html_entries)]
    if html_entries and locked_shots:
        validate_shot_plan(locked_shots, html_entries)
        shared_context['swiss_shots'] = locked_shots
    elif html_entries:
        shot_payload = {'entries':html_entries, 'visual_references':visual_reference_context(),
                        'narrative_contract':script_payload['narrative_contract']}
        for attempt in range(2):
            shot_reply, _ = call_role(cfg=load_llm_runtime_config(), plan=plan, session_id=session_id,
                role_id='coordinator', stage=PipelineStage.PLAN, task_id='plan.storyboard',
                recipe=swiss_shot_plan_recipe(), payload=shot_payload, prompt_cache=PromptSectionCache())
            diagnostic = Path(plan.runtime_layout.session_context_root)/sanitize_identifier(session_id)/'artifacts'/'swiss-shot-plan.json'
            diagnostic.parent.mkdir(parents=True, exist_ok=True)
            diagnostic.write_text(json.dumps(shot_reply, ensure_ascii=False, indent=2), encoding='utf-8')
            try:
                shot_reply['swiss_shots']=validate_shot_plan(shot_reply.get('swiss_shots'), html_entries,normalize=True)
                break
            except ValueError as exc:
                if attempt:
                    raise
                shot_payload.update(previous_candidate=shot_reply, failure=str(exc))
        shared_context['swiss_shots'] = shot_reply['swiss_shots']

    render_tasks = [
        task
        for task in plan.execution_tasks
        if task.stage == PipelineStage.DISPATCH
    ]
    if segment_ids is not None:
        render_tasks=[task for task in render_tasks if _segment_id_from_task(task) in segment_ids]
    if segment_id:
        render_tasks = [
            task for task in render_tasks if _segment_id_from_task(task) == segment_id
        ]
    render_evidence: list[dict[str, Any]] = []
    runnable_entries: list[dict[str, Any]] = []
    failure_by_task_id: dict[str, str] = {}

    for task in render_tasks:
        worker_role = task.owner_role
        seg_id = _segment_id_from_task(task)
        segment = _segment_by_id(plan, seg_id)
        storyboard_entry = next((item for item in storyboard_outline if item.get("segment_id") == seg_id), {})
        segment = replace(segment, narration=storyboard_entry.get("narration", segment.narration),
                          estimated_seconds=storyboard_entry.get("estimated_seconds", segment.estimated_seconds),
                          formulas=storyboard_entry.get("formulas", segment.formulas),
                          html_motion_notes=storyboard_entry.get("html_motion_notes", segment.html_motion_notes))
        planned_worker_path = _planned_primary_worker_path(planner_brief, segment.id)
        worker_kind = _worker_kind_from_role(worker_role)
        if planned_worker_path in {"html", "manim", "svg"} and worker_kind != planned_worker_path:
            persist_agent_message(
                plan=plan,
                session_id=session_id,
                event_type=EventType.WORKER_PROGRESS,
                role_id=worker_role,
                stage=PipelineStage.DISPATCH,
                task_id=task.id,
                payload={"progress_label": "skip_dispatch"},
            )
            complete_skipped_task(plan, session_id, task.id, worker_role)
            persist_agent_message(
                plan=plan,
                session_id=session_id,
                event_type=EventType.WORKER_RESULT,
                role_id=worker_role,
                stage=PipelineStage.DISPATCH,
                task_id=task.id,
                payload={
                    "summary": f"Skipped by planner. primary_worker_path={planned_worker_path}.",
                    "dispatch_decision": "skipped_by_plan",
                },
            )
            render_evidence.append(
                {
                    "task_id": task.id,
                    "worker_role": worker_role,
                    "segment_id": segment.id,
                    "summary": f"Skipped by planner. primary_worker_path={planned_worker_path}.",
                    "artifact_files": [],
                    "output_records": [],
                    "metadata": {
                        "dispatch_decision": "skipped_by_plan",
                        "planned_primary_worker_path": planned_worker_path,
                    },
                }
            )
            continue
        runnable_entries.append({"task": task, "worker_role": worker_role, "segment": segment})

    if runnable_entries:
        from .. import shot_queue
        from ..performance import RenderScheduler
        scheduler = performance or RenderScheduler(len(runnable_entries),
            log_path=Path(plan.runtime_layout.session_context_root)/session_id/'performance.jsonl',
            stop_path=Path(plan.runtime_layout.project_context_dir)/'stop-requested')
        shared_context['render_scheduler'] = scheduler
        rolling = (os.environ.get('MANIMIND_DISPATCH_MODE','rolling')=='rolling'
                   and bool((plan.production_context or {}).get('active_work')))
        dispatch_workers = min(len(runnable_entries), scheduler.agent_workers,
                               worker_limit('MANIMIND_ACTIVE_SHOTS',6))
        epoch = shot_queue.freeze(plan,[row['task'] for row in runnable_entries]) if rolling else None
        error_by_task_id = {}
        action = (plan.production_context or {}).get('action','batch')
        formal = read_output_payload(plan, session_id, f'{plan.project_id}.storyboard.master') or {}
        shot_ids = {row['shot_id'] for row in formal.get('shots', [])}
        order = {segment.id:index+1 for index,segment in enumerate(plan.segments)}
        for entry in runnable_entries:
            segment=entry['segment']
            from ..performance import render_event
            render_event('task_eligible', log_path=Path(plan.runtime_layout.session_context_root)/sanitize_identifier(session_id)/'render-events.jsonl',
                         task_id=entry['task'].id, backend=entry['worker_role'].removesuffix('_worker'), phase='dispatch',
                         production_work_id=((plan.production_context or {}).get('active_work') or {}).get('work_id'))
            entry['progress_context']={'part':action,'shot_id':segment.id,'shot_title':segment.title,
                'object_id':segment.id, 'object_label':segment.title,
                'object_kind':'shot' if segment.id in shot_ids else 'segment',
                'shot_index':order[segment.id],'shot_total':len(plan.segments),'worker':entry['worker_role'],
                'task_id':entry['task'].id}
            progress_event('task',entry['task'].id,'等待镜头制作',state='queued',**entry['progress_context'])
            persist_agent_message(plan=plan,session_id=session_id,event_type=EventType.WORKER_PROGRESS,
                role_id=entry['worker_role'],stage=PipelineStage.DISPATCH,task_id=entry['task'].id,
                payload={'progress_label':'已排队；生成与本地渲染分别准入'})
        success_by_task_id: dict[str, Any] = {}
        from threading import Event
        stop_dispatch = Event()
        blocking_error = None
        def prepare_entry(index,entry):
            if not rolling or stop_dispatch.is_set():
                return
            try:
                entry['completion'] = shot_queue.pending_receipt(plan,epoch,entry['task'].id)
                if entry['completion'] is None:
                    entry['lease'] = shot_queue.claim(plan,epoch,entry['task'].id)
            except Exception as exc:
                from ..failure import failure_scope
                if failure_scope(exc)!='shot':
                    raise
                failure_by_task_id[entry['task'].id] = str(exc)
                error_by_task_id[entry['task'].id] = exc
        def run_entry(entry):
            nonlocal blocking_error
            task, worker_role = entry['task'], entry['worker_role']
            if task.id in failure_by_task_id:
                return
            if stop_dispatch.is_set():
                failure_by_task_id[task.id] = 'dispatch_stopped_after_blocked_request'
                progress_event('task',task.id,'暂停派发',state='paused',
                    detail='前序请求已阻断；当前分镜尚未执行',**entry['progress_context'])
                return
            progress_event('task', task.id, '镜头生成与工具检查', state='started',**entry['progress_context'])
            try:
                if entry.get('completion') is not None:
                    from ..worker_adapters import WorkerRunResult
                    success_by_task_id[task.id] = WorkerRunResult(**entry['completion']['result'])
                    return
                success_by_task_id[task.id] = render_with_worker(
                    plan=shot_queue.worker_plan(plan,entry['lease']) if rolling else plan,
                    segment=entry["segment"],
                    task=entry["task"],
                    session_id=session_id,
                    shared_context=shared_context,
                    prompt_cache=PromptSectionCache(),
                )
                if rolling:
                    entry['completion'] = shot_queue.save_result(entry['lease'],success_by_task_id[task.id])
            except Exception as exc:
                from ..execution_control import RequestBlocked
                from ..agent_harness import CandidateRejected
                from ..llm_client import LLMRequestError
                exc.failure_context=entry['progress_context']
                error_by_task_id[task.id]=exc
                cause = exc
                seen = set()
                while cause is not None and id(cause) not in seen:
                    seen.add(id(cause))
                    if isinstance(cause, (RequestBlocked, CandidateRejected, LLMRequestError)):
                        break
                    cause = cause.__cause__ or cause.__context__
                from ..failure import failure_scope
                if (cause is not None and isinstance(cause, (RequestBlocked, CandidateRejected, LLMRequestError))
                        and failure_scope(exc)!='shot'):
                    progress_event('task',task.id,'镜头制作',state='failed',detail=str(exc))
                    blocking_error = blocking_error or exc
                    stop_dispatch.set()
                reason = str(exc) if isinstance(exc,WorkerExecutionError) else f'unexpected_render_error:{type(exc).__name__}:{exc}'
                failure_by_task_id[task.id] = reason
                progress_event('task',task.id,'镜头制作失败',state='failed',detail=reason[:600],
                    **entry['progress_context'])
            else:
                progress_event('task',task.id,'镜头工具执行结束，等待提交回执',state='completed',job_done=True,**entry['progress_context'])
        # Long independent render paths start early; returned evidence remains
        # in the original storyboard order, including partial repair targets.
        ordered = sorted(runnable_entries, key=lambda row: row['segment'].estimated_seconds, reverse=True)
        def consume_entry(entry):
            task = entry["task"]
            worker_role = entry["worker_role"]
            segment = entry["segment"]
            if task.id in failure_by_task_id:
                if rolling and entry.get('lease'):
                    reason = failure_by_task_id[task.id]
                    shot_queue.commit(plan,{'lease':entry['lease'],'failure':reason,'artifacts':{},
                        'outcome':'cancelled' if 'execution_stop_requested' in reason else 'blocked'})
                persist_agent_message(plan=plan,session_id=session_id,event_type=EventType.WORKER_BLOCKER,
                    role_id=worker_role,stage=PipelineStage.DISPATCH,task_id=task.id,
                    payload={'blocked_reason':failure_by_task_id[task.id]})
                render_evidence.append(
                    {
                        "task_id": task.id,
                        "worker_role": worker_role,
                        "segment_id": segment.id,
                        "summary": f"Failed: {failure_by_task_id[task.id]}",
                        "artifact_files": [],
                        "output_records": [],
                        "metadata": {
                            "dispatch_decision": "failed",
                            "blocked_reason": failure_by_task_id[task.id],
                        },
                    }
                )
                return
            render_result = success_by_task_id[task.id]
            if rolling:
                shot_queue.commit(plan,entry['completion'])
                shot_queue.restore(plan,plan.production_context,persist=True,session_id=session_id)
                output_paths = [str(output_path_for_key(plan, session_id, key)) for key in task.required_outputs]
            else:
                output_paths: list[str] = []
                for output_key in task.required_outputs:
                    ensure_role_can_write_key(plan, worker_role, output_key)
                    payload = {
                        "project_id": plan.project_id,
                        "task_id": task.id,
                        "output_key": output_key,
                        "render_summary": render_result.summary,
                        "artifact_files": render_result.artifact_files,
                        "artifact_metadata": render_result.metadata,
                    }
                    output_paths.append(str(write_output_key(plan, session_id, output_key, payload)))
            complete_task(plan, session_id, task.id, worker_role)
            progress_event('artifact', task.id, '镜头产物已提交', state='completed', ready=True,
                version=render_result.metadata.get('source_sha256'), **entry['progress_context'])
            persist_agent_message(
                plan=plan,
                session_id=session_id,
                event_type=EventType.WORKER_RESULT,
                role_id=worker_role,
                stage=PipelineStage.DISPATCH,
                task_id=task.id,
                payload={
                    "summary": render_result.summary,
                    "artifact_files": render_result.artifact_files,
                },
            )
            render_evidence.append(
                {
                    "task_id": task.id,
                    "worker_role": worker_role,
                    "segment_id": segment.id,
                    "summary": render_result.summary,
                    "artifact_files": render_result.artifact_files,
                    "output_records": output_paths,
                    "metadata": render_result.metadata,
                }
            )
        bounded_map(run_entry, ordered, max_workers=dispatch_workers, progress_label='镜头制作队列',
                    before_submit=prepare_entry, on_completed=lambda index,result:consume_entry(ordered[index]))
        rank = {entry['task'].id:index for index,entry in enumerate(runnable_entries)}
        render_evidence.sort(key=lambda row:rank.get(row['task_id'],-1))
    if segment_id or segment_ids is not None:
        previous = read_output_payload(plan, session_id, f"{plan.project_id}.review.evidence") or {}
        replaced = {task.id for task in render_tasks}
        render_evidence = [item for item in previous.get("render_evidence", [])
                           if isinstance(item, dict) and item.get("task_id") not in replaced] + render_evidence
    index = write_index(Path(plan.runtime_layout.output_dir), render_evidence)
    if index:
        for entry in render_evidence:
            if entry.get('metadata', {}).get('swiss_production'):
                entry['artifact_files'] = list(dict.fromkeys([*entry['artifact_files'], str(index)]))
                for record_path in entry['output_records']:
                    record = json.loads(Path(record_path).read_text(encoding='utf-8'))
                    record['artifact_files'] = entry['artifact_files']
                    write_output_key(plan, session_id, record['output_key'], record)
                break
    review_evidence_path = write_role_output(
        plan=plan,
        session_id=session_id,
        role_id="lead",
        key=f"{plan.project_id}.review.evidence",
        payload={
            "project_id": plan.project_id,
            "session_id": session_id,
            "render_evidence": render_evidence,
            "checkpoints": [item.to_dict() for item in plan.review_checkpoints],
            "storyboard_outline": storyboard_outline,
        },
    )
    if runnable_entries and blocking_error is not None:
        raise blocking_error
    for task_id, reason in failure_by_task_id.items():
        raise RuntimeError(f"render_failed:{task_id}:{reason}") from error_by_task_id.get(task_id)
    return {
        "render_evidence": render_evidence,
        "rendered_tasks": [task.id for task in render_tasks],
        "review_evidence": str(review_evidence_path),
    }


def run_dispatch_batch(*, plan, session_id, action, pending, shot_id, call_role):
    """Render an already frozen batch, overlapping captions only when ready."""
    if not pending:
        return
    from ..caption_track import _inputs, render_caption_track
    caption_ready = False
    if action=='batch':
        try:
            _inputs(plan)
        except (ValueError, FileNotFoundError) as exc:
            log_progress(session_id,'captions','提前渲染暂缓，最终字幕门禁仍需通过：'+str(exc))
        else:
            caption_ready = True
    from ..performance import RenderScheduler
    scheduler = RenderScheduler(len(pending)+int(caption_ready),
        log_path=Path(plan.runtime_layout.session_context_root)/session_id/'performance.jsonl',
        stop_path=Path(plan.runtime_layout.project_context_dir)/'stop-requested')
    with ThreadPoolExecutor(max_workers=1) as pool:
        captions = (pool.submit(render_caption_track,plan,session_id,prepare_review_frames=False,scheduler=scheduler)
                    if caption_ready else None)
        run_dispatch_stage(plan=plan,session_id=session_id,call_role=call_role,segment_ids=pending,
                              segment_id=pending[0] if shot_id else None,
                              shot_id=shot_id if action=='repair' else None,performance=scheduler)
        if captions is not None:
            captions.result()
