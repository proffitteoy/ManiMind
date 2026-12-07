"""上下文装配与系统提示词分段解析。"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
from typing import Callable

from .bootstrap import sanitize_identifier
from .capability_registry import build_capability_summaries, capabilities_for_role
from .models import AgentMode, ContextRecord, ContextScope, PipelineStage, ProjectPlan, SegmentSpec


RenderPromptSection = Callable[[], str | None]


def validate_narrative_options(plan, value: dict, *, route_count=(2, 3)) -> dict:
    """Validate selectable facts and exact source spans before human review."""
    from .ingest import load_source_context
    from .humanizer import _resolve_anchors
    documents = {doc.path: doc.text for doc in load_source_context(plan)['docs']}

    def text(item, key):
        result = item.get(key)
        if not isinstance(result, str) or not result.strip():
            raise ValueError('narrative_field_required:' + key)
        return result

    def strings(item, key, *, nonempty=False):
        result = item.get(key, [])
        if (not isinstance(result, list) or any(not isinstance(s, str) or not s.strip() for s in result)
                or (nonempty and not result)):
            raise ValueError('narrative_list_invalid:' + key)
        return result

    selection = value.get('content_selection')
    if not isinstance(selection, list) or not selection or any(not isinstance(item, dict) for item in selection):
        raise ValueError('narrative_content_selection_required')
    items = {}
    for item in selection:
        identity = text(item, 'id')
        if identity in items or item.get('decision') not in {'KEEP', 'SUPPORT', 'OMIT'}:
            raise ValueError('narrative_content_decision_invalid:' + identity)
        sources = []
        raw_sources = item.get('sources', [])
        if not isinstance(raw_sources, list):
            raise ValueError('narrative_sources_invalid')
        for anchor in raw_sources:
            if not isinstance(anchor, dict) or anchor.get('path') not in documents:
                raise ValueError('narrative_source_unknown')
            quote = text(anchor, 'quote')
            source = documents[anchor['path']]
            start, end = anchor.get('start_char'), anchor.get('end_char')
            if start is None and end is None:
                resolved, issues = _resolve_anchors(
                    {'document_id': anchor['path'], 'quote': quote},
                    [{'document_id': anchor['path'], 'source': anchor['path'], 'text': source}])
                if issues:
                    raise ValueError('narrative_source_quote_ambiguous_or_missing:'
                        f"content_id={identity};path={anchor['path']};reason={issues[0]['error']};quote={quote!r}")
                start, end, quote = resolved['start'], resolved['end'], resolved['quote']
            if (type(start) is not int or type(end) is not int or not 0 <= start < end <= len(source)
                    or source[start:end] != quote):
                raise ValueError('narrative_source_quote_mismatch:'
                    f"content_id={identity};path={anchor['path']};start_char={start};end_char={end};quote={quote!r}")
            sources.append({'path': anchor['path'], 'start_char': start, 'end_char': end, 'quote': quote})
        if item['decision'] != 'OMIT' and not sources:
            raise ValueError('narrative_selected_source_required:' + identity)
        items[identity] = {'id': identity, 'title': text(item, 'title'), 'decision': item['decision'],
            'reason': text(item, 'reason'), 'explanation': text(item, 'explanation'),
            'required_conditions': strings(item, 'required_conditions'), 'sources': sources}
    routes = value.get('routes')
    if not isinstance(routes, list) or len(routes) not in route_count or any(not isinstance(r, dict) for r in routes):
        raise ValueError('narrative_requires_two_or_three_routes')
    normalized, ids = [], set()
    keep = {key for key, item in items.items() if item['decision'] == 'KEEP'}
    for route in routes:
        identity = text(route, 'id')
        chosen = strings(route, 'content_ids', nonempty=True)
        if (identity in ids or len(chosen) != len(set(chosen)) or not keep.issubset(chosen)
                or any(key not in items or items[key]['decision'] == 'OMIT' for key in chosen)):
            raise ValueError('narrative_route_content_invalid:' + identity)
        ids.add(identity)
        normalized.append({**{key: text(route, key) for key in
            ('id', 'title', 'rationale', 'central_question', 'throughline', 'ending_answer')},
            'content_ids': chosen, 'narrative_arc': strings(route, 'narrative_arc', nonempty=True)})
    return {'content_selection': list(items.values()), 'routes': normalized}


def narrative_decision(plan, options, *, route_id=None, route=None, content_selection=None) -> dict:
    """Freeze the human's chosen/edited route; never infer a default choice."""
    from .production_quality import source_fingerprint
    if route is not None and not isinstance(route, dict):
        raise ValueError('narrative_route_must_be_object')
    if route is not None and route_id is not None and route.get('id') != route_id:
        raise ValueError('narrative_route_choice_conflict')
    if route is None:
        route = next((r for r in options['routes'] if r['id'] == route_id), None)
    if route is None:
        raise ValueError('narrative_route_choice_required')
    checked = validate_narrative_options(plan, {'routes': [route],
        'content_selection': content_selection if content_selection is not None else options['content_selection']},
        route_count=(1,))
    approved = checked['routes'][0]
    selected = {item['id']: item for item in checked['content_selection']}
    return {'creative_brief': plan.source_bundle.creative_brief, 'audience': plan.source_bundle.audience, 'route': approved,
            'selected_content': [selected[key] for key in approved['content_ids']],
            'source_sha256': source_fingerprint(plan)}


def approved_narrative(plan) -> dict:
    from .production_control import load_control, checkpoint_binding
    from .production_assets import read_version
    from .production_quality import source_fingerprint
    state = load_control(plan)
    approval = next((a for a in reversed(state.get('approvals', [])) if a['checkpoint'] == 'narrative'), None)
    if not approval:
        raise ValueError('narrative_approval_required')
    reference = approval.get('version_refs', {}).get('narrative')
    if (not reference or reference != state.get('versions', {}).get('narrative')
            or approval['binding'] != checkpoint_binding(plan, 'narrative', control=state)):
        raise ValueError('approved_narrative_changed')
    result = read_version(reference)
    if (result['creative_brief'] != plan.source_bundle.creative_brief
            or result['source_sha256'] != source_fingerprint(plan)):
        raise ValueError('approved_narrative_inputs_changed')
    return result


def script_writer_payload(plan, payload: dict) -> dict:
    """Apply the same allowlist to initial writing, repairs and editorial work."""
    approved = approved_narrative(plan)
    route, selected = approved['route'], approved['selected_content']
    result = {key: payload[key] for key in ('project_id', 'candidate', 'full_narration',
        'protected_baseline', 'baseline') if key in payload}
    if isinstance(payload.get('local_validation_error'), dict):
        result['local_validation_error'] = {key: payload['local_validation_error'].get(key)
                                          for key in ('error_type', 'message')}
    result.update(creative_brief=approved['creative_brief'], audience=approved['audience'], narrative_plan=route,
        narrative_contract={key: route[key] for key in ('central_question', 'throughline', 'ending_answer')},
        selected_content=selected,
        required_math_conditions=list(dict.fromkeys(c for item in selected for c in item['required_conditions'])),
        necessary_sources=[source for item in selected for source in item['sources']])
    from .ingest import load_source_context, production_brief
    result['production_brief'] = production_brief(load_source_context(plan)['docs'])
    task = payload.get('humanizer_task', {})
    measured = task.get('measured_feedback', {})
    result['humanizer_task'] = {key: task[key] for key in ('stage', 'candidate_sha256', 'presentation_policy') if key in task}
    result['humanizer_task']['measured_feedback'] = {key: measured[key] for key in
        ('schema', 'text_sha256', 'status', 'measurement', 'review_locations', 'detail',
         'language', 'reason', 'presentation', 'diagnostics', 'capabilities', 'limits') if key in measured}
    receipt = payload.get('mathematical_audit', {})
    result['mathematical_audit'] = {key: receipt[key] for key in ('phase', 'candidate_sha256', 'status') if key in receipt}
    # Feedback may request a factual correction, but must not forward the
    # reviewer's full reconstruction or its original-document evidence.
    audit = payload.get('audit', {})
    result['review_feedback'] = [{'name': row.get('name'), 'status': row.get('status'),
        'reason': row.get('reason') or row.get('evidence'), 'suggestion': row.get('suggestion'),
        'findings': [{key: f.get(key) for key in ('segment_id', 'quote', 'reason', 'suggestion')}
                     for f in row.get('findings', [])]}
        for row in audit.get('evidence_checks', []) if row.get('status') not in {'ok', 'pass'}]
    result['review_feedback'].extend({key: row.get(key) for key in ('id', 'status', 'quote', 'reason')}
        for row in audit.get('humanizer_review', {}).get('checks', []) if row.get('status') != 'pass')
    return result


@dataclass(slots=True)
class PromptSection:
    name: str
    render: RenderPromptSection
    cache_break: bool = False


@dataclass(slots=True)
class PromptSectionCache:
    """缓存可复用的系统提示词段，避免重复构建。"""

    _values: dict[str, str | None] = field(default_factory=dict)

    def clear(self) -> None:
        self._values.clear()

    def resolve(self, sections: list[PromptSection]) -> list[str]:
        resolved: list[str] = []
        for section in sections:
            if not section.cache_break and section.name in self._values:
                value = self._values[section.name]
            else:
                value = section.render()
                self._values[section.name] = value
            if value:
                resolved.append(value)
        return resolved


def section(name: str, render: RenderPromptSection) -> PromptSection:
    """创建可缓存提示词段。"""
    return PromptSection(name=name, render=render, cache_break=False)


def volatile_section(name: str, render: RenderPromptSection) -> PromptSection:
    """创建每轮重算提示词段。"""
    return PromptSection(name=name, render=render, cache_break=True)


def build_worker_context(segment: SegmentSpec, shared_context: dict) -> dict:
    """Build one worker input view without changing shared context."""
    shot = shared_context.get('_swiss_shot')
    entry = next((s for s in shared_context.get('storyboard_outline', []) if s.get('segment_id') == segment.id), {})
    # Do not hand every worker all other segments and routing briefs.
    local = dict(shared_context)
    local['storyboard_outline'] = [entry] if entry else []
    if shot and entry.get('audio_timeline'):
        entry=dict(entry)
        timing=dict(entry['audio_timeline'])
        start,end=shot['start_seconds'],shot['end_seconds']
        timing.update(window_start_seconds=start,window_end_seconds=end,
            timing_origin='segment seconds; subtract window_start_seconds for shot-local cues',
            sentences=[s for s in timing['sentences'] if s['end_seconds']>start and s['start_seconds']<end],
            bookmarks=[m for m in timing['bookmarks'] if start<=m['time_seconds']<=end])
        entry['audio_timeline']=timing
        local['storyboard_outline']=[entry]
    local['swiss_shots'] = [s for s in shared_context.get('swiss_shots', []) if s['segment_id']==segment.id]
    local['planner_brief'] = {'segment_priorities':[s for s in shared_context.get('planner_brief',{}).get('segment_priorities',[])
                                                   if s.get('segment_id')==segment.id]}
    formulas = entry.get('formulas',segment.formulas)
    local['formula_catalog'] = [f for f in shared_context.get('formula_catalog',[]) if f.get('formula') in formulas]
    return local


def _context_map(plan: ProjectPlan) -> dict[str, ContextRecord]:
    return {record.key: record for record in plan.contexts}


def _can_consume(record: ContextRecord, role_id: str) -> bool:
    if role_id == "lead":
        return True
    if role_id == record.writer_role:
        return True
    if not record.consumer_roles:
        return True
    return role_id in record.consumer_roles


def _collect_mode_defaults(plan: ProjectPlan, mode: AgentMode) -> set[str]:
    selected: set[str] = set()
    if mode == AgentMode.READ_ONLY:
        selected.update(
            record.key
            for record in plan.contexts
            if record.scope == ContextScope.LONG_TERM and record.sticky
        )
    elif mode == AgentMode.STRUCTURED_WRITE:
        selected.update(
            record.key
            for record in plan.contexts
            if record.scope == ContextScope.LONG_TERM and record.sticky
        )
        selected.update(
            record.key
            for record in plan.contexts
            if record.scope == ContextScope.SHORT_TERM
        )
    elif mode == AgentMode.VERIFY_ONLY:
        selected.update(
            record.key
            for record in plan.contexts
            if record.scope == ContextScope.LONG_TERM
            and record.key.endswith(".review.report") is False
        )
        selected.update(
            record.key
            for record in plan.contexts
            if record.scope == ContextScope.SHORT_TERM
            and record.key.endswith(".session.handoff")
        )
    return selected


def build_context_packet(
    plan: ProjectPlan,
    role_id: str,
    stage: PipelineStage,
    allow_disallowed_stage: bool = False,
    session_id: str | None = None,
) -> dict[str, object]:
    """按角色和阶段装配上下文包。"""
    profile = next((item for item in plan.agent_profiles if item.id == role_id), None)
    if profile is None:
        raise ValueError(f"unknown role_id: {role_id}")
    stage_allowed = stage in profile.allowed_stages
    if not stage_allowed and not allow_disallowed_stage:
        raise PermissionError(
            f"stage_not_allowed: role={role_id} stage={stage.value}"
        )

    context_by_key = _context_map(plan)
    selected_keys = _collect_mode_defaults(plan, profile.mode)
    selected_keys.update(profile.required_inputs)
    selected_keys = {
        key
        for key in selected_keys
        if key in context_by_key and _can_consume(context_by_key[key], role_id)
    }

    context_specs = [
        {
            "key": key,
            "scope": context_by_key[key].scope.value,
            "summary": context_by_key[key].summary,
            "writer_role": context_by_key[key].writer_role,
            "consumer_roles": context_by_key[key].consumer_roles,
            "lifecycle": context_by_key[key].lifecycle,
            "invalidation_rule": context_by_key[key].invalidation_rule,
            "sticky": context_by_key[key].sticky,
        }
        for key in sorted(selected_keys)
    ]

    constraints = [
        "长期上下文只能写入 runtime/projects/<project_id>/",
        "短期上下文只能写入 runtime/sessions/<session_id>/",
        "审核未通过前不得进入后处理。",
    ]
    if profile.mode == AgentMode.READ_ONLY:
        constraints.append("当前角色只读，不允许写入产物。")
    if profile.mode == AgentMode.VERIFY_ONLY:
        constraints.append("当前角色仅可输出审核结论。")

    human_feedback: dict[str, object] | None = None
    if session_id:
        safe_session_id = sanitize_identifier(session_id)
        latest_return_path = (
            Path(plan.runtime_layout.session_context_root)
            / safe_session_id
            / "review-returns"
            / "latest.json"
        )
        from .production_control import active_feedback
        from .production_graph import database_path
        from .execution_control import current_task
        active=current_task()
        target=active['identity']['target'] if active else ''
        segment=(active['identity']['task_id'].removeprefix('render.').rsplit('.',1)[0] if active else '')
        def matches(payload):
            if not role_id.endswith('_worker'):
                return True
            if payload.get('shot_targets'):
                return segment in payload['shot_targets']
            if payload.get('shot_id'):
                return target==payload['shot_id'] or segment==payload['shot_id']
            return not payload.get('segment_id') or segment==payload['segment_id']
        if database_path(plan).exists() or plan.production_context is not None:
            records=[r for r in active_feedback(plan) if matches(r)]
            payload=records[-1] if records else None
            if payload and payload.get('repairs') and role_id.endswith('_worker'):
                repair=next((row for row in payload['repairs'] if row['shot_id']==segment),None)
                if repair:
                    payload={**payload,'reason':repair.get('reason', '更新明确指定的标题'),'repairs':[repair]}
        else:
            payload=json.loads(latest_return_path.read_text(encoding='utf-8')) if latest_return_path.exists() else None
        if payload is not None:
            if isinstance(payload, dict):
                target_roles = payload.get("target_roles")
                if not matches(payload):
                    human_feedback = None
                elif isinstance(target_roles, list) and role_id not in target_roles:
                    human_feedback = None
                else:
                    human_feedback = payload

    role_caps = capabilities_for_role(role_id, stage.value)
    cap_refs = [cap.to_dict() for cap in role_caps]

    return {
        "project_id": plan.project_id,
        "role_id": profile.id,
        "mode": profile.mode.value,
        "stage": stage.value,
        "stage_allowed": stage_allowed,
        "responsibility": profile.responsibility,
        "required_inputs": profile.required_inputs,
        "context_specs": context_specs,
        "write_targets": profile.owned_outputs,
        "output_contract": profile.output_contract,
        "constraints": constraints,
        "runtime_layout": plan.runtime_layout.to_dict(),
        "human_feedback": human_feedback,
        "capability_refs": cap_refs,
    }


def build_default_prompt_sections(packet: dict[str, object]) -> list[PromptSection]:
    """把上下文包转成可缓存提示词分段。"""

    def _role_section() -> str:
        return (
            f"角色：{packet['role_id']}（{packet['mode']}）\n"
            f"职责：{packet['responsibility']}\n"
            f"阶段：{packet['stage']}（allowed={packet['stage_allowed']}）"
        )

    def _context_section() -> str:
        lines = [
            f"- {item['key']} [{item['scope']}] writer={item['writer_role']} "
            f"lifecycle={item['lifecycle']} invalidation={item['invalidation_rule']}"
            for item in packet["context_specs"]  # type: ignore[index]
        ]
        header = "可用上下文："
        return "\n".join([header, *lines]) if lines else f"{header}\n- （空）"

    def _human_feedback_section() -> str | None:
        raw_feedback = packet.get("human_feedback")
        if not isinstance(raw_feedback, dict):
            return None
        decision = raw_feedback.get("decision")
        if not isinstance(decision, str) or decision.lower() != "return":
            return None
        reason = raw_feedback.get("reason")
        must_fix = raw_feedback.get("must_fix")
        should_keep = raw_feedback.get("should_keep")
        prompt_patch = raw_feedback.get("prompt_patch")
        lines = (["独立画面审核自动返修意见："] if raw_feedback.get('authority')=='independent_review'
                 else ["人工审核打回意见："])
        if isinstance(reason, str) and reason.strip():
            lines.append(f"- 打回原因：{reason.strip()}")
        if isinstance(must_fix, str) and must_fix.strip():
            lines.append(f"- 必须修改：{must_fix.strip()}")
        if isinstance(should_keep, str) and should_keep.strip():
            lines.append(f"- 保持不变：{should_keep.strip()}")
        if isinstance(prompt_patch, str) and prompt_patch.strip():
            lines.append(f"- 返工指令：{prompt_patch.strip()}")
        return "\n".join(lines)

    def _output_section() -> str:
        targets = packet["write_targets"]  # type: ignore[index]
        if not targets:
            return "输出写入目标：只读角色，无写入目标。"
        return "输出写入目标：\n" + "\n".join(f"- {item}" for item in targets)

    def _guardrail_section() -> str:
        lines = [f"- {rule}" for rule in packet["constraints"]]  # type: ignore[index]
        return "硬约束：\n" + "\n".join(lines)

    def _capability_section() -> str | None:
        caps = packet.get("capability_refs")
        if not caps:
            return None
        role_id = str(packet["role_id"])
        stage = str(packet["stage"])
        text = build_capability_summaries(role_id, stage)
        return text or None

    return [
        volatile_section("role", _role_section),
        volatile_section("human_review_feedback", _human_feedback_section),
        volatile_section("context", _context_section),
        volatile_section("capabilities", _capability_section),
        volatile_section("output", _output_section),
        volatile_section("guardrails", _guardrail_section),
    ]
