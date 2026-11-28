"""执行器：推进主链路到审核阶段，并产出真实 worker 资产。"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, replace
from datetime import datetime, timezone
import json
import hashlib
import math
import os
from pathlib import Path
import re
import sys
import time
from typing import Any
from uuid import uuid4

from .artifact_store import has_output_key, output_path_for_key, write_output_key
from .bootstrap import sanitize_identifier
from .contract_store import (
    load_contract_for_role,
    planner_segment_priority_fields,
    required_fields_for_role,
    validate_role_output,
)
from .context_assembly import PromptSectionCache
from .failure import classify_failure
from .execution_control import bounded_map, worker_limit
from .ingest import concatenate_documents, load_source_documents
from .llm_client import (
    LLMRequestError,
    LLMRuntimeConfig,
    generate_json_for_role,
    load_llm_runtime_config,
)
from .models import EventType, ExecutionTask, PipelineStage, ProjectPlan, TaskStatus
from .ownership import ensure_role_can_write_key
from .prompt_system import (
    PromptRecipe,
    build_prompt_bundle,
    coordinator_recipe,
    explorer_recipe,
    lead_summary_recipe,
    planner_recipe,
    reviewer_recipe,
)
from .runtime_store import (
    load_execution_task_snapshot,
    persist_agent_message,
    persist_context_packet,
    persist_plan_snapshot,
    persist_task_update,
)
from .task_board import update_execution_task_status
from .trace_store import LLMTrace, persist_llm_trace
from .worker_adapters import WorkerExecutionError, render_with_worker


def _log_progress(session_id: str, step: str, message: str) -> None:
    raw = os.environ.get("MANIMIND_PROGRESS_LOG", "1").strip().lower()
    if raw in {"0", "false", "off", "no"}:
        return
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(
        f"[manimind][{stamp}][session={session_id}][{step}] {message}",
        file=sys.stderr,
        flush=True,
    )


def _extract_formulas(text: str) -> list[str]:
    formulas: list[str] = []
    for match in re.findall(r"\$\$(.+?)\$\$", text, flags=re.DOTALL):
        value = match.strip()
        if value:
            formulas.append(value)
    if formulas:
        return formulas[:16]

    for match in re.findall(r"\$(.+?)\$", text):
        value = match.strip()
        if value:
            formulas.append(value)
    return formulas[:16]


def _clean_glossary_candidate(value: str) -> str:
    candidate = re.sub(r"\s+", " ", value).strip("：:;；,.，。[]()（）{}\"'“”`")
    if len(candidate) < 2 or len(candidate) > 40:
        return ""
    if any(token in candidate for token in ("$$", "\\", "->", "=>")):
        return ""
    return candidate


def _extract_glossary_seeds(source_text: str) -> list[str]:
    candidates: list[str] = []
    normalized = source_text.replace("\r\n", "\n")

    for line in normalized.splitlines():
        if line.lstrip().startswith("###"):
            heading = _clean_glossary_candidate(line.lstrip("# ").strip())
            if heading:
                candidates.append(heading)

    patterns = [
        r"[“\"]([^“”\"\n]{2,40})[”\"]",
        r"\[\[([^\]#]{2,40})(?:#[^\]]*)?\]\]",
        r"\*\*([^*\n]{2,40})\*\*",
    ]
    for pattern in patterns:
        for match in re.findall(pattern, normalized):
            candidate = _clean_glossary_candidate(match)
            if candidate:
                candidates.append(candidate)

    deduped: list[str] = []
    seen: set[str] = set()
    for item in candidates:
        key = item.replace(" ", "").lower()
        if key in seen:
            continue
        seen.add(key)
        deduped.append(item)
        if len(deduped) >= 12:
            break
    return deduped


def _coerce_str_list(value: Any, *, limit: int) -> list[str]:
    if not isinstance(value, list):
        return []
    output: list[str] = []
    for item in value:
        if not isinstance(item, str):
            continue
        stripped = item.strip()
        if not stripped:
            continue
        output.append(stripped)
        if len(output) >= limit:
            break
    return output


def _coerce_str(value: Any, *, default: str = "") -> str:
    if isinstance(value, str):
        stripped = value.strip()
        if stripped:
            return stripped
    return default


def _coerce_positive_int(value: Any, *, default: int) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value if value > 0 else default
    if isinstance(value, float):
        converted = int(value)
        return converted if converted > 0 else default
    if isinstance(value, str):
        stripped = value.strip()
        if stripped.isdigit():
            converted = int(stripped)
            if converted > 0:
                return converted
    return default


def _coerce_formula_catalog(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    output: list[dict[str, Any]] = []
    for item in value:
        if isinstance(item, dict):
            formula = item.get("formula")
            if not isinstance(formula, str) or not formula.strip():
                continue
            output.append(
                {
                    "formula": formula.strip(),
                    "explanation": str(item.get("explanation") or "").strip(),
                    "usage": str(item.get("usage") or "").strip(),
                }
            )
            continue
        if isinstance(item, str) and item.strip():
            output.append(
                {
                    "formula": item.strip(),
                    "explanation": "",
                    "usage": "",
                }
            )
    return output[:16]


def _coerce_summary_text(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        for key in ("text", "summary", "content"):
            candidate = value.get(key)
            if isinstance(candidate, str) and candidate.strip():
                return candidate.strip()
    return ""


def _field_has_value(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, tuple, set, dict)):
        return bool(value)
    return True


def _coerce_list(value: Any) -> list[Any]:
    if isinstance(value, list):
        return value
    if value is None:
        return []
    return [value]


def _coordinator_outline(payload: dict[str, Any]) -> Any:
    """Accept a rich storyboard envelope only when its prose is consistent."""
    outline = payload.get('script_outline')
    if isinstance(outline, dict):
        master = payload.get('storyboard_master')
        rows = master.get('segments') if isinstance(master, dict) else None
        if isinstance(rows, list) and isinstance(outline.get('full_narration'), str):
            joined = ''.join(str(row.get('narration') or row.get('narration_text') or '')
                             for row in rows if isinstance(row, dict))
            if re.sub(r'\s', '', joined) != re.sub(r'\s', '', outline['full_narration']):
                raise ValueError('coordinator_conflicting_narrations')
            return rows
        return outline.get('segments')
    return outline


def _normalize_role_output(
    role_id: str,
    payload: dict[str, Any],
    plan: ProjectPlan,
) -> dict[str, Any]:
    normalized = dict(payload)
    if role_id == "explorer":
        normalized["document_findings"] = _coerce_list(payload.get("document_findings"))
        normalized["formula_candidates"] = _coerce_list(payload.get("formula_candidates"))
        normalized["glossary_candidates"] = _coerce_list(payload.get("glossary_candidates"))
        normalized["story_beats"] = _coerce_list(payload.get("story_beats"))
        normalized["risk_flags"] = _coerce_list(payload.get("risk_flags"))
        normalized["source_highlights"] = _coerce_list(payload.get("source_highlights"))
        return normalized

    if role_id == "lead":
        summary_source = payload.get("research_summary")
        if summary_source is None:
            summary_source = payload.get("summary")
        normalized["research_summary"] = _coerce_summary_text(summary_source)
        normalized["glossary_terms"] = _coerce_str_list(
            payload.get("glossary_terms"),
            limit=32,
        )
        normalized["formula_catalog"] = _coerce_formula_catalog(
            payload.get("formula_catalog")
        )
        normalized["style_guide"] = _coerce_str_list(
            payload.get("style_guide"),
            limit=32,
        )
        return normalized

    if role_id == "planner":
        normalized["segment_priorities"] = _normalize_segment_priorities(
            plan,
            payload.get("segment_priorities"),
        )
        normalized["must_checks"] = _coerce_str_list(payload.get("must_checks"), limit=32)
        normalized["risk_flags"] = _coerce_str_list(payload.get("risk_flags"), limit=32)
        normalized["visual_briefs"] = _coerce_list(payload.get("visual_briefs"))
        normalized["narrative_arc"] = _coerce_str_list(payload.get("narrative_arc"), limit=32)
        return normalized

    if role_id == "coordinator":
        if isinstance(payload.get('full_narration'), str) and payload['full_narration'].strip() and not payload.get('script_outline'):
            from .humanizer import text_outline
            normalized['script_outline'] = text_outline(payload['full_narration'], payload.get('narrative_contract', {}))
            normalized.setdefault('storyboard_master', {})
            normalized.setdefault('handoff_notes', {})
            return normalized
        normalized["script_outline"] = _normalize_storyboard_outline(
            plan,
            _coordinator_outline(payload),
        )
        storyboard_master = payload.get("storyboard_master")
        handoff_notes = payload.get("handoff_notes")
        normalized["storyboard_master"] = storyboard_master if isinstance(storyboard_master, dict) else {}
        normalized["handoff_notes"] = handoff_notes if isinstance(handoff_notes, dict) else {}
        quality_self_check = payload.get("quality_self_check")
        if quality_self_check is not None and not isinstance(quality_self_check, dict):
            normalized["quality_self_check"] = {}
        return normalized

    if role_id == "reviewer":
        normalized["summary"] = _coerce_summary_text(payload.get("summary"))
        normalized["decision"] = _coerce_str(
            payload.get("decision"),
            default="pending_human_confirmation",
        )
        normalized["risk_notes"] = _coerce_str_list(payload.get("risk_notes"), limit=32)
        normalized["must_check"] = _coerce_str_list(payload.get("must_check"), limit=32)
        normalized["evidence_checks"] = _coerce_list(payload.get("evidence_checks"))
        labels={'pass':'ok','fail':'block','unresolved':'missing'}
        for field in ('evidence_checks','continuity_pairs','language_checks'):
            if isinstance(normalized.get(field),list):
                normalized[field]=[{**c,'status':labels.get(c.get('status'),c.get('status'))}
                    if isinstance(c,dict) and isinstance(c.get('status'),str) else c for c in normalized[field]]
        script_quality = payload.get("script_quality")
        if script_quality is not None and not isinstance(script_quality, dict):
            normalized["script_quality"] = {}
        return_recommendation = payload.get("return_recommendation_if_needed")
        if return_recommendation is not None and not isinstance(return_recommendation, dict):
            normalized["return_recommendation_if_needed"] = {}
        return normalized

    return normalized


def _default_storyboard_outline(plan: ProjectPlan) -> list[dict[str, Any]]:
    return [
        {
            "segment_id": segment.id,
            "title": segment.title,
            "goal": segment.goal,
            "narration": segment.narration,
            "modality": segment.modality.value,
            "estimated_seconds": segment.estimated_seconds,
            "formulas": segment.formulas,
            "html_motion_notes": segment.html_motion_notes,
            "scene_beats": [],
            "worker_instructions": {
                "html": "",
                "manim": "",
                "svg": "",
            },
        }
        for segment in plan.segments
    ]


def _normalize_storyboard_outline(
    plan: ProjectPlan,
    candidate_outline: Any,
) -> list[dict[str, Any]]:
    candidate_map: dict[str, dict[str, Any]] = {}
    if isinstance(candidate_outline, list):
        for item in candidate_outline:
            if not isinstance(item, dict):
                continue
            segment_id = item.get("segment_id")
            if isinstance(segment_id, str) and segment_id.strip():
                candidate_map[segment_id.strip()] = item

    merged: list[dict[str, Any]] = []
    for segment in plan.segments:
        item = candidate_map.get(segment.id, {})
        if not isinstance(item, dict):
            item = {}

        raw_narration = item.get('narration') or item.get('narration_text')
        narration = raw_narration if isinstance(raw_narration,str) and raw_narration.strip() else segment.narration

        formulas = _coerce_str_list(item.get("formulas"), limit=10)
        if not formulas:
            formulas = segment.formulas

        motion_notes = _coerce_str_list(item.get("html_motion_notes"), limit=10)
        if not motion_notes:
            motion_notes = segment.html_motion_notes

        worker_instructions = item.get("worker_instructions")
        if not isinstance(worker_instructions, dict):
            worker_instructions = {}

        merged.append(
            {
                "segment_id": segment.id,
                "title": segment.title,
                "goal": segment.goal,
                "narration": narration,
                "modality": segment.modality.value,
                "estimated_seconds": _coerce_positive_int(
                    item.get("estimated_seconds"),
                    default=segment.estimated_seconds,
                ),
                "formulas": formulas,
                "html_motion_notes": motion_notes,
                "purpose": _coerce_str(item.get("purpose")),
                "input_state": _coerce_str(item.get("input_state")),
                "input_from": _coerce_str(item.get("input_from")),
                "output_state": _coerce_str(item.get("output_state")),
                "hook_sentence": _coerce_str(item.get("hook_sentence")),
                "bridge_to_next": _coerce_str(item.get("bridge_to_next")),
                "visual_beats": item.get("visual_beats") if isinstance(item.get("visual_beats"), list) else [],
                "scene_beats": _coerce_str_list(item.get("scene_beats"), limit=10),
                "worker_instructions": {
                    "html": str(worker_instructions.get("html") or "").strip(),
                    "manim": str(worker_instructions.get("manim") or "").strip(),
                    "svg": str(worker_instructions.get("svg") or "").strip(),
                },
            }
        )
    return merged


def _normalize_segment_priorities(
    plan: ProjectPlan,
    value: Any,
) -> list[dict[str, Any]]:
    candidate_map: dict[str, dict[str, Any]] = {}
    if isinstance(value, list):
        for item in value:
            if not isinstance(item, dict):
                continue
            segment_id = item.get("segment_id")
            if isinstance(segment_id, str) and segment_id.strip():
                candidate_map[segment_id.strip()] = item

    schema_fields = set(planner_segment_priority_fields())
    normalized: list[dict[str, Any]] = []
    for segment in plan.segments:
        candidate = candidate_map.get(segment.id, {})
        objective = candidate.get("objective")
        primary_worker = candidate.get("primary_worker_path")
        estimated = candidate.get("estimated_seconds")
        semantic_type = candidate.get("semantic_type")
        cognitive_goal = candidate.get("cognitive_goal")
        why_this_worker = candidate.get("why_this_worker")
        density_level = candidate.get("density_level")
        prerequisites = candidate.get("prerequisites")
        normalized_entry: dict[str, Any] = {
            "segment_id": segment.id,
            "objective": (
                objective.strip()
                if isinstance(objective, str) and objective.strip()
                else segment.goal
            ),
            "primary_worker_path": (
                primary_worker.strip()
                if isinstance(primary_worker, str) and primary_worker.strip()
                else segment.modality.value
            ),
            "estimated_seconds": _coerce_positive_int(
                estimated,
                default=segment.estimated_seconds,
            ),
        }
        optional_values: dict[str, Any] = {
            "semantic_type": _coerce_str(semantic_type, default=""),
            "cognitive_goal": _coerce_str(cognitive_goal, default=""),
            "why_this_worker": _coerce_str(why_this_worker, default=""),
            "density_level": _coerce_str(density_level, default="medium"),
            "prerequisites": _coerce_str_list(prerequisites, limit=5),
        }
        for key, field_value in optional_values.items():
            if schema_fields and key not in schema_fields:
                continue
            normalized_entry[key] = field_value
        normalized.append(normalized_entry)
    return normalized


def _ensure_role_ownership(
    plan: ProjectPlan,
    role_id: str,
    output_keys: list[str] | tuple[str, ...],
) -> None:
    for key in output_keys:
        ensure_role_can_write_key(plan, role_id, key)


def _write_role_output(
    *,
    plan: ProjectPlan,
    session_id: str,
    role_id: str,
    key: str,
    payload: dict[str, Any],
) -> Path:
    _ensure_role_ownership(plan, role_id, [key])
    return write_output_key(
        plan=plan,
        session_id=session_id,
        key=key,
        payload=payload,
    )


def _read_output_payload(
    plan: ProjectPlan,
    session_id: str,
    key: str,
) -> dict[str, Any] | None:
    path = output_path_for_key(plan, session_id, key)
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    return payload


def _require_output_payload(
    plan: ProjectPlan,
    session_id: str,
    key: str,
) -> dict[str, Any]:
    payload = _read_output_payload(plan, session_id, key)
    if payload is None:
        raise RuntimeError(f"missing_required_outputs:{key}")
    return payload


def _load_summarize_context(plan: ProjectPlan, session_id: str) -> dict[str, Any]:
    summary_payload = _require_output_payload(
        plan, session_id, f"{plan.project_id}.research.summary"
    )
    glossary_payload = _require_output_payload(
        plan, session_id, f"{plan.project_id}.glossary"
    )
    formula_payload = _require_output_payload(
        plan, session_id, f"{plan.project_id}.formula.catalog"
    )
    style_payload = _require_output_payload(
        plan, session_id, f"{plan.project_id}.style.guide"
    )
    explorer_payload = _read_output_payload(
        plan, session_id, f"{plan.project_id}.session.explorer.findings"
    ) or {}
    return {
        "research_summary": str(summary_payload.get("summary") or "").strip(),
        "production_brief": summary_payload.get('production_brief', []),
        "glossary_terms": _coerce_str_list(glossary_payload.get("terms"), limit=12),
        "formula_catalog": _coerce_formula_catalog(formula_payload.get("items")),
        "style_guide": _coerce_str_list(style_payload.get("items"), limit=12),
        "source_highlights": _coerce_str_list(summary_payload.get("source_highlights"), limit=12),
        "explorer_story_beats": _coerce_str_list(explorer_payload.get("story_beats"), limit=12),
        "explorer_risk_flags": _coerce_str_list(summary_payload.get("risk_flags"), limit=12),
    }


def _load_plan_context(plan: ProjectPlan, session_id: str) -> dict[str, Any]:
    narration_payload = _require_output_payload(
        plan, session_id, f"{plan.project_id}.narration.script"
    )
    storyboard_payload = _require_output_payload(
        plan, session_id, f"{plan.project_id}.storyboard.master"
    )
    if storyboard_payload.get('shots'):
        from .production_assets import shot_view
        storyboard_payload['script_outline']=shot_view(plan,storyboard_payload['shots'],require_complete=True)
        if storyboard_payload.get('handoff_notes',{}).get('blocking_issues'):
            raise ValueError('storyboard_blocking_issues:'+json.dumps(storyboard_payload['handoff_notes']['blocking_issues'],ensure_ascii=False))
    handoff_payload = _read_output_payload(
        plan, session_id, f"{plan.project_id}.session.handoff"
    ) or {}
    storyboard_outline = (storyboard_payload if storyboard_payload.get("shots") else narration_payload).get("script_outline")
    if not isinstance(storyboard_outline, list):
        storyboard_outline = []
    planner_brief = (storyboard_payload if storyboard_payload.get("shots") else narration_payload).get("planner_brief")
    if not isinstance(planner_brief, dict):
        planner_brief = {}
    handoff_notes = handoff_payload.get("handoff_notes")
    if not isinstance(handoff_notes, dict):
        handoff_notes = storyboard_payload.get("handoff_notes")
    if not isinstance(handoff_notes, dict):
        handoff_notes = {}
    storyboard_master = storyboard_payload.get("storyboard_master")
    if not isinstance(storyboard_master, dict):
        storyboard_master = {}
    timing_path = Path(plan.runtime_layout.project_context_dir) / "timing_manifest.json"
    from .audio_timeline import timeline_path
    sentence_path=timeline_path(plan)
    sentence_timing=json.loads(sentence_path.read_text(encoding='utf-8')) if sentence_path.exists() else {}
    if timing_path.exists():
        timing = json.loads(timing_path.read_text(encoding="utf-8"))
        measurements = ({} if storyboard_payload.get("shots") else timing.get("segments", {}))
        for entry in storyboard_outline:
            if not isinstance(entry, dict) or entry.get("segment_id") not in measurements:
                continue
            seg_id = entry["segment_id"]
            measured = measurements[seg_id]
            duration = measured.get("duration_seconds")
            if (isinstance(duration, bool) or not isinstance(duration, (int, float))
                    or not math.isfinite(duration) or duration <= 0):
                raise ValueError(f"invalid_audio_duration:{seg_id}")
            entry.update(duration_seconds=duration, estimated_seconds=math.ceil(duration),
                         audio_path=measured.get("audio_path"), timing_source="measured_audio")
            if seg_id in sentence_timing.get('segments',{}):
                span=sentence_timing['segments'][seg_id]
                entry['audio_timeline']={k:span[k] for k in ('audio_path','wav_sha256','sentences','bookmarks','duration_seconds')}
            note = handoff_notes.get(seg_id)
            if not isinstance(note, dict):
                note = {}
            handoff_notes[seg_id] = {**note, "duration_seconds": duration,
                                    "audio_path": measured.get("audio_path")}
        for priority in planner_brief.get("segment_priorities", []):
            if isinstance(priority, dict) and priority.get("segment_id") in measurements:
                duration = measurements[priority["segment_id"]]["duration_seconds"]
                priority.update(estimated_seconds=math.ceil(duration), duration_seconds=duration)
    return {
        "shots":storyboard_payload.get('shots',[]),
        "storyboard_outline": [item for item in storyboard_outline if isinstance(item, dict)],
        "planner_brief": planner_brief,
        "handoff_notes": handoff_notes,
        "storyboard_master": storyboard_master,
    }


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


def _task_by_id(plan: ProjectPlan, task_id: str) -> ExecutionTask:
    for task in plan.execution_tasks:
        if task.id == task_id:
            return task
    raise KeyError(f"unknown_task:{task_id}")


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


def _complete_task(
    plan: ProjectPlan,
    session_id: str,
    task_id: str,
    actor_role: str,
) -> None:
    result = update_execution_task_status(
        plan=plan,
        task_id=task_id,
        new_status=TaskStatus.COMPLETED,
        actor_role=actor_role,
        output_checker=lambda key: has_output_key(plan, session_id, key),
    )
    mutation = {
        "success": result.success,
        "task_id": result.task_id,
        "from_status": result.from_status,
        "to_status": result.to_status,
        "reason": result.reason,
        "verification_nudge_needed": result.verification_nudge_needed,
    }
    persist_task_update(plan=plan, session_id=session_id, mutation=mutation)
    if not result.success:
        raise RuntimeError(f"task_update_failed:{task_id}:{result.reason}")


def _complete_task_without_outputs(
    plan: ProjectPlan,
    session_id: str,
    task_id: str,
    actor_role: str,
) -> None:
    result = update_execution_task_status(
        plan=plan,
        task_id=task_id,
        new_status=TaskStatus.COMPLETED,
        actor_role=actor_role,
        output_checker=lambda _key: True,
    )
    mutation = {
        "success": result.success,
        "task_id": result.task_id,
        "from_status": result.from_status,
        "to_status": result.to_status,
        "reason": result.reason,
        "verification_nudge_needed": result.verification_nudge_needed,
    }
    persist_task_update(plan=plan, session_id=session_id, mutation=mutation)
    if not result.success:
        raise RuntimeError(f"task_update_failed:{task_id}:{result.reason}")


from .execution_control import controlled_role


@controlled_role
def _call_json_role(
    *,
    cfg: LLMRuntimeConfig,
    plan: ProjectPlan,
    session_id: str,
    role_id: str,
    stage: PipelineStage,
    task_id: str,
    recipe: PromptRecipe,
    payload: dict[str, Any],
    prompt_cache: PromptSectionCache,
    allow_disallowed_stage: bool = False,
    images: list[dict] | None = None,
    validate=None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    bundle = build_prompt_bundle(
        plan=plan,
        session_id=session_id,
        role_id=role_id,
        stage=stage,
        recipe=recipe,
        payload=payload,
        cache=prompt_cache,
        allow_disallowed_stage=allow_disallowed_stage,
    )
    persist_context_packet(
        plan=plan,
        session_id=session_id,
        packet=bundle.packet,
        prompt_sections=bundle.prompt_sections,
    )
    context_keys = [
        item.get("key")
        for item in bundle.packet.get("context_specs", [])
        if isinstance(item, dict) and isinstance(item.get("key"), str)
    ]
    t0 = time.perf_counter()
    trace_id = f"{sanitize_identifier(session_id)}-{sanitize_identifier(role_id)}-{uuid4().hex}"
    route_label = "unknown"
    meta = {}
    _log_progress(session_id,recipe.name,'开始 '+role_id)
    def validate_response(raw):
        # Check the wire response before normalizers can fill missing fields
        # with seed narration, empty findings or an inferred review decision.
        wire=dict(raw)
        if role_id=='lead' and 'research_summary' not in wire and 'summary' in wire:
            wire['research_summary']=wire['summary']
        if role_id=='coordinator' and recipe.name not in {'continuous-script','humanizer-editorial','script-repair','audio-visual-plan','swiss-shot-plan'}:
            wire['script_outline']=_coordinator_outline(wire)
        schema_error=validate_role_output(role_id,wire,recipe.name)
        if schema_error:
            raise ValueError('schema_validation_failed:'+schema_error)
        if role_id=='coordinator' and recipe.name in {'coordinator-storyboard','approved-visual-plan'}:
            rows=wire.get('script_outline')
            if (not isinstance(rows,list) or any(not isinstance(r,dict) for r in rows)
                    or [r.get('segment_id') for r in rows]!=[s.id for s in plan.segments]
                    or any(not isinstance(r.get('narration') or r.get('narration_text'),str)
                           or not (r.get('narration') or r.get('narration_text')).strip() for r in rows)):
                raise ValueError('coordinator_segment_coverage_invalid:preserve_input_segment_id_and_narration')
        parsed=(wire if recipe.name in {'audio-visual-plan','swiss-shot-plan'} else _normalize_role_output(role_id,wire,plan))
        schema_error=validate_role_output(role_id,parsed,recipe.name)
        if schema_error:
            raise ValueError('schema_validation_failed:'+schema_error)
        if recipe.name=='script-preflight' and payload.get('humanizer_task'):
            from . import humanizer
            from .production_quality import require_script_audit
            task=payload['humanizer_task']
            parsed=require_script_audit(parsed,payload['candidate'],phase='review_protocol',contract_only=True,
                                 narration_only=payload.get('audit_scope')=='narration')['audit']
            parsed['humanizer_review']=humanizer.normalize_review(
                humanizer.source_documents(_load_sources(plan)['docs']),payload['full_narration'],
                parsed.get('humanizer_review'),task['reconstruction']['reconstruction_sha256'])
            humanizer.focus_coverage(payload.get('production_brief',[]),parsed.get('focus_coverage',[]),payload['full_narration'])
        if role_id=='coordinator' and recipe.name in {'continuous-script','humanizer-editorial','script-repair'}:
            from . import humanizer
            from .production_quality import validate_script
            text,narrative = parsed.get('full_narration'),parsed.get('narrative_contract')
            outline = humanizer.text_outline(text,narrative,_extract_formulas(text),[s.id for s in plan.segments])
            issues = validate_script(outline,narrative)
            if issues:raise ValueError('script_content_contract_failed:'+json.dumps(issues,ensure_ascii=False))
        if recipe.name=='swiss-shot-plan':
            from .swiss_production import validate_shot_plan
            validate_shot_plan(parsed.get('swiss_shots'),payload['entries'])
        return validate(parsed) if validate else parsed
    try:
        parsed, meta = generate_json_for_role(
            cfg=cfg,
            role_id=role_id,
            instructions=bundle.system_prompt,
            prompt=bundle.user_prompt,
            validate=validate_response,
            contract=load_contract_for_role(role_id,recipe.name),
            **({'images': images} if images else {}),
        )
        if stage == PipelineStage.PLAN and recipe.name in {
                'continuous-script', 'coordinator-storyboard', 'humanizer-editorial', 'script-preflight', 'script-repair', 'approved-visual-plan'}:
            candidate_dir = Path(plan.runtime_layout.session_context_root) / sanitize_identifier(session_id) / 'script-preparation'
            candidate_dir.mkdir(parents=True, exist_ok=True)
            from .runtime_store import _write_json
            _write_json(candidate_dir/f'{sanitize_identifier(trace_id)}.json',
                {'recipe':recipe.name,'role_id':role_id,'writing_version':3,'response':parsed,
                 'request':meta.get('request',{})})
        route_label = str(meta.get("route") or "unknown")
        _log_progress(session_id,recipe.name,f'完成 {role_id}，耗时 {time.perf_counter()-t0:.1f}s')
        persist_llm_trace(
            plan=plan,
            session_id=session_id,
            trace=LLMTrace(
                trace_id=trace_id,
                role_id=role_id,
                stage=stage.value,
                task_id=task_id,
                timestamp=datetime.now(timezone.utc).isoformat(),
                input_context_keys=context_keys,
                prompt_sections=bundle.prompt_sections,
                model_route=route_label,
                model_output_excerpt=json.dumps(parsed, ensure_ascii=False)[:2000],
                parsed_output_keys=list(parsed.keys()),
                schema_validation="pass",
                artifact_files=[],
                render_command=None,
                render_exit_code=None,
                duration_ms=int((time.perf_counter() - t0) * 1000),
                token_usage=meta.get('token_usage'),
                request_metrics=meta.get('request'),
                retry_count=int(meta.get('correction_rounds',0)),
                failure_reason=None,
            ),
        )
        return parsed, meta
    except Exception as exc:
        category = classify_failure(exc)
        persist_llm_trace(
            plan=plan,
            session_id=session_id,
            trace=LLMTrace(
                trace_id=trace_id,
                role_id=role_id,
                stage=stage.value,
                task_id=task_id,
                timestamp=datetime.now(timezone.utc).isoformat(),
                input_context_keys=context_keys,
                prompt_sections=bundle.prompt_sections,
                model_route=route_label,
                model_output_excerpt=str(exc)[:2000],
                parsed_output_keys=[],
                schema_validation=f"fail:{category.value}",
                artifact_files=[],
                render_command=None,
                render_exit_code=None,
                duration_ms=int((time.perf_counter() - t0) * 1000),
                token_usage=meta.get('token_usage') or getattr(exc, 'metadata', {}).get('usage'),
                request_metrics=meta.get('request') or getattr(exc,'metadata',{}),
                retry_count=int(getattr(exc,'metadata',{}).get('correction_rounds',0)),
                failure_reason=f"{category.value}:{exc}",
            ),
        )
        raise


def _document_payloads(docs: list[Any]) -> list[dict[str, Any]]:
    payloads: list[dict[str, Any]] = []
    for item in docs:
        text = getattr(item, "text", "") or ""
        excerpt = text[:200000]
        payloads.append(
            {
                "path": getattr(item, "path", ""),
                "doc_role": getattr(item, 'doc_role', 'raw_material'),
                "consumer_roles": getattr(item, 'consumer_roles', []),
                "kind": getattr(item, "kind", ""),
                "warning": getattr(item, "warning", None),
                "excerpt": excerpt,
                "source_chars": len(text),
                "excerpt_truncated": len(excerpt) < len(text),
            }
        )
    return payloads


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


def _read_dispatch_worker_limit(default: int = 3) -> int:
    return worker_limit('MANIMIND_DISPATCH_MAX_WORKERS', default)


def _prepare_spoken_narration(plan, session_id: str, outline: list[dict], cfg=None) -> list[dict]:
    """API part: convert notation to Chinese speech, then independently audit it."""
    from .execution_control import request_task, digest
    from .runtime_store import _write_json
    import unicodedata
    source = ''.join(row['narration'] for row in outline)
    source_sha = hashlib.sha256(source.encode()).hexdigest()
    from .production_control import active_feedback
    reading_feedback=[f['reason'] for f in active_feedback(plan) if f['checkpoint']=='audio'
                      and re.search(r'读|音译|符号|公式|英文|发音|念',f['reason'])]
    from .prompt_system import spoken_reading_instructions
    instruction, review_instruction = spoken_reading_instructions()
    boundaries=[];source_spans=[];offset=0
    span_pattern=r"[A-Za-z0-9\\$^_%⁰¹²³⁴⁵⁶⁷⁸⁹₀-₉\u0370-\u03ff\u2100-\u22ff\U0001d400-\U0001d7ff()\[\]{},.=+*/<>×÷√−–—′″' \t-]+"
    for index,row in enumerate(outline):
        for match in re.finditer(span_pattern,row['narration']):
            written=match.group().strip()
            normalized=unicodedata.normalize('NFKC',written)
            if (not re.search(r'[A-Za-z0-9\\$^_%\u0370-\u03ff]',normalized)
                    and not any(unicodedata.category(c)=='Sm' for c in normalized)):
                continue
            start=offset+match.start()+len(match.group())-len(match.group().lstrip())
            source_spans.append({'start_char':start,'end_char':start+len(written),'written':written})
        offset+=len(row['narration'])
        if index+1<len(outline):boundaries.append(offset)
    span_keys={(s['start_char'],s['end_char'],s['written']) for s in source_spans}
    policy_sha = digest([3,instruction,review_instruction,reading_feedback,boundaries,source_spans])
    path = Path(plan.runtime_layout.project_context_dir)/'spoken-narration.json'
    from .production_assets import spoken_record
    cached=spoken_record(plan,include_pending=True)
    if cached:
        if (cached.get('source_sha256')==source_sha and cached.get('policy_sha256')==policy_sha
                and cached.get('status') in {'pass','block'} and cached.get('candidate_sha256')==digest(cached.get('candidate'))
                and cached.get('audit',{}).get('candidate_sha256')==cached.get('candidate_sha256')):
            candidate = cached['candidate']
        else:
            candidate = None
    else:
        candidate = None
    def validate_reading(value):
        if not isinstance(value,dict) or value.get('source_sha256')!=source_sha:
            raise ValueError('spoken_reading_source_mismatch')
        replacements=value.get('replacements')
        if not isinstance(replacements,list):
            raise ValueError('spoken_reading_replacements_required')
        cursor,parts,terms=0,[],{}
        for replacement_index,item in enumerate(replacements):
            if not isinstance(item,dict):raise ValueError('spoken_reading_invalid_source_span')
            start,end=item.get('start_char'),item.get('end_char')
            if (type(start) is not int or type(end) is not int or start<cursor or end<=start or end>len(source)
                    or item.get('written')!=source[start:end] or item.get('kind') not in {'mathematics','english','number'}
                    or (start,end,item.get('written')) not in span_keys
                    or re.search(r'[\u3400-\u9fff]',source[start:end])
                    or any(start<boundary<end for boundary in boundaries)
                    or not isinstance(item.get('spoken'),str) or not item['spoken'].strip()
                    or not re.search(r'[A-Za-z0-9\\$^_⁰¹²³⁴⁵⁶⁷⁸⁹\u0370-\u03ff=+*/<>≥≤×÷∈∑∫√−-]',unicodedata.normalize('NFKC',item['written']))):
                raise ValueError('spoken_reading_invalid_source_span:'+json.dumps({
                    'replacement_index':replacement_index,'received':item,
                    'expected_source_spans':source_spans},ensure_ascii=False))
            if item['written'] in terms and terms[item['written']]!=item['spoken']:
                raise ValueError('spoken_reading_inconsistent_term:'+json.dumps({
                    'written':item['written'],'expected_spoken':terms[item['written']],
                    'received_spoken':item['spoken']},ensure_ascii=False))
            terms[item['written']]=item['spoken']
            parts.extend([source[cursor:start],item['spoken']]);cursor=end
        parts.append(source[cursor:])
        spoken=''.join(parts)
        if value.get('full_spoken_text')!=spoken:
            raise ValueError('spoken_reading_reconstruction_mismatch:'+json.dumps({
                'expected_full_spoken_text':spoken,'received_full_spoken_text':value.get('full_spoken_text')},ensure_ascii=False))
        normalized=unicodedata.normalize('NFKC',spoken)
        if re.search(r'[A-Za-z0-9\\$^_%\u0370-\u03ff]',normalized) or any(unicodedata.category(c)=='Sm' for c in normalized):
            raise ValueError('spoken_reading_unconverted_notation:'+json.dumps({
                'remaining_characters':sorted({c for c in normalized if c.isascii() and (c.isalpha() or c.isdigit())
                    or c in '\\$^_%' or '\u0370'<=c<='\u03ff' or unicodedata.category(c)=='Sm'})},ensure_ascii=False))
        return value
    schema={'type':'object','required':['source_sha256','replacements','full_spoken_text'],
        'properties':{'source_sha256':{'type':'string'},'replacements':{'type':'array'},'full_spoken_text':{'type':'string'}}}
    audit=cached['audit'] if candidate is not None else None
    def validate_audit(value):
        if not isinstance(value,dict):raise ValueError('spoken_reading_audit_invalid')
        checks=value.get('checks',[])
        if (value.get('candidate_sha256')!=digest(candidate) or value.get('status') not in {'pass','block'}
                or not isinstance(checks,list) or any(not isinstance(c,dict) for c in checks)
                or {c.get('name') for c in checks}!={'mathematics','english','coverage','repetition'}
                or len(checks)!=4 or any(c.get('status') not in {'pass','block'} or not isinstance(c.get('evidence'),str) or not c['evidence'].strip() for c in checks)
                or (value['status']=='pass' and any(c['status']!='pass' for c in checks))):
            raise ValueError('spoken_reading_audit_invalid')
        return value
    if candidate is not None:
        validate_reading(candidate)
        validate_audit(audit)
        if cached['status']!=audit['status']:
            raise ValueError('spoken_reading_audit_invalid')
    previous_requests=cached.get('requests',[]) if candidate is not None else []
    if candidate is None or audit['status']=='block':
        cfg=cfg or load_llm_runtime_config()
        payload={'source_sha256':source_sha,'full_narration':source,'pronunciation_feedback':reading_feedback,
                 'paragraph_boundaries':boundaries,'source_spans':source_spans}
        from .execution_control import repair_limit
        # Feed every current rejection to the writer and independently re-audit.
        for _ in range(repair_limit(plan)+(1 if candidate is None else 0)):
            conversion_payload=dict(payload)
            dependencies={'source':source_sha,'policy':policy_sha}
            recipe='spoken-reading'
            if candidate is not None:
                conversion_payload.update(previous_candidate=candidate,audit_feedback=audit)
                dependencies['repair_from']=digest([candidate,audit,previous_requests])
                recipe+=':repair'
            _log_progress(session_id,'spoken-reading','口播审核退回：按具体意见定向修复并重新独立审核'
                          if candidate is not None else '口播转换 part：数学书面式与英文转中文读法')
            with request_task(plan,session_id,task_id='audio.spoken-reading',stage='plan',profile='script',target='audio',
                    recipe=recipe,dependencies=dependencies):
                candidate,meta=generate_json_for_role(cfg=cfg,role_id='coordinator',instructions=instruction,
                    prompt=json.dumps(conversion_payload,ensure_ascii=False),contract=schema,validate=validate_reading)
            candidate=validate_reading(candidate)
            candidate_sha=digest(candidate)
            with request_task(plan,session_id,task_id='audio.spoken-reading-audit',stage='plan',profile='text_audit',target='audio',
                    recipe='spoken-reading-audit',dependencies={'source':source_sha,'candidate':candidate_sha,'policy':policy_sha}):
                audit,audit_meta=generate_json_for_role(cfg=cfg,role_id='reviewer',instructions=review_instruction,
                    prompt=json.dumps({**payload,'candidate':candidate,'candidate_sha256':candidate_sha},ensure_ascii=False),
                    validate=validate_audit)
            audit=validate_audit(audit)
            previous_requests=[meta,audit_meta]
            record={'source_sha256':source_sha,'policy_sha256':policy_sha,
                'instruction_sha256':digest([instruction,review_instruction]),
                'candidate':candidate,'candidate_sha256':candidate_sha,
                'audit':audit,'status':audit['status'],'requests':previous_requests,
                'writer':'API spoken-reading part and independent reviewer','consumers':['tts','audio reviewer'],
                'lifecycle':'this exact approved written manuscript and reading policy',
                'invalidation':'written manuscript, conversion rules, candidate or audit changes'}
            candidate_path=Path(plan.runtime_layout.session_context_root)/sanitize_identifier(session_id)/'spoken-reading'/(digest(record)+'.json')
            _write_json(candidate_path,record)
            pending_path=Path(plan.runtime_layout.project_context_dir)/'spoken-reading-pending.json'
            if audit['status']=='pass':
                _write_json(path,record)
                pending_path.unlink(missing_ok=True)
            else:
                _write_json(pending_path,{'path':str(candidate_path),'sha256':hashlib.sha256(candidate_path.read_bytes()).hexdigest()})
            if audit['status']=='pass':
                break
        if audit['status']!='pass':
            raise ValueError('spoken_reading_audit_blocked:'+str(candidate_path))
    candidate=validate_reading(candidate)
    validate_audit(audit)
    return _spoken_outline(outline,source,candidate)


def _spoken_outline(outline,source,candidate):
    result=[];cursor=0
    for row in outline:
        end=cursor+len(row['narration']);local=[];offset=cursor
        for item in candidate.get('replacements',[]):
            a,b=item['start_char'],item['end_char']
            if a<end and b>cursor:
                if a<cursor or b>end:raise ValueError('spoken_reading_crosses_paragraph_boundary')
                local.extend([source[offset:a],item['spoken']]);offset=b
        local.append(source[offset:end])
        result.append({**row,'spoken_text':''.join(local)});cursor=end
    return result


def _synthesize_and_build_timing(
    *, plan: ProjectPlan, session_id: str, storyboard_outline: list[dict[str, Any]],
    handoff_notes: dict[str, Any], cfg: LLMRuntimeConfig | None,
    only_segments: list[str] | None = None,
) -> dict[str, Any]:
    """Synthesize the entire manuscript once, then align the received waveform."""
    from .tts import TTSJob, build_tts_adapter
    from .production_quality import NARRATION_PROFILE
    from .production_control import load_control, active_feedback
    from .audio_timeline import split_complete_audio, narration_identity
    from .audio_quality import check_production_audio, check_complete_take
    from .execution_control import digest, request_task
    from .runtime_store import _write_json
    from .bootstrap import sanitize_identifier
    from datetime import datetime

    provider = os.environ.get('MANIMIND_TTS_PROVIDER', 'powershell_sapi').strip()
    rows = []
    for entry in storyboard_outline:
        sid = entry['segment_id']
        text = (entry.get('narration') or entry.get('narration_text') or
                handoff_notes.get(sid, {}).get('narration_text', ''))
        if text:
            rows.append({**entry, 'narration': text})
    if provider in {'pocket_tts','f5_tts'}:
        raise RuntimeError(f'{provider}_failed:tts_complete_narration_unsupported:{provider}')
    if provider=='vibevoice':
        from .tts import validate_local_speech
        validate_local_speech()
    if not os.environ.get('MANIMIND_AUDIO_TRANSCRIPT_COMMAND'):
        raise RuntimeError('complete_audio_actual_transcript_required:请配置完整音轨的实际ASR命令；不以TTS时间戳冒充转写')
    rows = _prepare_spoken_narration(plan,session_id,rows,cfg)
    text = ''.join(row['spoken_text'] for row in rows)
    if not text.strip():
        raise ValueError('tts_complete_narration_empty')
    control = load_control(plan)
    # A return changes the next full take. A visual/segment identifier must not
    # turn the audio job back into independent sentence or paragraph synthesis.
    revision = digest({key:value for key,value in control.get('revisions', {}).items() if key.startswith('audio:')})
    output = Path(plan.runtime_layout.output_dir)/'audio/complete'/f'{digest([text,provider,revision])}.wav'
    output.parent.mkdir(parents=True, exist_ok=True)
    job = TTSJob(project_id=plan.project_id, script_text=text, output_path=str(output),
        voice='default', language='zh', complete_narration=True,
        generation_revision=int(revision[:8],16),
        instructions=(NARRATION_PROFILE['delivery']+'\n'+ '\n'.join(
            item['reason'] for item in active_feedback(plan) if item['checkpoint']=='audio'))[:2000])
    try:
        with request_task(plan, session_id, task_id='audio.complete_narration', stage='plan',
                profile='tts', target='audio', dependencies={'text':text,'provider':provider,
                'synthesis_scope':'complete_narration','revision':revision}):
            result = Path(build_tts_adapter(provider).synthesize(job))
    except Exception as exc:
        prefix = 'remote_tts' if provider in {'remote_speech','elevenlabs'} else provider if provider.endswith('_tts') else 'tts'
        failure = RuntimeError(f'{prefix}_failed:{exc}')
        failure.audio_diagnostic = {'detail': str(exc), 'provider':provider,
            'scope':'complete_narration', **getattr(exc,'audio_diagnostic',{})}
        raise failure from exc
    spoken_path=Path(plan.runtime_layout.project_context_dir)/'spoken-narration.json'
    timing = {'generated_at':datetime.now().isoformat(),'tts_provider':provider,
        'synthesis_scope':'complete_narration','complete_audio_path':str(result),
        'complete_audio_sha256':hashlib.sha256(result.read_bytes()).hexdigest(),
        'spoken_narration_sha256':hashlib.sha256(spoken_path.read_bytes()).hexdigest(),
        'segments':{},'audio_quality':{},'alignment_status':'pending',
        'narration_sha256':narration_identity({'script_outline':rows})}
    # Persist the valid take before any ASR or alignment. A failure after this
    # point must never purchase another take on an ordinary continue.
    _write_json(Path(plan.runtime_layout.project_context_dir)/'timing_manifest.json',timing)
    return _analyze_complete_audio(plan,session_id,storyboard_outline=rows,timing=timing)


def _analyze_complete_audio(plan, session_id, *, storyboard_outline=None, timing=None):
    from .execution_control import digest
    from .audio_timeline import split_complete_audio
    from .audio_quality import check_complete_take
    from .bootstrap import sanitize_identifier
    from .runtime_store import _write_json
    from .production_quality import require_audio_timing
    root=Path(plan.runtime_layout.project_context_dir)
    timing = timing or json.loads((root/'timing_manifest.json').read_text(encoding='utf-8'))
    script=(_read_output_payload(plan,session_id,f'{plan.project_id}.narration.script') or
            {'script_outline':storyboard_outline or [],'narrative_contract':{}})
    require_audio_timing(plan,script)
    reading=json.loads((root/'spoken-narration.json').read_text(encoding='utf-8'))
    rows=storyboard_outline or script['script_outline']
    spoken=reading['candidate']['full_spoken_text']
    if storyboard_outline is None:
        # The audited replacements provide exact written-to-spoken boundaries.
        rows=_spoken_outline(rows,''.join(r['narration'] for r in rows),reading['candidate'])
    result=Path(timing['complete_audio_path'])
    quality_path=Path(plan.runtime_layout.session_context_root)/sanitize_identifier(session_id)/'artifacts/audio-quality.json'
    try:
        review=check_complete_take(result,spoken,
            formula_readings=[r['spoken'] for r in reading['candidate'].get('replacements',[]) if r.get('kind')=='mathematics'],
            log_path=quality_path.parent.parent/'audio-transcript.log')
    except (RuntimeError,ValueError,OSError) as exc:
        # Diagnostics failed; keep a verifiable WAV available for full listening.
        from .failure import failure_feedback
        review={'status':'unavailable','issues':[str(exc)],'wav_sha256':timing['complete_audio_sha256'],
                'failure':failure_feedback(exc)}
    transcript=review.get('transcript')
    try:
        segments=split_complete_audio(result,rows,transcript=transcript,allow_partial=True)
        alignment_status='complete' if len(segments)==len(rows) else 'partial'
    except (ValueError,RuntimeError) as exc:
        segments={};alignment_status='invalid'
        review.setdefault('issues',[]).append(str(exc))
    from .audio_timeline import validate_timeline,timeline_path
    if timeline_path(plan).is_file():
        try:
            previous=validate_timeline(plan,script,require_confirmed=False,allow_partial=True)
        except (ValueError,RuntimeError,OSError):
            previous={}
        for sid,span in previous.get('segments',{}).items():
            if span.get('confirmed'):
                segments[sid]={'audio_path':span['audio_path'],'duration_seconds':span['duration_seconds'],
                               'start_sample':span['source_start_sample'],'end_sample':span['source_end_sample']}
        if len(segments)==len(rows):alignment_status='complete'
    quality_path=quality_path.parent/'audio-analysis'/(digest(review)+'.json')
    _write_json(quality_path,review)
    summary={k:review[k] for k in ('status','issues','wav_sha256','spoken_text_sha256','policy','human_listening') if k in review}
    summary.update(report_path=str(quality_path),report_sha256=hashlib.sha256(quality_path.read_bytes()).hexdigest())
    timing.update(segments=segments,alignment_status=alignment_status,
                  audio_quality={'status':'advisory','issues':review.get('issues',[]),'complete_take_review':summary})
    _write_json(root/'timing_manifest.json',timing)
    return timing


def _get_audio_duration(audio_path: Path) -> float:
    """获取音频时长；WAV 读取实际采样数，其他格式优先使用 ffprobe。"""
    if not audio_path.exists():
        return 20.0
    import wave

    try:
        with wave.open(str(audio_path), "rb") as audio:
            return audio.getnframes() / audio.getframerate()
    except (wave.Error, EOFError):
        pass
    try:
        import subprocess

        result = subprocess.run(
            [
                "ffprobe", "-v", "quiet", "-show_entries",
                "format=duration", "-of", "csv=p=0", str(audio_path),
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if result.returncode == 0 and result.stdout.strip():
            return float(result.stdout.strip())
    except (FileNotFoundError, subprocess.TimeoutExpired, ValueError):
        pass
    # WAV 降级估算：文件大小 / (采样率 * 位深 * 声道 / 8)
    # 假设 16kHz 16bit mono = 32000 bytes/sec
    size = audio_path.stat().st_size
    return max(1.0, size / 32000.0)


def _load_sources(plan: ProjectPlan) -> dict[str, Any]:
    from dataclasses import asdict
    from .ingest import SourceDocument
    from .execution_control import digest
    paths = plan.source_bundle.source_paths()
    identity = {'files':{str(p):hashlib.sha256(Path(p).read_bytes()).hexdigest() for p in paths},
                'documents':[d.to_dict() for d in plan.source_bundle.documents],
                'extractor':hashlib.sha256(Path(__file__).with_name('ingest.py').read_bytes()).hexdigest()}
    import importlib.metadata
    try:
        identity['pdf_runtime']=importlib.metadata.version('pypdf')
    except importlib.metadata.PackageNotFoundError:
        identity['pdf_runtime']=None
    cache = Path(plan.runtime_layout.project_context_dir).parent.parent/'cache/source-text'/f'{digest(identity)}.json'
    try:
        cached=json.loads(cache.read_text(encoding='utf-8')) if cache.exists() else {}
    except (OSError,json.JSONDecodeError):
        cached={}
    if not isinstance(cached,dict):cached={}
    if cached.get('identity')==identity and cached.get('extraction_sha256')==digest(cached.get('documents')):
        docs = [SourceDocument(**row) for row in cached['documents']]
    else:
        docs = load_source_documents(plan.source_bundle, base_dir=Path.cwd())
        from .runtime_store import _write_json
        rows=[asdict(doc) for doc in docs]
        _write_json(cache,{'identity':identity,'documents':rows,'extraction_sha256':digest(rows)})
    source_text = concatenate_documents(docs)
    source_excerpt = source_text[:12000] if source_text else ""
    return {
        "docs": docs,
        "source_text": source_text,
        "source_excerpt": source_excerpt,
        "seed_formulas": _extract_formulas(source_text),
        "seed_glossary": _extract_glossary_seeds(source_text),
    }


def _source_chunks(plan: ProjectPlan) -> list[dict]:
    """Cover every source character once, preserving reproducible offsets."""
    chunks = []
    for doc in _load_sources(plan)['docs']:
        start = 0
        while start < len(doc.text) or (not doc.text and start==0):
            low, high = start, len(doc.text)
            while low < high:
                middle = (low+high+1)//2
                if len(doc.text[start:middle].encode('utf-8')) <= 72000:
                    low=middle
                else:
                    high=middle-1
            end = low
            if end < len(doc.text):
                paragraph=doc.text.rfind('\n',start,end)
                if paragraph > start+(end-start)*.7:
                    end=paragraph+1
            text=doc.text[start:end]
            chunks.append({**doc.to_dict(),'excerpt':text,'source_chars':len(doc.text),
                           'start_char':start,'end_char':end,'excerpt_truncated':False,
                           'source_sha256':hashlib.sha256(doc.text.encode()).hexdigest()})
            if not doc.text:
                break
            start=end
    return chunks


def _research_merge_count(count: int) -> int:
    total=0
    while count>4:
        count=math.ceil(count/4);total+=count
    return total+1


def _relevant_documents(plan: ProjectPlan, candidate: Any, max_bytes: int = 72000) -> list[dict]:
    """Deterministic source windows with offsets; incomplete coverage is explicit."""
    query=json.dumps(candidate,ensure_ascii=False)
    terms=set(re.findall(r'[A-Za-z][A-Za-z0-9_-]{2,}',query.lower()))
    for phrase in re.findall(r'[\u3400-\u9fff]+',query):
        terms.update(phrase[i:i+2] for i in range(len(phrase)-1))
    documents=_load_sources(plan)['docs']
    result=[]
    allowance=max_bytes//max(1,len(documents))
    for doc in documents:
        windows=[]
        for start in range(0,len(doc.text),2500):
            text=doc.text[start:start+2500]
            score=sum(min(3,text.lower().count(term)) for term in terms)
            windows.append((score,start,text))
        picked=[];used=0
        for score,start,text in sorted(windows,key=lambda row:(-row[0],row[1])):
            size=len(text.encode())
            if used+size>allowance:
                continue
            picked.append((start,text));used+=size
        result.append({**doc.to_dict(),'source_chars':len(doc.text),
            'source_sha256':hashlib.sha256(doc.text.encode()).hexdigest(),
            'windows':[{'start_char':start,'end_char':start+len(text)}
                       for start,text in sorted(picked)],
            'excerpt':'\n\n'.join(text for _,text in sorted(picked)),
            'excerpt_truncated':used<len(doc.text.encode()),
            'coverage':'selected source windows; mark missing rather than approve claims requiring unseen material'})
    return result


def run_ingest_stage(
    *,
    plan: ProjectPlan,
    session_id: str,
) -> dict[str, Any]:
    bundle = _load_sources(plan)
    docs = bundle["docs"]
    source_text = bundle["source_text"]
    _log_progress(
        session_id,
        "ingest",
        f"loaded_docs={len(docs)} source_chars={len(source_text)}",
    )
    ingest_payload = {
        "source_bundle": plan.source_bundle.to_dict(),
        "documents": [item.to_dict() for item in docs],
        "note": "ingest complete",
    }
    _write_role_output(
        plan=plan,
        session_id=session_id,
        role_id="lead",
        key=f"{plan.project_id}.session.handoff",
        payload={
            "project_id": plan.project_id,
            "stage": "ingest",
            "handoff": ingest_payload,
        },
    )
    _complete_task(plan, session_id, "ingest.sources", "lead")
    _log_progress(session_id, "ingest", "ingest.sources completed")
    return {
        "source_excerpt": bundle["source_excerpt"],
        "seed_formulas": bundle["seed_formulas"],
        "seed_glossary": bundle["seed_glossary"],
        "documents": _document_payloads(docs),
    }


def _source_findings_cache(plan, chunks):
    """Resume source scans as unreviewed candidates, never as approvals."""
    from .execution_control import digest
    root = Path(__file__).resolve().parents[2]
    paths = [root/'src/manimind/prompt_system.py',root/'src/manimind/context_assembly.py',
             root/'resources/prompts/roles/explorer.md',*list((root/'resources/prompts/shared').glob('*.md'))]
    prompt_hashes = {str(p):hashlib.sha256(p.read_bytes()).hexdigest() for p in paths}
    coverage = [{k:v for k,v in chunk.items() if k!='excerpt'} for chunk in chunks]
    identity = digest({'coverage':coverage,'source_bundle':plan.source_bundle.to_dict(),
        'title':plan.title,'segments':[s.to_dict() for s in plan.segments],
        'recipe':asdict(explorer_recipe()),'prompts':prompt_hashes})
    path = Path(plan.runtime_layout.project_context_dir)/'source-findings.json'
    try:
        cached = json.loads(path.read_text(encoding='utf-8'))
    except (OSError,ValueError):
        return path,identity,None
    findings = cached.get('findings')
    valid = (cached.get('coverage')==coverage and isinstance(findings,list) and len(findings)==len(chunks)
             and all(isinstance(row,dict) and validate_role_output('explorer',row) is None for row in findings))
    if valid and cached.get('identity')==identity and cached.get('findings_sha256')==digest(findings):
        return path,identity,findings
    # Upgrade the complete scans from the reported pre-cache failure. Require
    # the exact source ranges and unchanged explorer prompts from its work list.
    if valid and 'identity' not in cached:
        try:
            from .production_control import load_control
            control=load_control(plan)
            failure_path=Path(control['error_ref']).resolve()
            if not failure_path.is_relative_to(Path(plan.runtime_layout.session_context_root).resolve()):
                return path,identity,None
            failure=json.loads(failure_path.read_text(encoding='utf-8'))
            bindings=failure['work']['bindings']
            completed=any(t.id=='explore.references' and t.status==TaskStatus.COMPLETED for t in plan.execution_tasks)
            if (completed and failure.get('detail')=='model_output_not_json_object'
                    and all(bindings.get(name)==sha for name,sha in prompt_hashes.items())
                    and path.stat().st_mtime<=failure_path.stat().st_mtime):
                return path,identity,findings
        except (OSError,ValueError,KeyError,TypeError):
            pass
    return path,identity,None


def _research_payload_fits(plan, session_id, payload, recipe, prompt_cache):
    from .execution_control import PROFILES
    policy_path=Path(plan.runtime_layout.project_context_dir)/'execution-policy.json'
    policy=json.loads(policy_path.read_text(encoding='utf-8')) if policy_path.is_file() else {}
    limit=policy.get('profiles',{}).get('research',{}).get('input_bytes',PROFILES['research']['input_bytes'])
    bundle=build_prompt_bundle(plan=plan,session_id=session_id,role_id='lead',stage=PipelineStage.SUMMARIZE,
        recipe=recipe,payload=payload,cache=prompt_cache)
    # Include JSON escaping and reserve space for either supported wire envelope.
    return len(json.dumps({'instructions':bundle.system_prompt,'input':bundle.user_prompt},ensure_ascii=False).encode())+2048<=limit


def run_summarize_stage(
    *,
    plan: ProjectPlan,
    session_id: str,
    cfg: LLMRuntimeConfig,
    prompt_cache: PromptSectionCache,
) -> dict[str, Any]:
    source_bundle = _load_sources(plan)
    docs = source_bundle["docs"]
    from . import humanizer
    from .ingest import production_brief
    papers = humanizer.source_documents(docs)
    brief = production_brief(docs)
    source_excerpt = source_bundle["source_excerpt"]
    seed_formulas = source_bundle["seed_formulas"]
    seed_glossary = source_bundle["seed_glossary"]
    explorer_payload = {
        'production_brief': brief,
        'humanizer_tasks': [humanizer.stage(name, {'document':papers[0]}) for name in ('structure','proof','literature')],
        "project_id": plan.project_id,
        "title": plan.title,
        "audience": plan.source_bundle.audience,
        "style_refs": plan.source_bundle.style_refs,
        "segments": [segment.to_dict() for segment in plan.segments],
        "documents": _document_payloads(docs),
        "source_excerpt": source_excerpt,
        "seed_formulas": seed_formulas,
        "seed_glossary": seed_glossary,
    }
    chunks = _source_chunks(plan)
    cache_path,cache_identity,findings=_source_findings_cache(plan,chunks)
    explorer_meta={'source':'source_findings_cache','cache_hit':True}
    pending_chunks = chunks if findings is None else []
    if findings is None:
        findings=[]
    else:
        _log_progress(session_id,'explorer-findings',f'复用已完成的 {len(findings)} 个材料读取结果')
    def scan_chunk(chunk):
        from .execution_control import digest
        part={**explorer_payload,'documents':[chunk],'source_excerpt':'',
              'humanizer_document_id':next((d['document_id'] for d in papers if d['source']==chunk['path']),None),
              'operation_key':digest([chunk['path'],chunk['source_sha256'],chunk['start_char'],chunk['end_char']])}
        return _call_json_role(cfg=cfg,plan=plan,session_id=session_id,role_id='explorer',
            stage=PipelineStage.SUMMARIZE,task_id='explore.references',recipe=explorer_recipe(),payload=part,
            prompt_cache=PromptSectionCache())
    scanned = bounded_map(scan_chunk, pending_chunks,
                          max_workers=worker_limit('MANIMIND_RESEARCH_MAX_WORKERS'))
    for finding, explorer_meta in scanned:
        findings.append(finding)
    explorer_findings = {key:[item for finding in findings for item in finding.get(key,[])] for key in
        ('document_findings','formula_candidates','glossary_candidates','story_beats','risk_flags','source_highlights')}
    from .runtime_store import _write_json
    from .execution_control import digest
    _write_json(cache_path,{'identity':cache_identity,'findings_sha256':digest(findings),
        'writer':'explorer/executor','consumer_roles':['lead','reviewer'],
        'lifecycle':'current source ranges and explorer input/prompt identity',
        'invalidation':'source, recipe, input outline or explorer rules change; not a mathematical approval',
        'coverage':[{k:v for k,v in c.items() if k!='excerpt'} for c in chunks], 'findings':findings})
    explorer_formulas = _coerce_str_list(explorer_findings.get("formula_candidates"), limit=16)
    if not explorer_formulas:
        explorer_formulas = seed_formulas
    explorer_glossary = _coerce_str_list(explorer_findings.get("glossary_candidates"), limit=12)
    if not explorer_glossary:
        explorer_glossary = seed_glossary
    explorer_story_beats = _coerce_str_list(explorer_findings.get("story_beats"), limit=12)
    explorer_risk_flags = _coerce_str_list(explorer_findings.get("risk_flags"), limit=12)
    source_highlights = _coerce_str_list(explorer_findings.get("source_highlights"), limit=12)
    document_findings = explorer_findings.get("document_findings")
    if not isinstance(document_findings, list):
        document_findings = _document_payloads(docs)

    persist_agent_message(
        plan=plan,
        session_id=session_id,
        event_type=EventType.WORKER_PROGRESS,
        role_id="explorer",
        stage=PipelineStage.SUMMARIZE,
        task_id="explore.references",
        payload={"progress_label": "scan_sources"},
    )
    if next(t for t in plan.execution_tasks if t.id=='explore.references').status!=TaskStatus.COMPLETED:
        _complete_task(plan, session_id, "explore.references", "explorer")
    persist_agent_message(
        plan=plan,
        session_id=session_id,
        event_type=EventType.WORKER_RESULT,
        role_id="explorer",
        stage=PipelineStage.SUMMARIZE,
        task_id="explore.references",
        payload={
            "summary": "Explorer findings prepared.",
            "llm_generation": explorer_meta,
            "risk_flags": explorer_risk_flags,
        },
    )

    lead_payload = {
        'production_brief': brief,
        'humanizer_sources': [{k:v for k,v in doc.items() if k!='text'} for doc in papers],
        'humanizer_contract': (humanizer.RESOURCES/'references/mathematical-understanding.md').read_text(encoding='utf-8'),
        "project_id": plan.project_id,
        "title": plan.title,
        "audience": plan.source_bundle.audience,
        "style_refs": plan.source_bundle.style_refs,
        "segments": [segment.to_dict() for segment in plan.segments],
        "source_excerpt": '',
        "documents": [{k:v for k,v in c.items() if k!='excerpt'} for c in chunks],
        "explorer_findings": {
            "document_findings": document_findings,
            "formula_candidates": explorer_formulas,
            "glossary_candidates": explorer_glossary,
            "story_beats": explorer_story_beats,
            "risk_flags": explorer_risk_flags,
            "source_highlights": source_highlights,
        },
    }
    lead_payload['documents'] = _relevant_documents(plan,{'explorer_findings':findings})
    level=0
    while len(findings)>4 and not _research_payload_fits(plan,session_id,
            {**lead_payload,'explorer_findings':findings},lead_summary_recipe(),prompt_cache):
        def merge_group(index):
            result,_ = _call_json_role(cfg=cfg,plan=plan,session_id=session_id,role_id='lead',
                stage=PipelineStage.SUMMARIZE,task_id='summarize.research',recipe=lead_summary_recipe(),
                payload={**lead_payload,'explorer_findings':findings[index:index+4],
                         'operation_key':digest(['merge',level,index,[c['source_sha256'] for c in chunks]])},
                prompt_cache=PromptSectionCache())
            return result
        findings=bounded_map(merge_group, range(0,len(findings),4),
                             max_workers=worker_limit('MANIMIND_RESEARCH_MAX_WORKERS'))
        level+=1
    lead_payload['explorer_findings'] = findings
    lead_payload['documents'] = _relevant_documents(plan,{'explorer_findings':findings})
    lead_payload['operation_key'] = digest(['final',[c['source_sha256'] for c in chunks]])
    lead_outputs, lead_meta = _call_json_role(
        cfg=cfg,
        plan=plan,
        session_id=session_id,
        role_id="lead",
        stage=PipelineStage.SUMMARIZE,
        task_id="summarize.research",
        recipe=lead_summary_recipe(),
        payload=lead_payload,
        prompt_cache=prompt_cache,
    )
    ranges = []
    for attempt in range(2):
        try:
            research_summary = _coerce_summary_text(lead_outputs.get('research_summary')) or _coerce_summary_text(lead_outputs.get('summary'))
            if not research_summary:
                raise ValueError('invalid_research_summary')
            evidence = humanizer.understanding(papers, lead_outputs.get('humanizer_annotations'), ranges=ranges)
            break
        except ValueError as exc:
            if attempt:
                raise
            # Re-read the actual source, not a summary of a missing definition.
            # Explicit range references are expanded locally only after the
            # model declares them; scan delivery never fabricates review.
            ranges = humanizer.reading_ranges(papers)
            issues = getattr(exc, 'issues', None)
            feedback = [{k:v for k,v in row.items() if k!='quote'} for row in issues] if issues else str(exc)
            retry_payload = {k:v for k,v in lead_payload.items()
                             if k not in {'documents','explorer_findings','humanizer_sources'}}
            retry_payload.update(
                humanizer_sources=[{'document_id':d['document_id'], 'source':d['source'],
                                    'characters':len(d['text'])} for d in papers],
                source_ranges=ranges, previous_candidate=lead_outputs,
                humanizer_validation=feedback, humanizer_adapter_contract=humanizer.understanding_contract(),
                repair_instruction='修复同一次汇总：重新读所提供原文，解决全部证据、枚举、目标ID、阅读覆盖'
                    '及必要论证缺口；保留实验条件与未能核实的限制。返回完整原输出对象及修正后的'
                    'humanizer_annotations。只给引文或range_id，由本地计算位置。不要只修报错第一项。')
            # Always include the full primary source. If external sources make
            # the task too large, their selected windows remain explicitly partial.
            if not _research_payload_fits(plan,session_id,retry_payload,lead_summary_recipe(),prompt_cache):
                selected = _relevant_documents(plan,lead_outputs,max_bytes=18000)
                ranges = humanizer.reading_ranges(papers[:1])
                for doc in papers[1:]:
                    selection = next((d for d in selected if d['path']==doc['source']), {})
                    for window in selection.get('windows', []):
                        start, end = window['start_char'], window['end_char']
                        ranges.append({'range_id':f"{doc['document_id'][:12]}:{start}:{end}",
                            'document_id':doc['document_id'],'start':start,'end':end,'quote':doc['text'][start:end]})
                retry_payload['source_ranges'] = ranges
            diagnostic_path = Path(plan.runtime_layout.session_context_root)/sanitize_identifier(session_id)/'humanizer-repair'/f"{lead_payload['operation_key']}.json"
            # Keep the exact submitted repair input across local locator fixes.
            # Otherwise changed diagnostics buy another response or hit the
            # two-send limit despite an already cached, usable correction.
            try:
                previous_repair = json.loads(diagnostic_path.read_text(encoding='utf-8'))
                frozen_input = previous_repair['repair_input']
                frozen_ranges = frozen_input['source_ranges']
                source_texts = {d['document_id']:d['text'] for d in papers}
                stable_input = lambda value: {k:v for k,v in value.items()
                                              if k not in {'humanizer_validation','source_ranges'}}
                if (previous_repair.get('candidate_sha256')==digest(lead_outputs)
                        and previous_repair.get('source_ranges_sha256')==digest(frozen_ranges)
                        and stable_input(frozen_input)==stable_input(retry_payload)
                        and [r for r in frozen_ranges if r['document_id']==papers[0]['document_id']]
                            ==humanizer.reading_ranges(papers[:1])
                        and all(source_texts[r['document_id']][r['start']:r['end']]==r['quote'] for r in frozen_ranges)):
                    retry_payload = frozen_input
                    ranges = frozen_ranges
            except (OSError, ValueError, KeyError, TypeError):
                pass
            _write_json(diagnostic_path, {'writer':'executor','consumer_roles':['lead','reviewer'],
                'scope':'short_term','lifecycle':'current source, lead candidate and adapter contract',
                'invalidation':'source, candidate, runtime or adapter contract changes',
                'candidate_sha256':digest(lead_outputs),'source_ranges_sha256':digest(ranges),
                'validation_error':str(exc),'repair_input':retry_payload})
            _log_progress(session_id,'humanizer','原文证据校验退回，复用已有汇总并补读原文修复')
            def validate_summary(value):
                if not (_coerce_summary_text(value.get('research_summary')) or _coerce_summary_text(value.get('summary'))):
                    raise ValueError('invalid_research_summary')
                humanizer.understanding(papers,value.get('humanizer_annotations'),ranges=ranges)
                return value
            lead_outputs, lead_meta = _call_json_role(cfg=cfg,plan=plan,session_id=session_id,
                role_id='lead',stage=PipelineStage.SUMMARIZE,task_id='summarize.research',
                recipe=lead_summary_recipe(),payload=retry_payload,prompt_cache=prompt_cache,validate=validate_summary)
    _write_json(Path(plan.runtime_layout.project_context_dir)/'humanizer-evidence.json',
        {'writer':'lead','consumer_roles':['planner','coordinator','reviewer'],
         'lifecycle':'current source texts and Humanizer runtime', **evidence})

    glossary_terms = _coerce_str_list(lead_outputs.get("glossary_terms"), limit=12)
    if not glossary_terms:
        glossary_terms = explorer_glossary
    formula_catalog = _coerce_formula_catalog(lead_outputs.get("formula_catalog"))
    if not formula_catalog and explorer_formulas:
        formula_catalog = [
            {"formula": item, "explanation": "", "usage": ""}
            for item in explorer_formulas
        ]
    style_guide = _coerce_str_list(lead_outputs.get("style_guide"), limit=12)
    if not style_guide:
        style_guide = list(plan.source_bundle.style_refs)

    _write_role_output(
        plan=plan,
        session_id=session_id,
        role_id="lead",
        key=f"{plan.project_id}.research.summary",
        payload={
            "project_id": plan.project_id,
            "summary": research_summary.strip(),
            'production_brief': brief,
            'humanizer': {k:evidence[k] for k in ('revision','version','runtime_sha256')},
            "source_highlights": source_highlights,
            "risk_flags": explorer_risk_flags,
            "llm_generation": lead_meta,
        },
    )
    _write_role_output(
        plan=plan,
        session_id=session_id,
        role_id="lead",
        key=f"{plan.project_id}.glossary",
        payload={
            "project_id": plan.project_id,
            "terms": glossary_terms,
            "llm_generation": lead_meta,
        },
    )
    _write_role_output(
        plan=plan,
        session_id=session_id,
        role_id="lead",
        key=f"{plan.project_id}.formula.catalog",
        payload={
            "project_id": plan.project_id,
            "items": formula_catalog,
            "llm_generation": lead_meta,
        },
    )
    _write_role_output(
        plan=plan,
        session_id=session_id,
        role_id="lead",
        key=f"{plan.project_id}.style.guide",
        payload={
            "project_id": plan.project_id,
            "items": style_guide,
            "llm_generation": lead_meta,
        },
    )
    _write_role_output(
        plan=plan,
        session_id=session_id,
        role_id="lead",
        key=f"{plan.project_id}.session.explorer.findings",
        payload={
            "project_id": plan.project_id,
            "story_beats": explorer_story_beats,
            "risk_flags": explorer_risk_flags,
            "source_highlights": source_highlights,
        },
    )
    _complete_task(plan, session_id, "summarize.research", "lead")
    return {
        "research_summary": research_summary.strip(),
        "glossary_terms": glossary_terms,
        "formula_catalog": formula_catalog,
        "style_guide": style_guide,
        "explorer_story_beats": explorer_story_beats,
        "explorer_risk_flags": explorer_risk_flags,
        "source_highlights": source_highlights,
    }


def replan_approved_visuals(*, plan: ProjectPlan, session_id: str, cfg: LLMRuntimeConfig,
                          prompt_cache: PromptSectionCache, visual_feedback: dict | None = None,
                          attempt: int = 0) -> dict[str, Any]:
    """Recheck new visual beats while preserving the user's accepted prose."""
    from .production_quality import (PRODUCTION_VERSION, fingerprint, script_content, source_fingerprint,
        policy_fingerprint, validate_script, require_script_audit)
    from .prompt_system import approved_visual_recipe, visual_reference_context, script_audit_recipe
    script = _require_output_payload(plan, session_id, f'{plan.project_id}.narration.script')
    original = script_content(script['script_outline'], script['narrative_contract'])
    quality = script.get('production_quality', {})
    if quality.get('version') != PRODUCTION_VERSION or quality.get('script_sha256') != fingerprint(original):
        raise ValueError('prepared_script_receipt_required')
    if quality.get('source_sha256') != source_fingerprint(plan):
        raise ValueError('approved_script_sources_changed')
    require_script_audit(quality['final_audit']['audit'], original, phase='previous_preparation',
                         narration_only=script.get('writing_version')==3 and quality['final_audit'].get('scope')=='narration')
    source_sha, policy_sha = source_fingerprint(plan), policy_fingerprint()
    prose_lock = fingerprint([(row['segment_id'],row['narration'],row['formulas']) for row in original['segments']])
    feedback_path = Path(plan.runtime_layout.session_context_root)/sanitize_identifier(session_id)/'artifacts/visual-plan-feedback.json'
    if visual_feedback is None and feedback_path.is_file():
        feedback = json.loads(feedback_path.read_text(encoding='utf-8'))
        if feedback.get('source_sha256') == source_sha and feedback.get('prose_lock_sha256') == prose_lock:
            visual_feedback = feedback.get('audit')
    planning_candidate = json.loads(json.dumps(original))
    for row in planning_candidate['segments']:
        row['estimated_seconds'] = math.ceil(len(re.sub(r'\s','',row['narration']))/4.5)+3
    context = _load_summarize_context(plan, session_id)
    revised, meta = _call_json_role(cfg=cfg, plan=plan, session_id=session_id, role_id='coordinator',
        stage=PipelineStage.PLAN, task_id='plan.storyboard', recipe=approved_visual_recipe(),
        payload={'candidate':planning_candidate, 'visual_references':visual_reference_context(),
                 'previous_visual_audit':visual_feedback, 'narration_user_accepted':True,
                 'timing_status':'pending_audio; estimates are conservative, actual WAV controls rendering',
                 'research_summary':context['research_summary']}, prompt_cache=prompt_cache)
    outline = _normalize_storyboard_outline(plan, revised.get('script_outline'))
    for row, planned in zip(outline, planning_candidate['segments']):
        row['estimated_seconds'] = planned['estimated_seconds']
    if any(a['narration'] != b['narration'] or a['formulas'] != b['formulas']
           for a,b in zip(script['script_outline'], outline)):
        raise ValueError('visual_replan_changed_accepted_script')
    narrative = script['narrative_contract']
    issues = validate_script(outline, narrative)
    if issues:
        raise ValueError('visual_replan_contract_failed:'+json.dumps(issues, ensure_ascii=False))
    candidate = script_content(outline, narrative)
    audit, _ = _call_json_role(cfg=cfg, plan=plan, session_id=session_id, role_id='reviewer',
        stage=PipelineStage.PLAN, task_id='plan.storyboard', recipe=script_audit_recipe(),
        payload={'candidate':candidate, 'candidate_sha256':fingerprint(candidate),
                 'narration_user_accepted':True,'timing_status':'pending_audio; actual WAV controls rendering',
                 'documents':_document_payloads(_load_sources(plan)['docs']),
                 'formula_catalog':context['formula_catalog']}, prompt_cache=prompt_cache)
    try:
        receipt = require_script_audit(audit, candidate, phase='approved_text_visual_recheck')
    except ValueError:
        feedback_path.parent.mkdir(parents=True,exist_ok=True)
        feedback_path.write_text(json.dumps({'source_sha256':source_sha,'prose_lock_sha256':prose_lock,
            'audit':audit},ensure_ascii=False,indent=2),encoding='utf-8')
        if attempt == 0:
            return replan_approved_visuals(plan=plan,session_id=session_id,cfg=cfg,prompt_cache=prompt_cache,
                                          visual_feedback=audit,attempt=1)
        raise
    if source_sha != source_fingerprint(plan) or policy_sha != policy_fingerprint():
        raise ValueError('inputs_changed_during_visual_replan')
    # No editorial pass: the same recheck covers the unchanged, accepted prose.
    quality = {**quality, 'script_sha256':fingerprint(candidate), 'source_sha256':source_sha,
        'policy_sha256':policy_sha, 'mathematical_audit':receipt, 'final_audit':receipt,
        'mode':'accepted_prose_visual_recheck', 'accepted_prose_sha256':fingerprint(
            [(row['segment_id'],row['narration'],row['formulas']) for row in outline])}
    script.update(script_outline=outline, production_quality=quality, llm_generation=meta)
    _write_role_output(plan=plan, session_id=session_id, role_id='coordinator',
                       key=f'{plan.project_id}.narration.script', payload=script)
    master = {**script, 'storyboard_master':revised.get('storyboard_master', {}),
              'handoff_notes':revised.get('handoff_notes', {})}
    _write_role_output(plan=plan, session_id=session_id, role_id='coordinator',
                       key=f'{plan.project_id}.storyboard.master', payload=master)
    return {'script_prepared':True, 'audio_pending':True, 'accepted_prose_preserved':True}



def reaudit_preserved_script(plan, session_id, cfg):
    """Re-review a migrated draft in place; only audit metadata may change."""
    from . import humanizer
    from .production_quality import (script_content,fingerprint,source_fingerprint,
        policy_fingerprint,require_script_audit,require_preproduction,PRODUCTION_VERSION)
    from .prompt_system import script_audit_recipe
    script=_require_output_payload(plan,session_id,f'{plan.project_id}.narration.script')
    text=script.get('full_narration') or ''.join(r['narration'] for r in script['script_outline'])
    candidate=script_content(script['script_outline'],script['narrative_contract'])
    evidence=json.loads((Path(plan.runtime_layout.project_context_dir)/'humanizer-evidence.json').read_text(encoding='utf-8'))
    baseline=script.get('production_quality',{}).get('humanizer',{}).get('baseline',text)
    brief=_load_summarize_context(plan,session_id)['production_brief']
    from .production_control import load_control
    from .production_assets import legacy_checkpoint_identity
    state=load_control(plan)
    try:
        previous_binding=legacy_checkpoint_identity(plan,'script',control=state)
        accepted=any(a.get('checkpoint')=='script' and a.get('binding')==previous_binding
                     for a in state.get('legacy_approvals',[]))
    except (ValueError,RuntimeError,OSError,KeyError):
        accepted=False
    payload={'audit_scope':'narration','candidate':candidate,'candidate_sha256':fingerprint(candidate),
        'narration_user_accepted':accepted,
        'full_narration':text,'production_brief':brief,'documents':_relevant_documents(plan,candidate),
        'humanizer_task':humanizer.stage('mathematical_audit',evidence,baseline=baseline,candidate=text)}
    audit,_=_call_json_role(plan=plan,session_id=session_id,cfg=cfg,role_id='reviewer',
        stage=PipelineStage.PLAN,task_id='plan.storyboard',recipe=script_audit_recipe(narration_only=True),
        payload=payload,prompt_cache=PromptSectionCache())
    receipt=require_script_audit(audit,candidate,phase='migrated_text_recheck',narration_only=True)
    script.update(writing_version=3,full_narration=text,focus_coverage=audit.get('focus_coverage',[]))
    humanizer.bind_text(text,script['script_outline'])
    script['production_quality']={**script.get('production_quality',{}),'version':PRODUCTION_VERSION,
        'script_sha256':fingerprint(candidate),'policy_sha256':policy_fingerprint(),
        'source_sha256':source_fingerprint(plan),'mathematical_audit':receipt,'final_audit':receipt,
        'humanizer':{'baseline':baseline,'final':humanizer.audit(evidence,baseline,text,audit.get('humanizer_review'))}}
    # A return leaves the exact candidate untouched and stops in the harness.
    require_preproduction(script,plan)
    _write_role_output(plan=plan,session_id=session_id,role_id='coordinator',
        key=f'{plan.project_id}.narration.script',payload=script)

def resume_prepared_audio(*, plan: ProjectPlan, session_id: str, cfg: LLMRuntimeConfig) -> dict[str, Any]:
    """Generate audio from the exact reviewed script without another rewrite."""
    from .production_quality import (require_preproduction, fingerprint, script_content, source_fingerprint,
        policy_fingerprint, require_script_audit, validate_script)
    script = _require_output_payload(plan, session_id, f'{plan.project_id}.narration.script')
    try:
        require_preproduction(script, plan)
    except ValueError as exc:
        if str(exc) != 'production_policy_changed:rerun_plan':
            raise
        from .prompt_system import script_audit_recipe
        candidate = script_content(script['script_outline'],script['narrative_contract'])
        quality = script['production_quality']
        if quality.get('source_sha256') != source_fingerprint(plan) or validate_script(candidate['segments'],candidate['narrative_contract']):
            raise ValueError('prepared_script_sources_or_contract_changed') from exc
        require_script_audit(quality['final_audit']['audit'],candidate,phase='previous_preparation',
                             narration_only=script.get('writing_version')==3 and quality['final_audit'].get('scope')=='narration')
        policy_sha = policy_fingerprint()
        narration_only = script.get('writing_version')==3
        audit_input={'candidate':candidate,'candidate_sha256':fingerprint(candidate),
            'narration_user_accepted':True,'timing_status':'pending_audio',
            'documents':_relevant_documents(plan,candidate)}
        if narration_only:
            from . import humanizer
            evidence=json.loads((Path(plan.runtime_layout.project_context_dir)/'humanizer-evidence.json').read_text(encoding='utf-8'))
            record=quality['humanizer']
            audit_input.update(audit_scope='narration',full_narration=script['full_narration'],
                production_brief=_load_summarize_context(plan,session_id)['production_brief'],
                humanizer_task=humanizer.stage('mathematical_audit',evidence,
                    baseline=record['baseline'],candidate=script['full_narration']))
        audit, _ = _call_json_role(cfg=cfg,plan=plan,session_id=session_id,role_id='reviewer',stage=PipelineStage.PLAN,
            task_id='plan.storyboard',recipe=script_audit_recipe(narration_only=narration_only),
            payload=audit_input,prompt_cache=PromptSectionCache())
        receipt = require_script_audit(audit,candidate,phase='accepted_text_policy_recheck',narration_only=narration_only)
        if narration_only:
            quality['humanizer']={**record,'final':humanizer.audit(evidence,record['baseline'],
                script['full_narration'],audit.get('humanizer_review'))}
            script['focus_coverage']=audit.get('focus_coverage',[])
            humanizer.focus_coverage(audit_input['production_brief'],script['focus_coverage'],script['full_narration'])
        if policy_sha != policy_fingerprint():
            raise ValueError('policy_changed_during_recheck')
        script['production_quality']={**quality,'policy_sha256':policy_sha,'mathematical_audit':receipt,
                                      'final_audit':receipt,'mode':'accepted_text_policy_recheck'}
        _write_role_output(plan=plan,session_id=session_id,role_id='coordinator',
                           key=f'{plan.project_id}.narration.script',payload=script)
        require_preproduction(script,plan)
    storyboard = _require_output_payload(plan, session_id, f'{plan.project_id}.storyboard.master')
    outline = script['script_outline']
    timing = _synthesize_and_build_timing(plan=plan, session_id=session_id,
        storyboard_outline=outline, handoff_notes=storyboard.get('handoff_notes', {}), cfg=cfg)
    timing['script_sha256'] = fingerprint(script_content(outline, script['narrative_contract']))
    path = Path(plan.runtime_layout.project_context_dir)/'timing_manifest.json'
    path.write_text(json.dumps(timing, ensure_ascii=False, indent=2), encoding='utf-8')
    current = _require_output_payload(plan, session_id, f'{plan.project_id}.narration.script')
    require_preproduction(current, plan)
    if fingerprint(script_content(current['script_outline'], current['narrative_contract'])) != timing['script_sha256']:
        raise ValueError('script_changed_during_audio')
    _complete_task(plan, session_id, 'plan.storyboard', 'coordinator')
    return {'reused_prepared_script': True, 'timing_manifest': str(path)}


def run_plan_stage(
    *,
    plan: ProjectPlan,
    session_id: str,
    cfg: LLMRuntimeConfig,
    prompt_cache: PromptSectionCache,
    synthesize_audio: bool = True,
    script_draft: str | None = None,
    use_prepared_script: bool = False,
) -> dict[str, Any]:
    if use_prepared_script:
        if script_draft or not synthesize_audio:
            raise ValueError('prepared_script_requires_audio_without_draft')
        return resume_prepared_audio(plan=plan, session_id=session_id, cfg=cfg)
    draft = json.loads(Path(script_draft).read_text(encoding='utf-8-sig')) if script_draft else None
    if draft is not None and (not isinstance(draft, dict) or draft.get('project_id') != plan.project_id
            or not isinstance(draft.get('planner_brief'), dict)
            or not isinstance(draft.get('narrative_contract'), dict)
            or not draft.get('script_outline')):
        raise ValueError('invalid_unreviewed_script_draft')
    summarize_context = _load_summarize_context(plan, session_id)
    research_summary = summarize_context["research_summary"]
    glossary_terms = summarize_context["glossary_terms"]
    formula_catalog = summarize_context["formula_catalog"]
    style_guide = summarize_context["style_guide"]
    explorer_story_beats = summarize_context["explorer_story_beats"]
    explorer_risk_flags = summarize_context["explorer_risk_flags"]
    source_highlights = summarize_context["source_highlights"]

    from . import humanizer
    evidence = json.loads((Path(plan.runtime_layout.project_context_dir)/'humanizer-evidence.json').read_text(encoding='utf-8'))

    planner_payload = {
        'production_brief':summarize_context['production_brief'],
        'humanizer_task':humanizer.stage('motivation',evidence),
        "project_id": plan.project_id,
        "title": plan.title,
        "segments": [segment.to_dict() for segment in plan.segments],
        "research_summary": research_summary,
        "glossary_terms": glossary_terms,
        "formula_catalog": formula_catalog,
        "style_guide": style_guide,
        "explorer_findings": {
            "story_beats": explorer_story_beats,
            "risk_flags": explorer_risk_flags,
            "source_highlights": source_highlights,
        },
    }
    planner_outputs, planner_meta = (draft['planner_brief'], {'source':'unreviewed_script_draft'}) if draft else _call_json_role(
        cfg=cfg,
        plan=plan,
        session_id=session_id,
        role_id="planner",
        stage=PipelineStage.PLAN,
        task_id="plan.research_brief",
        recipe=planner_recipe(),
        payload=planner_payload,
        prompt_cache=prompt_cache,
    )
    planner_brief = {
        "segment_priorities": _normalize_segment_priorities(
            plan,
            planner_outputs.get("segment_priorities"),
        ),
        "must_checks": _coerce_str_list(planner_outputs.get("must_checks"), limit=12),
        "risk_flags": _coerce_str_list(planner_outputs.get("risk_flags"), limit=12)
        or explorer_risk_flags,
        "visual_briefs": planner_outputs.get("visual_briefs", []),
        "narrative_arc": _coerce_str_list(planner_outputs.get("narrative_arc"), limit=8),
    }
    persist_agent_message(
        plan=plan,
        session_id=session_id,
        event_type=EventType.WORKER_PROGRESS,
        role_id="planner",
        stage=PipelineStage.PLAN,
        task_id="plan.research_brief",
        payload={"progress_label": "build_plan_brief"},
    )
    _complete_task(plan, session_id, "plan.research_brief", "planner")
    persist_agent_message(
        plan=plan,
        session_id=session_id,
        event_type=EventType.WORKER_RESULT,
        role_id="planner",
        stage=PipelineStage.PLAN,
        task_id="plan.research_brief",
        payload={
            "summary": "Planner brief prepared.",
            "brief": planner_brief,
            "llm_generation": planner_meta,
        },
    )

    coordinator_payload = {
        "project_id": plan.project_id,
        "title": plan.title,
        "audience": plan.source_bundle.audience,
        "style_refs": style_guide,
        "segments": [segment.to_dict() for segment in plan.segments],
        "research_summary": research_summary,
        "glossary_terms": glossary_terms,
        "formula_catalog": formula_catalog,
        "planner_brief": planner_brief,
        "story_beats": explorer_story_beats,
        "source_highlights": source_highlights,
        "seed_storyboard_outline": _default_storyboard_outline(plan),
    }
    from .prompt_system import continuous_script_recipe, humanizer_edit_recipe, script_audit_recipe, script_repair_recipe
    from .production_quality import (PRODUCTION_VERSION, fingerprint, script_content, policy_fingerprint,
                                     source_fingerprint, validate_script, require_script_audit, NARRATION_PROFILE)
    from . import humanizer
    from .production_control import sync_script_segments
    evidence = json.loads((Path(plan.runtime_layout.project_context_dir)/'humanizer-evidence.json').read_text(encoding='utf-8'))
    brief = summarize_context['production_brief']
    source_sha, policy_sha = source_fingerprint(plan), policy_fingerprint()
    source_documents = _relevant_documents(plan, coordinator_payload)
    coordinator_payload.update(production_brief=brief, humanizer_task=humanizer.stage('exposition',evidence))
    treatment, _ = ({'full_narration':draft.get('full_narration') or humanizer.full_text(draft['script_outline']),
                      'narrative_contract':draft['narrative_contract']}, {}) if draft else _call_json_role(
        cfg=cfg,plan=plan,session_id=session_id,role_id='coordinator',stage=PipelineStage.PLAN,
        task_id='plan.storyboard',recipe=continuous_script_recipe(),
        payload={**coordinator_payload,'documents':source_documents},prompt_cache=prompt_cache)
    continuous, narrative = treatment.get('full_narration'), treatment.get('narrative_contract')
    if not isinstance(narrative,dict):
        raise ValueError('narrative_contract_required')
    baseline_text = continuous
    storyboard_outline = humanizer.text_outline(continuous,narrative,_extract_formulas(continuous),[s.id for s in plan.segments])
    if isinstance((draft or {}).get('revision_request'),dict):
        repaired, _ = _call_json_role(cfg=cfg,plan=plan,session_id=session_id,role_id='coordinator',
            stage=PipelineStage.PLAN,task_id='plan.storyboard',recipe=script_repair_recipe(),
            payload={'candidate':script_content(storyboard_outline,narrative),'full_narration':continuous,
                'audit':draft['revision_request'],'documents':source_documents,'production_brief':brief},
            prompt_cache=prompt_cache)
        continuous = repaired.get('full_narration')
        narrative = repaired.get('narrative_contract',narrative)
        storyboard_outline = humanizer.text_outline(continuous,narrative,_extract_formulas(continuous),[s.id for s in plan.segments])
    # Temporary paragraph views exist only to let the existing reviewer quote
    # adjacent prose. No scene count/medium is imposed on the writer or editor.
    from .execution_control import repair_limit
    from .failure import failure_feedback
    correction_limit = repair_limit(plan)
    for attempt in range(1+correction_limit):
        baseline = script_content(storyboard_outline,narrative)
        audit_input = {'audit_scope':'narration','candidate':baseline,'candidate_sha256':fingerprint(baseline),
            'full_narration':continuous,'production_brief':brief,'documents':source_documents,
            'research_summary':research_summary,'formula_catalog':formula_catalog,
            'humanizer_task':humanizer.stage('mathematical_audit',evidence,
                baseline=continuous,candidate=continuous)}
        math_audit, _ = _call_json_role(cfg=cfg,plan=plan,session_id=session_id,
            role_id='reviewer',stage=PipelineStage.PLAN,task_id='plan.storyboard',
            recipe=script_audit_recipe(narration_only=True),payload=audit_input,prompt_cache=prompt_cache)
        try:
            math_receipt = require_script_audit(math_audit,baseline,phase='mathematical_audit',mathematical_only=True,
                                                 narration_only=True)
            upstream_audit = humanizer.audit(evidence,continuous,continuous,math_audit.get('humanizer_review'))
            break
        except ValueError as exc:
            if attempt >= correction_limit:
                raise
            repaired, _ = _call_json_role(cfg=cfg,plan=plan,session_id=session_id,
                role_id='coordinator',stage=PipelineStage.PLAN,task_id='plan.storyboard',
                recipe=script_repair_recipe(),payload={**audit_input,'audit':math_audit,
                    'local_validation_error':failure_feedback(exc),
                    'revision_request':(draft or {}).get('revision_request')},prompt_cache=prompt_cache)
            continuous = repaired.get('full_narration')
            narrative = repaired.get('narrative_contract',narrative)
            storyboard_outline = humanizer.text_outline(continuous,narrative,_extract_formulas(continuous),[s.id for s in plan.segments])
    baseline_text = continuous
    edited, editor_meta = _call_json_role(cfg=cfg,plan=plan,session_id=session_id,
        role_id='coordinator',stage=PipelineStage.PLAN,task_id='plan.storyboard',
        recipe=humanizer_edit_recipe(),
        # Editorial already receives the exact manuscript, source windows and
        # Humanizer reconstruction. Old planning/scene seeds only duplicate
        # context here and can push the request past the script input limit.
        payload={'project_id':plan.project_id,'title':plan.title,'audience':plan.source_bundle.audience,
            'candidate':baseline,'full_narration':continuous,
            'documents':source_documents,'production_brief':brief,'mathematical_audit':math_receipt,
            'humanizer_task':humanizer.stage('editorial',evidence,baseline=continuous,
                candidate=continuous,audit=upstream_audit)},prompt_cache=prompt_cache)
    full_narration = edited.get('full_narration')
    narrative = edited.get('narrative_contract',narrative)
    storyboard_outline = humanizer.text_outline(full_narration,narrative,_extract_formulas(full_narration),[s.id for s in plan.segments])
    humanizer.bind_text(full_narration,storyboard_outline)
    if validate_script(storyboard_outline,narrative):
        raise ValueError('edited_script_contract_failed')
    candidate = script_content(storyboard_outline,narrative)
    for final_attempt in range(1+correction_limit):
        final_input={**audit_input,'candidate':candidate,'baseline':baseline,'mathematical_audit':math_receipt,
            'candidate_sha256':fingerprint(candidate),'full_narration':full_narration,
            'documents':_relevant_documents(plan,candidate),
            'humanizer_task':humanizer.stage('mathematical_audit',evidence,
                baseline=baseline_text,candidate=full_narration)}
        final_audit, _ = _call_json_role(cfg=cfg,plan=plan,session_id=session_id,
            role_id='reviewer',stage=PipelineStage.PLAN,task_id='plan.storyboard',
            recipe=script_audit_recipe(narration_only=True),payload=final_input,prompt_cache=prompt_cache)
        try:
            final_receipt=require_script_audit(final_audit,candidate,phase='final_audit',narration_only=True)
            final_upstream=humanizer.audit(evidence,baseline_text,full_narration,final_audit.get('humanizer_review'))
            focus_checks=final_audit.get('focus_coverage',[])
            humanizer.focus_coverage(brief,focus_checks,full_narration)
            break
        except ValueError as exc:
            if final_attempt >= correction_limit:
                raise
            _log_progress(session_id,'script-repair','最终审核退回，按具体意见返修并重新完整审核')
            edited,editor_meta=_call_json_role(cfg=cfg,plan=plan,session_id=session_id,
                role_id='coordinator',stage=PipelineStage.PLAN,task_id='plan.storyboard',recipe=script_repair_recipe(),
                payload={**final_input,'audit':final_audit,'local_validation_error':failure_feedback(exc),
                         'protected_baseline':baseline_text},prompt_cache=prompt_cache)
            full_narration=edited['full_narration'];narrative=edited['narrative_contract']
            storyboard_outline=humanizer.text_outline(full_narration,narrative,_extract_formulas(full_narration),[s.id for s in plan.segments])
            humanizer.bind_text(full_narration,storyboard_outline)
            if validate_script(storyboard_outline,narrative):
                raise ValueError('repaired_script_contract_failed')
            candidate=script_content(storyboard_outline,narrative)
    if source_sha != source_fingerprint(plan) or policy_sha != policy_fingerprint():
        raise ValueError('inputs_changed_during_script_preparation')
    production_quality = {'version':PRODUCTION_VERSION,'script_sha256':fingerprint(candidate),
        'narration_profile':dict(NARRATION_PROFILE),'source_sha256':source_sha,'policy_sha256':policy_sha,
        'mathematical_audit':math_receipt,'final_audit':final_receipt,'humanizer_revision':humanizer.REVISION,
        'humanizer':{'baseline':baseline_text,'mathematical':upstream_audit,'final':final_upstream}}
    sync_script_segments(plan,storyboard_outline)
    coordinator_outputs = edited
    coordinator_meta = editor_meta
    # Narrative and visual plan come from one final edited version.
    for key in ("storyboard_master", "handoff_notes"):
        if isinstance(edited.get(key), dict) and edited[key]:
            coordinator_outputs[key] = edited[key]
    handoff_notes = coordinator_outputs.get("handoff_notes")
    if not isinstance(handoff_notes, dict):
        handoff_notes = {}
    for row in storyboard_outline:
        handoff_notes.setdefault(row['segment_id'],{'narration_text':row['narration'],
            'purpose':row['purpose'],'input_state':row['input_state'],'output_state':row['output_state']})
    storyboard_master = coordinator_outputs.get("storyboard_master")
    if not isinstance(storyboard_master, dict):
        storyboard_master = {}
    storyboard_master.setdefault('segments',storyboard_outline)

    _write_role_output(
        plan=plan,
        session_id=session_id,
        role_id="coordinator",
        key=f"{plan.project_id}.narration.script",
        payload={
            "project_id": plan.project_id,
            "task_id": "plan.storyboard",
            "output_key": f"{plan.project_id}.narration.script",
            "script_outline": storyboard_outline,
            "full_narration": full_narration,
            "writing_version": 3,
            "focus_coverage": focus_checks,
            "narrative_contract": narrative,
            "production_quality": production_quality,
            "style": style_guide,
            "planner_brief": planner_brief,
            "llm_generation": coordinator_meta,
        },
    )
    _write_role_output(
        plan=plan,
        session_id=session_id,
        role_id="coordinator",
        key=f"{plan.project_id}.storyboard.master",
        payload={
            "project_id": plan.project_id,
            "task_id": "plan.storyboard",
            "output_key": f"{plan.project_id}.storyboard.master",
            "script_outline": storyboard_outline,
            "full_narration": full_narration,
            "writing_version": 3,
            "focus_coverage": focus_checks,
            "narrative_contract": narrative,
            "production_quality": production_quality,
            "storyboard_master": storyboard_master,
            "handoff_notes": handoff_notes,
            "planner_brief": planner_brief,
            "llm_generation": coordinator_meta,
        },
    )
    _write_role_output(
        plan=plan,
        session_id=session_id,
        role_id="coordinator",
        key=f"{plan.project_id}.session.handoff",
        payload={
            "project_id": plan.project_id,
            "stage": "plan",
            "handoff_notes": handoff_notes,
            "storyboard_outline": storyboard_outline,
            "planner_brief": planner_brief,
            "llm_generation": coordinator_meta,
        },
    )
    if not synthesize_audio:
        return {"script_prepared":True,"audio_pending":True,
                "script_sha256":production_quality["script_sha256"],"narrative_contract":narrative}
    timing_manifest = _synthesize_and_build_timing(
        plan=plan,
        session_id=session_id,
        storyboard_outline=storyboard_outline,
        handoff_notes=handoff_notes,
        cfg=cfg,
    )
    timing_manifest["script_sha256"] = production_quality["script_sha256"]
    timing_path = Path(plan.runtime_layout.project_context_dir) / "timing_manifest.json"
    timing_path.write_text(json.dumps(timing_manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    if timing_manifest:
        for seg_id, seg_timing in timing_manifest.get("segments", {}).items():
            if seg_id in handoff_notes:
                handoff_notes[seg_id]["duration_seconds"] = seg_timing["duration_seconds"]
    _complete_task(plan, session_id, "plan.storyboard", "coordinator")
    return {
        "planner_brief": planner_brief,
        "storyboard_outline": storyboard_outline,
        "handoff_notes": handoff_notes,
    }


def run_dispatch_stage(
    *,
    plan: ProjectPlan,
    session_id: str,
    segment_id: str | None = None,
    shot_id: str | None = None,
    segment_ids: list[str] | None = None,
) -> dict[str, Any]:
    from .production_quality import require_preproduction,require_audio_timing
    script_payload = _require_output_payload(plan, session_id, f"{plan.project_id}.narration.script")
    require_preproduction(script_payload,plan)
    require_audio_timing(plan,script_payload)
    summarize_context = _load_summarize_context(plan, session_id)
    plan_context = _load_plan_context(plan, session_id)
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
        previous = _read_output_payload(plan,session_id,f'{plan.project_id}.review.evidence') or {}
        existing = {}
        specs={}
        for entry in previous.get('render_evidence',[]):
            receipt = entry.get('metadata',{}).get('swiss_production',{})
            if entry.get('segment_id') == segment_id and receipt:
                from .swiss_production import sha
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
    from .swiss_production import validate_shot_plan, write_index
    from .prompt_system import swiss_shot_plan_recipe, visual_reference_context
    html_entries = [row for row in storyboard_outline
                    if (not segment_id or row['segment_id'] == segment_id)
                    and _planned_primary_worker_path(planner_brief, row['segment_id']) != 'manim'
                    and _planned_primary_worker_path(planner_brief, row['segment_id']) != 'svg'
                    and any(t.owner_role == 'html_worker' and _segment_id_from_task(t) == row['segment_id']
                            for t in plan.execution_tasks if t.stage == PipelineStage.DISPATCH)]
    current_master = _require_output_payload(plan,session_id,f'{plan.project_id}.storyboard.master')
    locked_shots = [s for s in current_master.get('swiss_shots', [])
                    if any(e['segment_id']==s['segment_id'] for e in html_entries)]
    if html_entries and locked_shots:
        validate_shot_plan(locked_shots, html_entries)
        shared_context['swiss_shots'] = locked_shots
    elif html_entries:
        shot_payload = {'entries':html_entries, 'visual_references':visual_reference_context(),
                        'narrative_contract':script_payload['narrative_contract']}
        for attempt in range(2):
            shot_reply, _ = _call_json_role(cfg=load_llm_runtime_config(), plan=plan, session_id=session_id,
                role_id='coordinator', stage=PipelineStage.PLAN, task_id='plan.storyboard',
                recipe=swiss_shot_plan_recipe(), payload=shot_payload, prompt_cache=PromptSectionCache())
            diagnostic = Path(plan.runtime_layout.session_context_root)/sanitize_identifier(session_id)/'artifacts'/'swiss-shot-plan.json'
            diagnostic.parent.mkdir(parents=True, exist_ok=True)
            diagnostic.write_text(json.dumps(shot_reply, ensure_ascii=False, indent=2), encoding='utf-8')
            try:
                validate_shot_plan(shot_reply.get('swiss_shots'), html_entries)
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
            _complete_task_without_outputs(plan, session_id, task.id, worker_role)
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
        dispatch_workers = min(len(runnable_entries), _read_dispatch_worker_limit(default=3))
        for entry in runnable_entries:
            task = entry["task"]
            worker_role = entry["worker_role"]
            persist_agent_message(
                plan=plan,
                session_id=session_id,
                event_type=EventType.WORKER_PROGRESS,
                role_id=worker_role,
                stage=PipelineStage.DISPATCH,
                task_id=task.id,
                payload={"progress_label": "start_render"},
            )
        success_by_task_id: dict[str, Any] = {}
        with ThreadPoolExecutor(max_workers=dispatch_workers) as pool:
            future_to_entry = {
                pool.submit(
                    render_with_worker,
                    plan=plan,
                    segment=entry["segment"],
                    task=entry["task"],
                    session_id=session_id,
                    shared_context=shared_context,
                    prompt_cache=PromptSectionCache(),
                ): entry
                for entry in runnable_entries
            }
            for future in as_completed(future_to_entry):
                entry = future_to_entry[future]
                task = entry["task"]
                worker_role = entry["worker_role"]
                try:
                    render_result = future.result()
                    success_by_task_id[task.id] = render_result
                except WorkerExecutionError as exc:
                    failure_by_task_id[task.id] = str(exc)
                    persist_agent_message(
                        plan=plan,
                        session_id=session_id,
                        event_type=EventType.WORKER_BLOCKER,
                        role_id=worker_role,
                        stage=PipelineStage.DISPATCH,
                        task_id=task.id,
                        payload={"blocked_reason": str(exc)},
                    )
                except Exception as exc:  # pragma: no cover
                    reason = f"unexpected_render_error:{type(exc).__name__}:{exc}"
                    failure_by_task_id[task.id] = reason
                    persist_agent_message(
                        plan=plan,
                        session_id=session_id,
                        event_type=EventType.WORKER_BLOCKER,
                        role_id=worker_role,
                        stage=PipelineStage.DISPATCH,
                        task_id=task.id,
                        payload={"blocked_reason": reason},
                    )
        for entry in runnable_entries:
            task = entry["task"]
            worker_role = entry["worker_role"]
            segment = entry["segment"]
            if task.id in failure_by_task_id:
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
                continue
            render_result = success_by_task_id[task.id]
            output_paths: list[str] = []
            for output_key in task.required_outputs:
                _ensure_role_ownership(plan, worker_role, [output_key])
                payload = {
                    "project_id": plan.project_id,
                    "task_id": task.id,
                    "output_key": output_key,
                    "render_summary": render_result.summary,
                    "artifact_files": render_result.artifact_files,
                    "artifact_metadata": render_result.metadata,
                }
                output_paths.append(str(write_output_key(plan, session_id, output_key, payload)))
            _complete_task(plan, session_id, task.id, worker_role)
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
    if segment_id or segment_ids is not None:
        previous = _read_output_payload(plan, session_id, f"{plan.project_id}.review.evidence") or {}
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
    review_evidence_path = _write_role_output(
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
    for task_id, reason in failure_by_task_id.items():
        raise RuntimeError(f"render_failed:{task_id}:{reason}")
    return {
        "render_evidence": render_evidence,
        "rendered_tasks": [task.id for task in render_tasks],
        "review_evidence": str(review_evidence_path),
    }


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
) -> dict[str, Any]:
    from .production_quality import require_current_production
    from .swiss_production import skill_context, shot_review_evidence
    require_current_production(plan, session_id)
    summarize_context = _load_summarize_context(plan, session_id)
    plan_context = _load_plan_context(plan, session_id)
    review_evidence_payload = _require_output_payload(
        plan, session_id, f"{plan.project_id}.review.evidence"
    )
    render_evidence = review_evidence_payload.get("render_evidence")
    if not isinstance(render_evidence, list):
        render_evidence = []
    render_evidence = [item for item in render_evidence if isinstance(item, dict)]
    from .artifact_store import review_input_bindings

    bindings = review_input_bindings(plan, session_id)
    schema_evidence_checks = _build_schema_evidence_checks(plan_context, render_evidence)
    script_version = _require_output_payload(plan, session_id, f'{plan.project_id}.narration.script')
    from .review_evidence import review_units, audit_visual_units, compact_final_payload
    units = review_units(plan,render_evidence,script_version)
    unit_audits = audit_visual_units(plan,session_id,cfg,units,_call_json_role)
    reviewer_payload = compact_final_payload(plan,script_version,render_evidence,unit_audits)
    reviewer_payload['research_summary'] = summarize_context['research_summary']
    reviewer_payload['schema_evidence_checks'] = schema_evidence_checks
    review_error: str | None = None
    try:
        review_draft, review_meta = _call_json_role(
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
    from .swiss_production import require_swiss_review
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
        "risk_notes": _coerce_str_list(review_draft.get("risk_notes"), limit=12),
        "must_check": _coerce_str_list(review_draft.get("must_check"), limit=12),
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


def run_to_review(
    plan: ProjectPlan,
    session_id: str,
    source_manifest: str,
) -> dict[str, Any]:
    """把计划推进到 REVIEW 阶段（含 review.draft）。"""
    _log_progress(session_id, "run-to-review", f"start project={plan.project_id}")
    from .stage_orchestrator import run_all

    orchestrated = run_all(
        plan=plan,
        session_id=session_id,
        source_manifest=source_manifest,
    )
    review_data = orchestrated.get("runner_results", {}).get("review", {}).get("data", {})
    rendered_tasks = orchestrated.get("runner_results", {}).get("dispatch", {}).get("data", {}).get("rendered_tasks", [])
    return {
        **orchestrated,
        "project_id": plan.project_id,
        "session_id": session_id,
        "current_stage": plan.current_stage.value,
        "rendered_tasks": rendered_tasks,
        "review_status": review_data.get("review_status", "pending"),
        "review_evidence": review_data.get("review_evidence"),
    }


def load_manifest_payload(manifest_path: Path) -> dict[str, Any]:
    return json.loads(manifest_path.read_text(encoding="utf-8"))
