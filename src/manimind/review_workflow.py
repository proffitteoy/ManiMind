"""人工审核闭环。"""

from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import sys
from typing import Any

from .bootstrap import sanitize_identifier
from .artifact_store import has_output_key, review_input_bindings, write_output_key
from .models import EventType, PipelineStage, ProjectPlan, TaskStatus
from .runtime_store import (
    load_execution_task_snapshot,
    persist_agent_message,
    persist_task_update,
)
from .task_board import update_execution_task_status


def _log_review(session_id: str, step: str, message: str) -> None:
    raw = os.environ.get("MANIMIND_PROGRESS_LOG", "1").strip().lower()
    if raw in {"0", "false", "off", "no"}:
        return
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(
        f"[manimind][{stamp}][session={session_id}][review-{step}] {message}",
        file=sys.stderr,
        flush=True,
    )


def require_current_review_draft(plan: ProjectPlan, session_id: str) -> dict[str, Any]:
    """Validate technical delivery evidence; an AI opinion cannot veto the user."""
    load_execution_task_snapshot(plan)
    review_task = _task_by_id(plan, 'review.outputs')
    if (review_task.status not in {TaskStatus.IN_PROGRESS, TaskStatus.COMPLETED}
            or any(_task_by_id(plan, blocker).status != TaskStatus.COMPLETED
                   for blocker in review_task.blocked_by)):
        raise RuntimeError('review_not_ready:rerun_review')
    events = Path(plan.runtime_layout.session_context_root)/sanitize_identifier(session_id)/'events.jsonl'
    draft = None
    if events.is_file():
        for line in events.read_text(encoding='utf-8').splitlines():
            event = json.loads(line)
            if (event.get('event') == EventType.REVIEW_DRAFT.value
                    and event.get('project_id') == plan.project_id
                    and event.get('task_id') == 'review.outputs'
                    and event.get('payload', {}).get('review_kind') == 'technical_delivery_check'):
                draft = event['payload']
    if not isinstance(draft, dict) or not draft.get('input_bindings'):
        raise RuntimeError('review_draft_required:rerun_review')
    checks = draft.get('evidence_checks', [])
    if not checks or any(not isinstance(check, dict) or check.get('status') != 'ok' for check in checks):
        raise RuntimeError('review_evidence_checks_failed')
    if review_input_bindings(plan, session_id) != draft['input_bindings']:
        raise RuntimeError('review_inputs_changed:rerun_review')
    from .production_quality import require_current_production
    require_current_production(plan, session_id)
    return draft


def apply_human_review_decision(
    plan: ProjectPlan,
    session_id: str,
    *,
    decision: str,
    reason: str | None = None,
    must_fix: str | None = None,
    should_keep: str | None = None,
    prompt_patch: str | None = None,
    target_roles: list[str] | None = None,
    checkpoint: str | None = None,
    segment_id: str | None = None,
    shot_id: str | None = None,
    binding: str | None = None,
    timing_only: bool = False,
    listening_checks: dict | None = None,
) -> dict[str, Any]:
    """应用人工审核决定：approve 或 return。"""
    from .production_control import decide
    return decide(
        plan, session_id, decision=decision, checkpoint=checkpoint,
        reason=reason or must_fix or '', segment_id=segment_id, shot_id=shot_id,
        binding=binding, timing_only=timing_only, listening_checks=listening_checks,
    )


def _record_final_approval(
    plan: ProjectPlan,
    session_id: str,
    *,
    reason: str | None = None,
) -> dict[str, Any]:
    """Record a final approval already admitted by the production Graph."""
    _log_review(session_id, "decision", "received decision=approve")
    draft = require_current_review_draft(plan, session_id)
    bindings = draft["input_bindings"]
    _log_review(session_id, "approve", "writing review report")
    report_path = write_output_key(
        plan=plan,
        session_id=session_id,
        key=f"{plan.project_id}.review.report",
        payload={
            "project_id": plan.project_id,
            "decision": "approved",
            "reason": reason or "approved by human reviewer",
            "check_result": "pass",
            "authority": "user_decision",
            "review_session_id": sanitize_identifier(session_id),
            "input_bindings": bindings,
        },
    )
    persist_agent_message(
        plan=plan,
        session_id=session_id,
        event_type=EventType.REVIEW_DECISION,
        role_id="human_reviewer",
        stage=PipelineStage.REVIEW,
        task_id="review.outputs",
        payload={
            "decision": "approved",
            "reason": reason or "approved",
        },
    )
    result = update_execution_task_status(
        plan=plan,
        task_id="review.outputs",
        new_status=TaskStatus.COMPLETED,
        actor_role="human_reviewer",
        output_checker=lambda key: has_output_key(plan, session_id, key),
    )
    persist_task_update(
        plan=plan,
        session_id=session_id,
        mutation={
            "success": result.success,
            "task_id": result.task_id,
            "from_status": result.from_status,
            "to_status": result.to_status,
            "reason": result.reason,
            "verification_nudge_needed": result.verification_nudge_needed,
        },
    )
    if not result.success:
        raise RuntimeError(f"review_complete_failed:{result.reason}")
    _log_review(session_id, "approve", "review.outputs completed")
    return {
        "decision": "approved",
        "review_report": str(report_path),
        "review_task_status": result.to_status,
    }



def _task_by_id(plan: ProjectPlan, task_id: str):
    for task in plan.execution_tasks:
        if task.id == task_id:
            return task
    raise KeyError(f"unknown_task:{task_id}")
