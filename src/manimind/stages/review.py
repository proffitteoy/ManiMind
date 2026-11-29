"""独立审核业务及兼容 reviewer runner。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..artifact_store import (
    load_plan_context,
    load_summarize_context,
    output_path_for_key,
    require_output_payload,
)
from ..contract_store import coerce_str_list, required_fields_for_role
from ..context_assembly import PromptSectionCache
from ..failure import classify_failure
from ..llm_client import LLMRequestError, LLMRuntimeConfig
from ..models import EventType, PipelineStage, ProjectPlan, TaskStatus
from ..prompt_system import reviewer_recipe
from ..runtime_store import persist_agent_message, persist_task_update
from ..task_board import update_execution_task_status
from . import StageInput, StageOutput


def _field_has_value(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, tuple, set, dict)):
        return bool(value)
    return True


def _required_field_checks(
    role_id: str,
    payload: dict[str, Any],
    source: str,
) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []
    for field in required_fields_for_role(role_id):
        present = _field_has_value(payload.get(field))
        checks.append(
            {
                "name": f"{role_id}.{field}",
                "source": source,
                "status": "ok" if present else "missing",
            }
        )
    return checks


def _build_schema_evidence_checks(
    plan_context: dict[str, Any],
    render_evidence: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    if plan_context.get('shots'):
        expected={s['shot_id'] for s in plan_context['shots']}
        actual={e['segment_id'] for e in render_evidence}
        return [{'name':'independent_shot_reference_coverage','source':'measured_shot_view',
                 'status':'ok' if expected==actual and len(expected)==len(plan_context['shots']) else 'missing'}]
    planner_brief = plan_context.get("planner_brief")
    if not isinstance(planner_brief, dict):
        planner_brief = {}
    storyboard_master = plan_context.get("storyboard_master")
    if not isinstance(storyboard_master, dict):
        storyboard_master = {}
    coordinator_payload = {
        "script_outline": plan_context.get("storyboard_outline"),
        "storyboard_master": storyboard_master,
        "handoff_notes": plan_context.get("handoff_notes"),
    }

    checks: list[dict[str, Any]] = []
    checks.extend(
        _required_field_checks(
            role_id="planner",
            payload=planner_brief,
            source="planner_brief",
        )
    )
    checks.extend(
        _required_field_checks(
            role_id="coordinator",
            payload=coordinator_payload,
            source="storyboard_and_handoff",
        )
    )
    checks.append(
        {
            "name": "dispatch.render_evidence",
            "source": "review_evidence",
            "status": "ok" if len(render_evidence) > 0 else "missing",
            "actual_count": len(render_evidence),
        }
    )
    return checks


def _merge_evidence_checks(
    schema_checks: list[dict[str, Any]],
    reviewer_checks: Any,
) -> list[dict[str, Any]]:
    merged: list[dict[str, Any]] = list(schema_checks)
    if not isinstance(reviewer_checks, list):
        return merged
    for item in reviewer_checks:
        if isinstance(item, dict):
            merged.append(item)
    return merged


def _review_render_evidence(evidence: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep every OCR text state without duplicating per-word boxes per second."""
    import hashlib
    result = []
    for entry in evidence:
        metadata = dict(entry.get('metadata', {}))
        quality = dict(metadata.get('visual_quality', {}))
        samples = quality.pop('samples', [])
        if samples:
            timeline = []
            for sample in samples:
                value = '\n'.join(line['text'] for line in sample.get('lines', []))
                if timeline and timeline[-1]['text'] == value:
                    timeline[-1]['end_seconds'] = sample.get('time_seconds')
                    timeline[-1]['sample_count'] += 1
                else:
                    timeline.append({'start_seconds':sample.get('time_seconds'),
                        'end_seconds':sample.get('time_seconds'),'sample_count':1,'text':value})
            worst = max(range(len(samples)), key=lambda i:samples[i].get('text_units', 0))
            representatives = sorted({0, len(samples)//2, len(samples)-1, worst})
            quality.update(sample_count=len(samples), ocr_text_timeline=timeline,
                missing_timestamp_count=sum(s.get('time_seconds') is None for s in samples),
                maximum_text_units=max(s.get('text_units', 0) for s in samples),
                maximum_small_word_count=max(s.get('small_word_count', 0) for s in samples),
                samples=[samples[i] for i in representatives],
                review_representation='All sampled OCR text states; full boxes for opening, midpoint, ending and worst text load. Complete report remains locally bound.')
            report = Path(quality.get('report_path', ''))
            if report.is_file():
                quality['report_sha256'] = hashlib.sha256(report.read_bytes()).hexdigest()
            metadata['visual_quality'] = quality
        files = entry.get('artifact_files', [])
        result.append({**entry, 'metadata':metadata, 'artifact_file_count':len(files),
            'artifact_files':[p for p in files if Path(p).suffix.lower() not in {'.png','.jpg','.jpeg'}]})
    return result


def _render_source_evidence(plan: ProjectPlan, evidence: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Read current generated source for semantic review, bounded to outputs."""
    import hashlib
    root = Path(plan.runtime_layout.output_dir).resolve()
    sources, seen = [], set()
    for entry in evidence:
        for name in entry.get('artifact_files', []):
            path = Path(name).resolve()
            if path.suffix.lower() not in {'.html', '.svg', '.py'}:
                continue
            if not path.is_relative_to(root):
                raise ValueError('render_source_outside_output_dir')
            identity = (entry.get('segment_id'), str(path))
            if identity in seen:
                continue
            seen.add(identity)
            raw = path.read_bytes()
            source = raw.decode('utf-8-sig')
            sources.append({'segment_id':entry.get('segment_id'), 'path':str(path),
                'sha256':hashlib.sha256(raw).hexdigest(), 'character_count':len(source),
                'text':source[:30000], 'truncated':len(source)>30000})
    return sources


def run_review_stage(
    *,
    plan: ProjectPlan,
    session_id: str,
    cfg: LLMRuntimeConfig,
    prompt_cache: PromptSectionCache,
    call_role,
) -> dict[str, Any]:
    from ..production_quality import require_current_production
    from ..swiss_production import skill_context, shot_review_evidence
    require_current_production(plan, session_id)
    summarize_context = load_summarize_context(plan, session_id)
    plan_context = load_plan_context(plan, session_id)
    review_evidence_payload = require_output_payload(
        plan, session_id, f"{plan.project_id}.review.evidence"
    )
    render_evidence = review_evidence_payload.get("render_evidence")
    if not isinstance(render_evidence, list):
        render_evidence = []
    render_evidence = [item for item in render_evidence if isinstance(item, dict)]
    from ..artifact_store import review_input_bindings

    bindings = review_input_bindings(plan, session_id)
    schema_evidence_checks = _build_schema_evidence_checks(plan_context, render_evidence)
    script_version = require_output_payload(plan, session_id, f'{plan.project_id}.narration.script')
    from ..review_evidence import review_units, audit_visual_units, compact_final_payload
    units = review_units(plan,render_evidence,script_version)
    unit_audits = audit_visual_units(plan,session_id,cfg,units,call_role)
    reviewer_payload = compact_final_payload(plan,script_version,render_evidence,unit_audits)
    reviewer_payload['research_summary'] = summarize_context['research_summary']
    reviewer_payload['schema_evidence_checks'] = schema_evidence_checks
    review_error: str | None = None
    try:
        review_draft, review_meta = call_role(
            cfg=cfg,
            plan=plan,
            session_id=session_id,
            role_id="reviewer",
            stage=PipelineStage.REVIEW,
            task_id="review.outputs",
            recipe=reviewer_recipe(),
            payload=reviewer_payload,
            prompt_cache=prompt_cache,
        )
    except LLMRequestError as exc:
        if str(exc) not in {'model_output_not_json_object', 'empty_output_text'}:
            raise
        review_error = str(exc)
        # The shared harness has already supplied the actual output and errors
        # on every correction. Do not start a second, feedback-free retry here.
        review_draft = {}
        review_meta = {'endpoint':'fallback','role_id':'reviewer','route':'fallback',
                       'provider':'local','model':'fallback','request':exc.metadata}
    if not isinstance(review_draft, dict):
        review_draft = {}
    review_draft['swiss_shot_checks'] = [a['swiss_check'] for a in unit_audits if a.get('swiss_check')]
    from ..swiss_production import require_swiss_review
    try:
        require_swiss_review(review_draft.get('swiss_shot_checks'), render_evidence)
        swiss_status, swiss_reason = 'ok', 'per-shot card-wall evidence present'
    except ValueError as exc:
        swiss_status, swiss_reason = 'block', str(exc)
    schema_evidence_checks.append({'name':'swiss.shot_review', 'status':swiss_status,
                                   'source':'swiss_shot_checks', 'reason':swiss_reason})
    evidence_checks = _merge_evidence_checks(
        schema_checks=schema_evidence_checks,
        reviewer_checks=review_draft.get("evidence_checks"),
    )
    draft_payload = {
        "summary": str(review_draft.get("summary") or "").strip()
        or "AI reviewer draft generated. Awaiting human approval.",
        "decision": "pending_human_confirmation",
        "risk_notes": coerce_str_list(review_draft.get("risk_notes"), limit=12),
        "must_check": coerce_str_list(review_draft.get("must_check"), limit=12),
        "evidence_checks": evidence_checks,
        "script_quality": review_draft.get("script_quality"),
        "overall_quality": review_draft.get("overall_quality"),
        "dimension_checks": review_draft.get("dimension_checks"),
        "swiss_shot_checks": review_draft.get("swiss_shot_checks"),
        "return_recommendation_if_needed": review_draft.get("return_recommendation_if_needed"),
        "checkpoints": [item.to_dict() for item in plan.review_checkpoints],
        "evidence_path": str(output_path_for_key(plan, session_id, f"{plan.project_id}.review.evidence")),
        "llm_generation": {"meta": review_meta, "error": review_error},
        "input_bindings": bindings,
    }
    if bindings != review_input_bindings(plan,session_id):
        raise ValueError('inputs_changed_during_review')
    persist_agent_message(
        plan=plan,
        session_id=session_id,
        event_type=EventType.REVIEW_DRAFT,
        role_id="reviewer",
        stage=PipelineStage.REVIEW,
        task_id="review.outputs",
        payload=draft_payload,
    )
    review_task = update_execution_task_status(
        plan=plan,
        task_id="review.outputs",
        new_status=TaskStatus.IN_PROGRESS,
        actor_role="human_reviewer",
    )
    persist_task_update(
        plan=plan,
        session_id=session_id,
        mutation={
            "success": review_task.success,
            "task_id": review_task.task_id,
            "from_status": review_task.from_status,
            "to_status": review_task.to_status,
            "reason": review_task.reason,
            "verification_nudge_needed": review_task.verification_nudge_needed,
        },
    )
    return {
        "review_status": review_task.to_status,
        "review_evidence": str(output_path_for_key(plan, session_id, f"{plan.project_id}.review.evidence")),
    }


class ReviewRunner:
    name = "review"
    stage = PipelineStage.REVIEW
    task_ids = ("review.outputs",)

    def run(self, stage_input: StageInput) -> StageOutput:
        from .. import executor as _executor

        try:
            data = run_review_stage(
                plan=stage_input.plan,
                session_id=stage_input.session_id,
                cfg=stage_input.cfg,
                prompt_cache=stage_input.prompt_cache,
                call_role=_executor._call_json_role,
            )
            return StageOutput(stage=self.stage, success=True, data=data)
        except Exception as exc:  # pragma: no cover - defensive fallback
            return StageOutput(
                stage=self.stage,
                success=False,
                error=classify_failure(exc),
                detail=str(exc),
            )

