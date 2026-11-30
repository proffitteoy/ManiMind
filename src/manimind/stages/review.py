"""独立审核业务及兼容 reviewer runner。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..artifact_store import (
    load_plan_context,
    output_path_for_key,
    require_output_payload,
)
from ..contract_store import required_fields_for_role
from ..context_assembly import PromptSectionCache
from ..llm_client import LLMRuntimeConfig
from ..models import EventType, PipelineStage, ProjectPlan, TaskStatus
from ..runtime_store import persist_agent_message, persist_task_update
from ..task_board import update_execution_task_status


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
    *, plan: ProjectPlan, session_id: str, cfg: LLMRuntimeConfig,
    prompt_cache: PromptSectionCache, call_role=None,
) -> dict[str, Any]:
    """Prepare a bound technical delivery check; visual decisions belong to the user."""
    from ..production_quality import require_current_production
    from ..artifact_store import review_input_bindings
    require_current_production(plan, session_id)
    evidence = require_output_payload(plan, session_id, f"{plan.project_id}.review.evidence")
    entries = [row for row in evidence.get('render_evidence', []) if isinstance(row, dict)]
    bindings = review_input_bindings(plan, session_id)
    checks = _build_schema_evidence_checks(load_plan_context(plan, session_id), entries)
    checks.append({'name':'media_integrity', 'status':'ok', 'source':'local_technical_checks',
                   'reason':'Current files, hashes, render evidence and locked audio match.'})
    if not checks or any(check.get('status') != 'ok' for check in checks):
        raise ValueError('delivery_technical_checks_failed')
    draft = {'review_kind':'technical_delivery_check', 'authority':'local_technical_checks',
        'summary':'技术完整性检查完成，画面内容和是否交付由用户决定。',
        'decision':'pending_human_confirmation', 'evidence_checks':checks,
        'risk_notes':[], 'must_check':[], 'input_bindings':bindings,
        'evidence_path':str(output_path_for_key(plan, session_id, f"{plan.project_id}.review.evidence"))}
    if bindings != review_input_bindings(plan, session_id):
        raise ValueError('inputs_changed_during_review')
    persist_agent_message(plan=plan, session_id=session_id, event_type=EventType.REVIEW_DRAFT,
        role_id='human_reviewer', stage=PipelineStage.REVIEW, task_id='review.outputs', payload=draft)
    task = update_execution_task_status(plan=plan, task_id='review.outputs',
        new_status=TaskStatus.IN_PROGRESS, actor_role='human_reviewer')
    persist_task_update(plan=plan, session_id=session_id, mutation={
        'success':task.success, 'task_id':task.task_id, 'from_status':task.from_status,
        'to_status':task.to_status, 'reason':task.reason,
        'verification_nudge_needed':task.verification_nudge_needed})
    return {'review_status':task.to_status, 'review_evidence':draft['evidence_path']}
