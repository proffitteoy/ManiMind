"""流程执行接口。"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, field_validator

from manimind.bootstrap import repo_root, sanitize_identifier
from manimind.production_control import advance as run_to_review
from manimind.post_produce import finalize_delivery
from manimind.stage_orchestrator import rerun as rerun_stage
from manimind.trace_store import query_traces

from .common import build_plan_from_manifest_payload, resolve_manifest_payload

router = APIRouter()


class ProductionCommandRequest(BaseModel):
    action: str
    checkpoint_id: str | None
    target_version: str
    session_id: str = 'manual-session'
    payload: dict[str, Any] = Field(default_factory=dict)

    @field_validator('payload')
    @classmethod
    def reject_reserved_payload_keys(cls, value: dict[str, Any]) -> dict[str, Any]:
        reserved = {'plan', 'action', 'checkpoint_id', 'target_version', 'session_id', 'source_manifest',
                    'decision', '_automatic'}
        collisions = reserved.intersection(value)
        if collisions:
            raise ValueError('reserved_command_payload_keys:' + ','.join(sorted(collisions)))
        return value


@router.get('/{project_id}/production')
def get_production(project_id: str) -> dict:
    from .common import plan_for_project
    from manimind.production_control import status
    return status(plan_for_project(project_id))


@router.get('/{project_id}/production/migration-preview')
def preview_production_migration(project_id: str) -> dict:
    from .common import plan_for_project
    from manimind.production_control import migration_preview
    return migration_preview(plan_for_project(project_id))


@router.post('/{project_id}/production/commands')
def production_command(project_id: str, request: ProductionCommandRequest) -> dict:
    from .common import plan_for_project
    from manimind.production_control import command
    try:
        return command(plan_for_project(project_id),action=request.action,
            checkpoint_id=request.checkpoint_id,target_version=request.target_version,
            session_id=request.session_id,**request.payload)
    except (RuntimeError,ValueError,OSError) as exc:
        from manimind.execution_control import redact_log
        raise HTTPException(status_code=409,detail=redact_log(str(exc))) from exc


class RunToReviewRequest(BaseModel):
    manifest: dict[str, Any] | None = None
    manifest_path: str | None = None
    session_id: str = Field(default="manual-session")


class FinalizeRequest(BaseModel):
    manifest: dict[str, Any] | None = None
    manifest_path: str | None = None
    session_id: str = Field(default="manual-session")
    tts_provider: str | None = Field(default=None, description='已退役；交付仅复用锁定音轨。')


class RerunRequest(BaseModel):
    manifest: dict[str, Any] | None = None
    manifest_path: str | None = None
    session_id: str = Field(default="manual-session")
    runner_name: str
    segment_id: str | None = None
    shot_id: str | None = None


class TraceQueryRequest(BaseModel):
    manifest: dict[str, Any] | None = None
    manifest_path: str | None = None
    session_id: str = Field(default="manual-session")
    stage: str | None = None
    role: str | None = None
    failed_only: bool = False


@router.post("/run-to-review")
def execute_run_to_review(request: RunToReviewRequest) -> dict[str, Any]:
    payload = resolve_manifest_payload(
        manifest=request.manifest,
        manifest_path=request.manifest_path,
    )
    plan = build_plan_from_manifest_payload(payload)
    source_manifest = request.manifest_path or "api_payload"
    try:
        result = run_to_review(
            plan=plan,
            session_id=request.session_id,
            source_manifest=source_manifest,
        )
    except (RuntimeError,ValueError,OSError) as exc:
        from manimind.failure import failure_summary
        raise HTTPException(status_code=409, detail=failure_summary(exc)['message']) from exc
    return {
        "result": result,
        "project_id": plan.project_id,
        "current_stage": result["current_stage"],
        "execution_tasks": result["task_results"],
    }


@router.post("/finalize")
def execute_finalize(request: FinalizeRequest) -> dict[str, Any]:
    if request.tts_provider is not None:
        raise HTTPException(status_code=400, detail=('finalize_tts_provider_retired:交付复用锁定音轨；'
            '请在音频阶段前配置 MANIMIND_TTS_PROVIDER'))
    payload = resolve_manifest_payload(
        manifest=request.manifest,
        manifest_path=request.manifest_path,
    )
    plan = build_plan_from_manifest_payload(payload)
    from manimind.production_control import ensure_control, status
    ensure_control(plan)
    try:
        result = finalize_delivery(
            plan=plan,
            session_id=request.session_id,
            tts_provider=request.tts_provider,
        )
    except (RuntimeError,ValueError,OSError) as exc:
        from manimind.failure import failure_summary
        raise HTTPException(status_code=409, detail=failure_summary(exc)['message']) from exc
    current = status(plan)
    return {
        "result": result,
        "project_id": plan.project_id,
        "current_stage": current["current_stage"],
        "execution_tasks": current["task_results"],
    }


@router.post("/rerun")
def execute_rerun(request: RerunRequest) -> dict[str, Any]:
    payload = resolve_manifest_payload(
        manifest=request.manifest,
        manifest_path=request.manifest_path,
    )
    plan = build_plan_from_manifest_payload(payload)
    source_manifest = request.manifest_path or "api_payload"
    try:
        result = rerun_stage(
            plan=plan,
            session_id=request.session_id,
            source_manifest=source_manifest,
            runner_name=request.runner_name,
            segment_id=request.segment_id,
            shot_id=request.shot_id,
        )
    except (RuntimeError, ValueError, PermissionError) as exc:
        from manimind.failure import failure_summary
        raise HTTPException(status_code=409, detail=failure_summary(exc)['message']) from exc
    return {
        "result": result,
        "project_id": plan.project_id,
        "current_stage": result["current_stage"],
        "execution_tasks": result["task_results"],
    }


@router.post("/trace")
def execute_trace_query(request: TraceQueryRequest) -> dict[str, Any]:
    payload = resolve_manifest_payload(
        manifest=request.manifest,
        manifest_path=request.manifest_path,
    )
    plan = build_plan_from_manifest_payload(payload)
    traces = query_traces(
        plan=plan,
        session_id=request.session_id,
        stage=request.stage,
        role=request.role,
        failed_only=request.failed_only,
    )
    return {
        "project_id": plan.project_id,
        "session_id": request.session_id,
        "total": len(traces),
        "items": traces,
    }


@router.post('/production/status')
def production_status(request: RunToReviewRequest) -> dict:
    from manimind.production_control import status
    payload = resolve_manifest_payload(manifest=request.manifest,manifest_path=request.manifest_path)
    return status(build_plan_from_manifest_payload(payload))


@router.post('/production/work-plan')
def production_work_plan(request: RunToReviewRequest) -> dict:
    from manimind.production_control import full_work_list
    payload = resolve_manifest_payload(manifest=request.manifest,manifest_path=request.manifest_path)
    return full_work_list(build_plan_from_manifest_payload(payload))


class TimelineRequest(RunToReviewRequest):
    segment_id: str
    sentences: list[dict]
    bookmarks: list[dict] = Field(default_factory=list)
    confirmed: bool = False


@router.post('/production/timeline')
def production_timeline(request: TimelineRequest) -> dict:
    from manimind.production_control import save_timeline
    payload = resolve_manifest_payload(manifest=request.manifest,manifest_path=request.manifest_path)
    try:
        return save_timeline(build_plan_from_manifest_payload(payload),request.segment_id,
                             request.sentences,request.bookmarks,request.confirmed)
    except (ValueError,RuntimeError) as exc:
        raise HTTPException(status_code=409,detail=str(exc)) from exc


@router.get("/{project_id}/events/stream")
async def event_stream(
    project_id: str,
    session_id: str = "manual-session",
) -> StreamingResponse:
    """SSE endpoint：推送项目事件流。"""
    safe_project_id = sanitize_identifier(project_id)
    safe_session_id = sanitize_identifier(session_id)

    project_events_path = (
        repo_root() / "runtime" / "projects" / safe_project_id / "events.jsonl"
    )
    session_events_path = (
        repo_root() / "runtime" / "sessions" / safe_session_id / "events.jsonl"
    )

    async def generate():
        last_project_pos = 0
        last_session_pos = 0

        while True:
            new_events = []

            if project_events_path.exists():
                content = project_events_path.read_text(encoding="utf-8")
                if len(content) > last_project_pos:
                    new_lines = content[last_project_pos:].strip().splitlines()
                    last_project_pos = len(content)
                    for line in new_lines:
                        if line.strip():
                            try:
                                new_events.append(json.loads(line))
                            except json.JSONDecodeError:
                                pass

            if session_events_path.exists():
                content = session_events_path.read_text(encoding="utf-8")
                if len(content) > last_session_pos:
                    new_lines = content[last_session_pos:].strip().splitlines()
                    last_session_pos = len(content)
                    for line in new_lines:
                        if line.strip():
                            try:
                                new_events.append(json.loads(line))
                            except json.JSONDecodeError:
                                pass

            for event in new_events:
                yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"

            await asyncio.sleep(2)

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
