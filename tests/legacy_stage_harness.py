"""Test-only legacy adapter sequences; never a production entrypoint."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from manimind.artifact_store import has_output_key
from manimind.context_assembly import PromptSectionCache
from manimind.models import PipelineStage, ProjectPlan, TaskStatus
from manimind.runtime import derive_current_stage
from manimind.runtime_store import load_execution_task_snapshot, persist_plan_snapshot
from manimind.stages import StageInput, StageRunner
from manimind.stages.dispatch import DispatchRunner
from manimind.stages.ingest import IngestRunner
from manimind.stages.package import PackageRunner
from manimind.stages.plan import PlanRunner
from manimind.stages.post_produce import PostProduceRunner
from manimind.stages.review import ReviewRunner
from manimind.stages.summarize import SummarizeRunner


@dataclass(slots=True)
class OrchestratorResult:
    project_id: str
    session_id: str
    current_stage: str
    executed_runners: list[str]
    runner_results: dict[str, dict[str, Any]]

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_id": self.project_id,
            "session_id": self.session_id,
            "current_stage": self.current_stage,
            "executed_runners": self.executed_runners,
            "runner_results": self.runner_results,
        }


_RUNNERS: list[StageRunner] = [
    IngestRunner(),
    SummarizeRunner(),
    PlanRunner(),
    DispatchRunner(),
    ReviewRunner(),
    PostProduceRunner(),
    PackageRunner(),
]


def run_all(*, plan, session_id: str, source_manifest: str) -> dict:
    from manimind.production_control import advance
    return advance(plan, session_id, source_manifest)


def rerun(*, plan, session_id: str, source_manifest: str, runner_name: str,
          segment_id: str | None = None, shot_id: str | None = None,
          script_only: bool = False, script_draft: str | None = None,
          use_prepared_script: bool = False, replan_visuals: bool = False) -> dict:
    from manimind.production_control import load_control, state_path, status, project_lock, advance
    from manimind.production_graph import update
    with project_lock(plan):
        state = load_control(plan)
        if state['status'] in {'waiting_for_human','complete'}:
            return status(plan)
        # The project lock excludes a live writer; stale running state resumes
        # with the same ledger and still cannot replay an unknown request.
        if runner_name=='plan':
            action='storyboard' if replan_visuals else 'audio' if use_prepared_script else 'script'
            if state['action']!=action:return status(plan)
            if script_draft:
                state['script_draft']=script_draft
                update(plan,state)
        elif runner_name in {'dispatch','html_worker','manim_worker','svg_worker'}:
            if state['action'] not in {'repair','batch','samples'}:return status(plan)
            if segment_id and segment_id not in state.get('targets',[]):
                raise ValueError('rerun_target_not_in_authorized_work')
            if shot_id and shot_id!=state.get('shot_id'):
                raise ValueError('rerun_shot_not_in_authorized_work')
        elif runner_name=='review':
            if state['action']!='final':return status(plan)
        else:
            raise ValueError('unknown_runner:'+runner_name)
    return advance(plan,session_id,source_manifest)


def _runner_by_name(name: str) -> StageRunner:
    for runner in _RUNNERS:
        if runner.name == name:
            return runner
    raise ValueError(f"unknown_runner:{name}")


def _is_runner_completed(plan: ProjectPlan, runner: StageRunner) -> bool:
    if runner.name == "dispatch":
        dispatch_tasks = [
            task
            for task in plan.execution_tasks
            if task.stage == PipelineStage.DISPATCH
        ]
        return bool(dispatch_tasks) and all(
            task.status == TaskStatus.COMPLETED for task in dispatch_tasks
        )
    if not runner.task_ids:
        return False
    status_by_id = {task.id: task.status for task in plan.execution_tasks}
    return all(status_by_id.get(task_id) == TaskStatus.COMPLETED for task_id in runner.task_ids)


def _missing_required_outputs_for_task(
    plan: ProjectPlan,
    session_id: str,
    task_id: str,
) -> list[str]:
    task = next((item for item in plan.execution_tasks if item.id == task_id), None)
    if task is None:
        return []
    if task_id == "plan.storyboard":
        from manimind.artifact_store import output_path_for_key
        from manimind.production_quality import require_preproduction,require_audio_timing
        import json
        try:
            script=json.loads(output_path_for_key(plan,session_id,f"{plan.project_id}.narration.script").read_text(encoding="utf-8"))
            require_preproduction(script,plan)
            require_audio_timing(plan,script)
        except (OSError,ValueError,KeyError,RuntimeError):
            return [f"{plan.project_id}.narration.script:production_v2_required"]
    missing: list[str] = []
    for output_key in task.required_outputs:
        # 会话级产物允许跨 session 缺失；仅检查项目级/交付级硬产物。
        if ".session." in output_key:
            continue
        if not has_output_key(plan, session_id, output_key):
            missing.append(output_key)
    return missing


def _reset_stale_completed_tasks(plan: ProjectPlan, session_id: str, roots: set[str] | None = None) -> list[str]:
    task_by_id = {task.id: task for task in plan.execution_tasks}
    stale_roots: set[str] = set(roots or ())
    for task in plan.execution_tasks:
        if task.status != TaskStatus.COMPLETED:
            continue
        if _missing_required_outputs_for_task(plan, session_id, task.id):
            stale_roots.add(task.id)

    if not stale_roots:
        return []

    reset_ids: set[str] = set(stale_roots)
    stack = list(stale_roots)
    while stack:
        task_id = stack.pop()
        task = task_by_id.get(task_id)
        if task is None:
            continue
        for blocked_id in task.blocks:
            if blocked_id not in task_by_id:
                continue
            if blocked_id in reset_ids:
                continue
            reset_ids.add(blocked_id)
            stack.append(blocked_id)

    for task_id in reset_ids:
        task = task_by_id[task_id]
        task.status = TaskStatus.PENDING
        task.blocked_reason = None
        task.blocked_at = None
        task.last_progress = None
        task.last_progress_at = None

    plan.current_stage = derive_current_stage(plan)
    return sorted(reset_ids)


def _stage_input(
    *,
    plan: ProjectPlan,
    session_id: str,
    cfg,
    prompt_cache: PromptSectionCache,
    source_manifest: str,
    segment_id: str | None = None,
    force: bool = False,
    script_only: bool = False,
    script_draft: str | None = None,
    use_prepared_script: bool = False,
    replan_visuals: bool = False,
) -> StageInput:
    return StageInput(
        plan=plan,
        session_id=session_id,
        cfg=cfg,
        prompt_cache=prompt_cache,
        source_manifest=source_manifest,
        segment_id=segment_id,
        force=force,
        script_only=script_only,
        script_draft=script_draft,
        use_prepared_script=use_prepared_script,
        replan_visuals=replan_visuals,
    )


def _run_unattended(
    *,
    plan: ProjectPlan,
    session_id: str,
    source_manifest: str,
) -> dict[str, Any]:
    load_execution_task_snapshot(plan)
    reset_tasks = _reset_stale_completed_tasks(plan, session_id)
    persist_plan_snapshot(
        plan=plan,
        session_id=session_id,
        source_manifest=source_manifest,
    )
    from manimind.role_executor import load_llm_runtime_config as _load_cfg

    cfg = _load_cfg()
    prompt_cache = PromptSectionCache()

    executed_runners: list[str] = []
    runner_results: dict[str, dict[str, Any]] = {}
    for runner in _RUNNERS[:5]:
        if _is_runner_completed(plan, runner):
            runner_results[runner.name] = {
                "stage": runner.stage.value,
                "skipped": True,
                "reason": "already_completed",
            }
            continue
        result = runner.run(
            _stage_input(
                plan=plan,
                session_id=session_id,
                cfg=cfg,
                prompt_cache=prompt_cache,
                source_manifest=source_manifest,
            )
        )
        runner_results[runner.name] = {
            "stage": result.stage.value,
            "success": result.success,
            "error": result.error.value if result.error else None,
            "detail": result.detail,
            "data": result.data,
        }
        executed_runners.append(runner.name)
        if not result.success:
            raise RuntimeError(
                f"stage_failed:{runner.name}:{result.error.value if result.error else 'unknown'}:{result.detail or ''}"
            )

    return OrchestratorResult(
        project_id=plan.project_id,
        session_id=session_id,
        current_stage=plan.current_stage.value,
        executed_runners=executed_runners,
        runner_results={
            **runner_results,
            "_runtime_repair": {
                "reset_tasks": reset_tasks,
            },
        },
    ).to_dict()


def _rerun_unattended(
    *,
    plan: ProjectPlan,
    session_id: str,
    source_manifest: str,
    runner_name: str,
    segment_id: str | None = None,
    script_only: bool = False,
    script_draft: str | None = None,
    use_prepared_script: bool = False,
    replan_visuals: bool = False,
) -> dict[str, Any]:
    load_execution_task_snapshot(plan)
    persist_plan_snapshot(
        plan=plan,
        session_id=session_id,
        source_manifest=source_manifest,
    )
    from manimind.role_executor import load_llm_runtime_config as _load_cfg

    cfg = _load_cfg()
    prompt_cache = PromptSectionCache()

    normalized = runner_name.strip().lower()
    if (script_only or script_draft or use_prepared_script or replan_visuals) and normalized != "plan":
        raise ValueError('script_only_requires_plan_runner')
    if normalized in {"html_worker", "manim_worker", "svg_worker"}:
        normalized = "dispatch"
    runner = _runner_by_name(normalized)
    roots=set(runner.task_ids)
    if use_prepared_script or replan_visuals:
        roots={'plan.storyboard'}
    if normalized=='dispatch':
        roots={t.id for t in plan.execution_tasks if t.stage==PipelineStage.DISPATCH
               and (segment_id is None or t.id.rsplit('.',1)[0]=='render.'+segment_id)}
    _reset_stale_completed_tasks(plan,session_id,roots)
    persist_plan_snapshot(plan=plan,session_id=session_id,source_manifest=source_manifest)
    result = runner.run(
        _stage_input(
            plan=plan,
            session_id=session_id,
            cfg=cfg,
            prompt_cache=prompt_cache,
            source_manifest=source_manifest,
            segment_id=segment_id,
            force=True,
            script_only=script_only,
            script_draft=script_draft,
            use_prepared_script=use_prepared_script,
            replan_visuals=replan_visuals,
        )
    )
    if not result.success:
        raise RuntimeError(
            f"stage_failed:{runner.name}:{result.error.value if result.error else 'unknown'}:{result.detail or ''}"
        )
    return {
        "project_id": plan.project_id,
        "session_id": session_id,
        "runner": runner.name,
        "stage": runner.stage.value,
        "current_stage": plan.current_stage.value,
        "data": result.data,
    }
