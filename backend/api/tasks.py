"""任务查询与推进接口。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from manimind.models import TaskStatus
from manimind.runtime_store import load_execution_task_snapshot

from .common import build_plan_from_manifest_payload

router = APIRouter()


class TaskUpdateRequest(BaseModel):
    manifest: dict[str, Any]
    task_id: str
    status: TaskStatus
    actor_role: str
    session_id: str = Field(default="manual-session")


class TaskListRequest(BaseModel):
    manifest: dict[str, Any]


@router.post("/tasks")
def list_tasks(request: TaskListRequest) -> dict[str, Any]:
    plan = build_plan_from_manifest_payload(request.manifest)
    load_execution_task_snapshot(plan)
    return {
        "project_id": plan.project_id,
        "current_stage": plan.current_stage.value,
        "execution_tasks": [task.to_dict() for task in plan.execution_tasks],
    }


@router.post("/tasks/update")
def update_task(request: TaskUpdateRequest) -> dict[str, Any]:
    raise HTTPException(status_code=409,detail='production_commands_required')
