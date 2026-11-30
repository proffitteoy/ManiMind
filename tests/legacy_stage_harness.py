"""Test-only legacy adapter sequences; never a production entrypoint."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import json
from pathlib import Path
from typing import Any

from manimind.artifact_store import has_output_key, output_path_for_key
from manimind.bootstrap import sanitize_identifier
from manimind.context_assembly import PromptSectionCache
from manimind.models import EventType, PipelineStage, ProjectPlan, TaskStatus
from manimind.runtime import derive_current_stage
from manimind.runtime_store import (load_execution_task_snapshot, persist_plan_snapshot,
    persist_agent_message, persist_human_review_return, persist_task_update)


from manimind.failure import classify_failure
from dataclasses import field
from typing import Protocol

from manimind.llm_client import LLMRuntimeConfig
from manimind.models import FailureCategory


@dataclass(slots=True)
class StageInput:
    plan: ProjectPlan
    session_id: str
    cfg: LLMRuntimeConfig
    prompt_cache: PromptSectionCache
    source_manifest: str
    segment_id: str | None = None
    force: bool = False
    script_only: bool = False
    script_draft: str | None = None
    use_prepared_script: bool = False
    replan_visuals: bool = False


@dataclass(slots=True)
class StageOutput:
    stage: PipelineStage
    success: bool
    error: FailureCategory | None = None
    detail: str | None = None
    data: dict[str, Any] = field(default_factory=dict)


class StageRunner(Protocol):
    name: str
    stage: PipelineStage
    task_ids: tuple[str, ...]

    def run(self, stage_input: StageInput) -> StageOutput:
        ...



class IngestRunner:
    name = "ingest"
    stage = PipelineStage.INGEST
    task_ids = ("ingest.sources",)

    def run(self, stage_input: StageInput) -> StageOutput:
        from manimind.ingest import run_ingest_stage

        try:
            data = run_ingest_stage(
                plan=stage_input.plan,
                session_id=stage_input.session_id,
            )
            return StageOutput(stage=self.stage, success=True, data=data)
        except Exception as exc:  # pragma: no cover - defensive fallback
            return StageOutput(
                stage=self.stage,
                success=False,
                error=classify_failure(exc),
                detail=str(exc),
            )

class SummarizeRunner:
    name = "summarize"
    stage = PipelineStage.SUMMARIZE
    task_ids = ("explore.references", "summarize.research")

    def run(self, stage_input: StageInput) -> StageOutput:
        from manimind.stages.summarize import run_summarize_stage
        from manimind import role_executor

        try:
            data = run_summarize_stage(
                plan=stage_input.plan,
                session_id=stage_input.session_id,
                cfg=stage_input.cfg,
                prompt_cache=stage_input.prompt_cache,
                call_role=role_executor.call_json_role,
            )
            return StageOutput(stage=self.stage, success=True, data=data)
        except Exception as exc:  # pragma: no cover - defensive fallback
            return StageOutput(
                stage=self.stage,
                success=False,
                error=classify_failure(exc),
                detail=str(exc),
            )

class PlanRunner:
    name = "plan"
    stage = PipelineStage.PLAN
    task_ids = ("plan.research_brief", "plan.storyboard")

    def run(self, stage_input: StageInput) -> StageOutput:
        import json
        from pathlib import Path
        from manimind.stages import audio as audio_stage
        from manimind.stages.plan import replan_approved_visuals, resume_prepared_audio, run_script_stage
        from manimind.task_board import complete_task
        try:
            if stage_input.replan_visuals:
                data = replan_approved_visuals(plan=stage_input.plan, session_id=stage_input.session_id,
                    cfg=stage_input.cfg, prompt_cache=stage_input.prompt_cache)
                if not stage_input.script_only:
                    data = resume_prepared_audio(plan=stage_input.plan, session_id=stage_input.session_id,
                                                          cfg=stage_input.cfg)
                return StageOutput(stage=self.stage, success=True, data=data)
            if stage_input.use_prepared_script:
                if stage_input.script_draft or stage_input.script_only:
                    raise ValueError('prepared_script_requires_audio_without_draft')
                data = resume_prepared_audio(plan=stage_input.plan, session_id=stage_input.session_id,
                                                      cfg=stage_input.cfg)
                return StageOutput(stage=self.stage, success=True, data=data)
            prepared = run_script_stage(
                plan=stage_input.plan,
                session_id=stage_input.session_id,
                cfg=stage_input.cfg,
                prompt_cache=stage_input.prompt_cache,
                script_draft=stage_input.script_draft,
            )
            if stage_input.script_only:
                data = {key: prepared[key] for key in (
                    "script_prepared", "audio_pending", "script_sha256", "narrative_contract")}
                return StageOutput(stage=self.stage, success=True, data=data)
            plan = stage_input.plan
            session_id = stage_input.session_id
            cfg = stage_input.cfg
            planner_brief = prepared["planner_brief"]
            storyboard_outline = prepared["storyboard_outline"]
            handoff_notes = prepared["handoff_notes"]
            timing_manifest = audio_stage.synthesize_and_build_timing(
                plan=plan,
                session_id=session_id,
                storyboard_outline=storyboard_outline,
                handoff_notes=handoff_notes,
                cfg=cfg,
            )
            timing_manifest["script_sha256"] = prepared["script_sha256"]
            timing_path = Path(plan.runtime_layout.project_context_dir) / "timing_manifest.json"
            timing_path.write_text(json.dumps(timing_manifest, ensure_ascii=False, indent=2), encoding="utf-8")
            if timing_manifest:
                for seg_id, seg_timing in timing_manifest.get("segments", {}).items():
                    if seg_id in handoff_notes:
                        handoff_notes[seg_id]["duration_seconds"] = seg_timing["duration_seconds"]
            complete_task(plan, session_id, "plan.storyboard", "coordinator")
            data = {
                "planner_brief": planner_brief,
                "storyboard_outline": storyboard_outline,
                "handoff_notes": handoff_notes,
            }
            return StageOutput(stage=self.stage, success=True, data=data)
        except Exception as exc:  # pragma: no cover - defensive fallback
            return StageOutput(
                stage=self.stage,
                success=False,
                error=classify_failure(exc),
                detail=str(exc),
            )

class DispatchRunner:
    name = "dispatch"
    stage = PipelineStage.DISPATCH
    task_ids = ()

    def run(self, stage_input: StageInput) -> StageOutput:
        from manimind.stages.dispatch import run_dispatch_stage
        from manimind import role_executor

        try:
            data = run_dispatch_stage(
                plan=stage_input.plan,
                session_id=stage_input.session_id,
                call_role=role_executor.call_json_role,
                segment_id=stage_input.segment_id,
            )
            return StageOutput(stage=self.stage, success=True, data=data)
        except Exception as exc:  # pragma: no cover - defensive fallback
            return StageOutput(
                stage=self.stage,
                success=False,
                error=classify_failure(exc),
                detail=str(exc),
            )

class ReviewRunner:
    name = "review"
    stage = PipelineStage.REVIEW
    task_ids = ("review.outputs",)

    def run(self, stage_input: StageInput) -> StageOutput:
        from manimind.stages.review import run_review_stage
        from manimind import role_executor

        try:
            data = run_review_stage(
                plan=stage_input.plan,
                session_id=stage_input.session_id,
                cfg=stage_input.cfg,
                prompt_cache=stage_input.prompt_cache,
                call_role=role_executor.call_json_role,
            )
            return StageOutput(stage=self.stage, success=True, data=data)
        except Exception as exc:  # pragma: no cover - defensive fallback
            return StageOutput(
                stage=self.stage,
                success=False,
                error=classify_failure(exc),
                detail=str(exc),
            )

class PostProduceRunner:
    name = "post_produce"
    stage = PipelineStage.POST_PRODUCE
    task_ids = ("post_produce.outputs",)

    def run(self, stage_input: StageInput) -> StageOutput:
        from manimind.post_produce import finalize_delivery
        try:
            data = finalize_delivery(
                plan=stage_input.plan,
                session_id=stage_input.session_id,
            )
            return StageOutput(stage=self.stage, success=True, data=data)
        except Exception as exc:  # pragma: no cover - defensive fallback
            return StageOutput(
                stage=self.stage,
                success=False,
                error=classify_failure(exc),
                detail=str(exc),
            )

class PackageRunner:
    """保留旧组件协议；正式生产由 Graph 调用 run_delivery_stage。"""

    name = "package"
    stage = PipelineStage.PACKAGE
    task_ids = ("package.delivery",)

    def run(self, stage_input: StageInput) -> StageOutput:
        from manimind.post_produce import finalize_delivery
        try:
            data = finalize_delivery(
                plan=stage_input.plan,
                session_id=stage_input.session_id,
            )
            return StageOutput(stage=self.stage, success=True, data=data)
        except Exception as exc:  # pragma: no cover - defensive fallback
            return StageOutput(
                stage=self.stage,
                success=False,
                error=classify_failure(exc),
                detail=str(exc),
            )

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


def return_legacy_review(
    plan: ProjectPlan,
    session_id: str,
    *,
    reason: str | None = None,
    must_fix: str | None = None,
    should_keep: str | None = None,
    prompt_patch: str | None = None,
    target_roles: list[str] | None = None,
) -> dict[str, Any]:
    """Exercise the retired per-role return protocol in legacy component tests."""
    return_payload = {
        "reason": reason or "manual return",
        "must_fix": must_fix or "",
        "should_keep": should_keep or "",
        "prompt_patch": prompt_patch or "",
        "target_roles": target_roles or ["coordinator", "reviewer"],
    }
    return_paths = persist_human_review_return(
        plan=plan,
        session_id=session_id,
        payload=return_payload,
    )
    snapshot_path = _snapshot_success_outputs(
        plan=plan,
        session_id=session_id,
        target_roles=return_payload["target_roles"],
    )
    reset_tasks = _reset_tasks_for_return(
        plan=plan,
        session_id=session_id,
        target_roles=return_payload["target_roles"],
    )
    persist_agent_message(
        plan=plan,
        session_id=session_id,
        event_type=EventType.REVIEW_DECISION,
        role_id="human_reviewer",
        stage=PipelineStage.REVIEW,
        task_id="review.outputs",
        payload={
            "decision": "return",
            "reason": return_payload["reason"],
        },
    )
    return {
        "decision": "return",
        "snapshot_path": snapshot_path,
        "reset_tasks": reset_tasks,
        **return_paths,
    }


def _snapshot_success_outputs(
    *,
    plan: ProjectPlan,
    session_id: str,
    target_roles: list[str],
) -> str:
    safe_session = sanitize_identifier(session_id)
    review_return_dir = (
        Path(plan.runtime_layout.session_context_root)
        / safe_session
        / "review-returns"
    )
    review_return_dir.mkdir(parents=True, exist_ok=True)
    snapshot_path = review_return_dir / f"{datetime.now().strftime('%Y%m%dT%H%M%S')}-success-snapshot.json"

    records: list[dict[str, Any]] = []
    targeted = set(target_roles)
    for task in plan.execution_tasks:
        if task.status != TaskStatus.COMPLETED:
            continue
        if task.owner_role in targeted:
            continue
        available_outputs: list[str] = []
        for key in task.required_outputs:
            if has_output_key(plan, session_id, key):
                available_outputs.append(str(output_path_for_key(plan, session_id, key)))
        records.append(
            {
                "task_id": task.id,
                "owner_role": task.owner_role,
                "status": task.status.value,
                "output_files": available_outputs,
            }
        )
    snapshot_path.write_text(
        json.dumps(
            {
                "project_id": plan.project_id,
                "session_id": safe_session,
                "target_roles": target_roles,
                "records": records,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return str(snapshot_path)


def _reset_tasks_for_return(
    *,
    plan: ProjectPlan,
    session_id: str,
    target_roles: list[str],
) -> list[str]:
    target_role_set = {item.strip() for item in target_roles if item.strip()}
    if not target_role_set:
        target_role_set = {"coordinator", "reviewer"}

    selected: set[str] = {
        task.id
        for task in plan.execution_tasks
        if task.owner_role in target_role_set
    }
    selected.update({"review.outputs", "post_produce.outputs", "package.delivery"})

    changed = True
    while changed:
        changed = False
        for task in plan.execution_tasks:
            if task.id in selected:
                continue
            if any(blocker in selected for blocker in task.blocked_by):
                selected.add(task.id)
                changed = True

    reset_ids: list[str] = []
    for task_id in sorted(selected):
        task = next(task for task in plan.execution_tasks if task.id == task_id)
        if task.status == TaskStatus.PENDING and task.blocked_reason is None:
            continue
        from_status = task.status.value
        task.status = TaskStatus.PENDING
        task.blocked_reason = None
        task.blocked_at = None
        mutation = {
            "success": True,
            "task_id": task_id,
            "from_status": from_status,
            "to_status": TaskStatus.PENDING.value,
            "reason": "reset_after_human_return",
            "verification_nudge_needed": False,
        }
        persist_task_update(plan=plan, session_id=session_id, mutation=mutation)
        reset_ids.append(task_id)
    return reset_ids
