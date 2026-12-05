"""生产与独立文本角色共用执行骨架，保留各入口的验证和落盘契约。"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from .bootstrap import sanitize_identifier
from .context_assembly import PromptSectionCache
from .contract_store import (coordinator_outline, load_contract_for_role,
                             normalize_role_output, validate_role_output)
from .execution_control import controlled_role
from .failure import classify_failure
from .ingest import extract_formulas, load_source_context
from .llm_client import (
    LLMRuntimeConfig,
    generate_json_for_role,
    generate_text_for_role,
    load_llm_runtime_config,
)
from .models import PipelineStage, ProjectPlan
from .ownership import ensure_role_can_write_key
from .prompt_system import (
    PromptBundle,
    PromptRecipe,
    build_prompt_bundle,
    coordinator_recipe,
    explorer_recipe,
    html_worker_recipe,
    lead_summary_recipe,
    manim_generate_recipe,
    planner_recipe,
    reviewer_recipe,
    svg_worker_recipe,
)
from .runtime_store import log_progress, persist_context_packet
from .trace_store import LLMTrace, persist_llm_trace


@dataclass(slots=True)
class RoleExecutionResult:
    role_id: str
    stage: str
    output: dict[str, Any] | str
    llm_meta: dict[str, Any]
    duration_ms: int


_RECIPE_REGISTRY: dict[str, Any] = {
    "explorer": explorer_recipe,
    "lead": lead_summary_recipe,
    "planner": planner_recipe,
    "coordinator": coordinator_recipe,
    "reviewer": reviewer_recipe,
    "html_worker": html_worker_recipe,
    "manim_worker": manim_generate_recipe,
    "svg_worker": svg_worker_recipe,
}

_TEXT_OUTPUT_ROLES = {"html_worker", "manim_worker", "svg_worker"}


def _validate_production_response(raw, *, role_id, recipe, plan, payload, validate):
    # Check the wire before normalization can fill missing content or decisions.
    wire = dict(raw)
    if role_id == 'lead' and 'research_summary' not in wire and 'summary' in wire:
        wire['research_summary'] = wire['summary']
    if role_id == 'coordinator' and recipe.name not in {
            'continuous-script', 'humanizer-editorial', 'script-repair', 'audio-visual-plan', 'swiss-shot-plan', 'visual-preparation'}:
        wire['script_outline'] = coordinator_outline(wire)
    schema_error = validate_role_output(role_id, wire, recipe.name)
    if schema_error:
        raise ValueError('schema_validation_failed:' + schema_error)
    if role_id == 'coordinator' and recipe.name in {'coordinator-storyboard', 'approved-visual-plan'}:
        rows = wire.get('script_outline')
        if (not isinstance(rows, list) or any(not isinstance(r, dict) for r in rows)
                or [r.get('segment_id') for r in rows] != [s.id for s in plan.segments]
                or any(not isinstance(r.get('narration') or r.get('narration_text'), str)
                       or not (r.get('narration') or r.get('narration_text')).strip() for r in rows)):
            raise ValueError('coordinator_segment_coverage_invalid:preserve_input_segment_id_and_narration')
    parsed = (wire if recipe.name in {'audio-visual-plan', 'swiss-shot-plan', 'visual-preparation'}
              else normalize_role_output(role_id, wire, plan))
    schema_error = validate_role_output(role_id, parsed, recipe.name)
    if schema_error:
        raise ValueError('schema_validation_failed:' + schema_error)
    if recipe.name == 'script-preflight' and payload.get('humanizer_task'):
        from . import humanizer
        from .production_quality import require_script_audit
        task = payload['humanizer_task']
        parsed = require_script_audit(parsed, payload['candidate'], phase='review_protocol', contract_only=True,
                                     narration_only=payload.get('audit_scope') == 'narration')['audit']
        parsed['humanizer_review'] = humanizer.normalize_review(
            humanizer.source_documents(load_source_context(plan)['docs']), payload['full_narration'],
            parsed.get('humanizer_review'), task['reconstruction']['reconstruction_sha256'])
        humanizer.focus_coverage(payload.get('production_brief', []), parsed.get('focus_coverage', []), payload['full_narration'])
        if payload.get('approved_narrative') and payload.get('baseline'):
            from .production_quality import require_narrative_audit
            require_narrative_audit(parsed, payload['candidate'], payload['approved_narrative'], contract_only=True)
    if role_id == 'coordinator' and recipe.name in {'continuous-script', 'humanizer-editorial', 'script-repair'}:
        from . import humanizer
        from .production_quality import validate_script
        text, narrative = parsed.get('full_narration'), parsed.get('narrative_contract')
        outline = humanizer.text_outline(text, narrative, extract_formulas(text), [s.id for s in plan.segments])
        issues = validate_script(outline, narrative)
        if issues:
            raise ValueError('script_content_contract_failed:' + json.dumps(issues, ensure_ascii=False))
        if plan.source_bundle.creative_brief:
            from .context_assembly import approved_narrative
            route = approved_narrative(plan)['route']
            if any(narrative.get(key) != route[key] for key in ('central_question', 'throughline', 'ending_answer')):
                raise ValueError('approved_narrative_contract_changed')
    if recipe.name == 'swiss-shot-plan':
        from .swiss_production import validate_shot_plan
        parsed['swiss_shots']=validate_shot_plan(parsed.get('swiss_shots'), payload['entries'],normalize=True)
    return validate(parsed) if validate else parsed


def _execute_role(
    *, cfg, plan, session_id, role_id, stage, task_id, recipe, payload,
    prompt_cache, production, persist=True, allow_disallowed_stage=False,
    images=None, validate=None,
) -> RoleExecutionResult:
    """Shared implementation; only the two public entry points open a scope."""
    bundle = build_prompt_bundle(
        plan=plan, session_id=session_id, role_id=role_id, stage=stage,
        recipe=recipe, payload=payload, cache=prompt_cache,
        allow_disallowed_stage=allow_disallowed_stage,
    )
    if persist:
        persist_context_packet(
            plan=plan, session_id=session_id, packet=bundle.packet,
            prompt_sections=bundle.prompt_sections,
        )
    context_keys = [item.get('key') for item in bundle.packet.get('context_specs', [])
                    if isinstance(item, dict) and isinstance(item.get('key'), str)]
    t0 = time.perf_counter()
    if production:
        trace_id = f'{sanitize_identifier(session_id)}-{sanitize_identifier(role_id)}-{uuid4().hex}'
        from .execution_control import progress_event, PART_LABELS
        label = PART_LABELS.get(recipe.name, '模型任务')
        progress_event('task',task_id,label,state='started',step=recipe.name,trace_id=trace_id)
    route_label, meta = 'unknown', {}
    text_output = not production and role_id in _TEXT_OUTPUT_ROLES
    try:
        if text_output:
            output, meta = generate_text_for_role(
                cfg=cfg, role_id=role_id, instructions=bundle.system_prompt, prompt=bundle.user_prompt,
            )
        else:
            def validate_response(raw):
                if production:
                    return _validate_production_response(raw, role_id=role_id, recipe=recipe,
                                                         plan=plan, payload=payload, validate=validate)
                error = validate_role_output(role_id, raw, recipe.name)
                if error:
                    raise ValueError('schema_validation_failed:' + error)
                return raw

            output, meta = generate_json_for_role(
                cfg=cfg, role_id=role_id, instructions=bundle.system_prompt, prompt=bundle.user_prompt,
                validate=validate_response, contract=load_contract_for_role(role_id, recipe.name),
                **({'images': images} if images else {}),
            )
            if not production:
                schema_error = validate_role_output(role_id, output)
                if schema_error:
                    raise ValueError(f'schema_validation_failed:{schema_error}')
        if production:
            if stage == PipelineStage.PLAN and recipe.name in {
                    'continuous-script', 'coordinator-storyboard', 'humanizer-editorial',
                    'script-preflight', 'script-repair', 'approved-visual-plan'}:
                candidate_dir = Path(plan.runtime_layout.session_context_root) / sanitize_identifier(session_id) / 'script-preparation'
                candidate_dir.mkdir(parents=True, exist_ok=True)
                from .runtime_store import _write_json
                _write_json(candidate_dir / f'{sanitize_identifier(trace_id)}.json',
                            {'recipe': recipe.name, 'role_id': role_id, 'writing_version': 3,
                             'recorded_at_ns': time.time_ns(),
                             'response': output, 'request': meta.get('request', {})})
            route_label = str(meta.get('route') or 'unknown')
            progress_event('task',task_id,label,state='completed',job_done=True,step=recipe.name,
                elapsed_seconds=time.perf_counter()-t0,trace_id=trace_id,
                outcome=('需要修改' if output.get('status') in {'block', 'revise', 'needs_revision'} or
                    any(c.get('status') in {'block','missing','fail','revise','issue'} for c in output.get('evidence_checks', [])) or
                    output.get('return_recommendation_if_needed', {}).get('should_return') is True
                    else '响应已校验；产物与批准另行确认'))
        else:
            trace_id = f'{role_id}-{int(time.time() * 1000)}'
            route_label = str(meta.get('route') or 'unknown')
        timestamp = (datetime.now(timezone.utc).isoformat() if production
                     else time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()))
        # Excerpts/keys are evaluated before the clock, as in both original APIs.
        excerpt = output[:2000] if text_output else json.dumps(output, ensure_ascii=False)[:2000]
        output_keys = [] if text_output else list(output.keys())
        duration_ms = int((time.perf_counter() - t0) * 1000)
        persist_llm_trace(
            plan=plan, session_id=session_id,
            trace=LLMTrace.for_text_role(
                trace_id=trace_id, role_id=role_id, stage=stage.value, task_id=task_id,
                timestamp=timestamp, input_context_keys=context_keys, prompt_sections=bundle.prompt_sections,
                model_route=route_label, model_output_excerpt=excerpt, parsed_output_keys=output_keys,
                schema_validation='n/a' if text_output else 'pass', duration_ms=duration_ms, meta=meta,
                retry_count=int(meta.get('correction_rounds', 0)) if production else 0, failure_reason=None,
            ),
        )
        if not production:
            duration_ms = int((time.perf_counter() - t0) * 1000)
        return RoleExecutionResult(role_id=role_id, stage=stage.value, output=output, llm_meta=meta,
                                   duration_ms=duration_ms)
    except Exception as exc:
        if production:
            progress_event('task',task_id,label,state='failed',detail=str(exc)[:600],step=recipe.name,trace_id=trace_id)
        # Standalone role-exec historically records successful calls only.
        if not production:
            raise
        category = classify_failure(exc)
        persist_llm_trace(
            plan=plan, session_id=session_id,
            trace=LLMTrace.for_text_role(
                trace_id=trace_id, role_id=role_id, stage=stage.value, task_id=task_id,
                timestamp=datetime.now(timezone.utc).isoformat(), input_context_keys=context_keys,
                prompt_sections=bundle.prompt_sections, model_route=route_label,
                model_output_excerpt=str(exc)[:2000], parsed_output_keys=[],
                schema_validation=f'fail:{category.value}', duration_ms=int((time.perf_counter() - t0) * 1000),
                meta={'token_usage': meta.get('token_usage') or getattr(exc, 'metadata', {}).get('usage'),
                      'request': meta.get('request') or getattr(exc, 'metadata', {})},
                retry_count=int(getattr(exc, 'metadata', {}).get('correction_rounds', 0)),
                failure_reason=f'{category.value}:{exc}',
            ),
        )
        raise


@controlled_role
def call_json_role(
    *, cfg: LLMRuntimeConfig, plan: ProjectPlan, session_id: str, role_id: str,
    stage: PipelineStage, task_id: str, recipe: PromptRecipe, payload: dict[str, Any],
    prompt_cache: PromptSectionCache, allow_disallowed_stage: bool = False,
    images: list[dict] | None = None, validate=None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Production JSON call with raw schema and stage-specific content checks."""
    result = _execute_role(
        cfg=cfg, plan=plan, session_id=session_id, role_id=role_id, stage=stage,
        task_id=task_id, recipe=recipe, payload=payload, prompt_cache=prompt_cache,
        production=True, allow_disallowed_stage=allow_disallowed_stage, images=images, validate=validate,
    )
    return result.output, result.llm_meta


class RoleExecutor:
    """统一的角色执行入口。"""

    def __init__(self, role_id: str, cfg: LLMRuntimeConfig | str | None = None):
        if role_id not in _RECIPE_REGISTRY:
            raise ValueError(f"unknown_role: {role_id}")
        self.role_id = role_id
        if cfg == "skip":
            self._cfg = None  # type: ignore[assignment]
        else:
            self._cfg = cfg or load_llm_runtime_config()
        self._recipe = _RECIPE_REGISTRY[role_id]()

    @property
    def recipe(self) -> PromptRecipe:
        return self._recipe

    def preview_prompt(
        self,
        *,
        plan: ProjectPlan,
        session_id: str,
        stage: PipelineStage,
        payload: dict[str, Any],
        cache: PromptSectionCache | None = None,
    ) -> PromptBundle:
        return build_prompt_bundle(
            plan=plan,
            session_id=session_id,
            role_id=self.role_id,
            stage=stage,
            recipe=self._recipe,
            payload=payload,
            cache=cache,
            allow_disallowed_stage=True,
        )

    @controlled_role
    def execute(
        self,
        *,
        plan: ProjectPlan,
        session_id: str,
        stage: PipelineStage,
        payload: dict[str, Any],
        cache: PromptSectionCache | None = None,
        persist: bool = True,
        expected_output_keys: list[str] | None = None,
    ) -> RoleExecutionResult:
        cache = cache or PromptSectionCache()
        for key in expected_output_keys or []:
            ensure_role_can_write_key(plan, self.role_id, key)
        return _execute_role(
            cfg=self._cfg, plan=plan, session_id=session_id, role_id=self.role_id, stage=stage,
            task_id='role-exec', recipe=self._recipe, payload=payload, prompt_cache=cache,
            production=False, persist=persist,
        )
