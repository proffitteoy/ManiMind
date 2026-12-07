"""角色输出契约加载与基础校验。"""

from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any

from .models import ProjectPlan


_CONTRACT_DIR = Path(__file__).resolve().parent / "contracts"

_ROLE_TO_CONTRACT: dict[str, str] = {
    "explorer": "explorer_output.json",
    "lead": "lead_output.json",
    "planner": "planner_output.json",
    "coordinator": "coordinator_output.json",
    "reviewer": "reviewer_output.json",
    "html_worker": "html_worker_output.json",
    "manim_worker": "manim_worker_output.json",
    "svg_worker": "svg_worker_output.json",
}

_TYPE_CHECKERS: dict[str, Any] = {
    "string": lambda value: isinstance(value, str),
    "integer": lambda value: isinstance(value, int) and not isinstance(value, bool),
    "number": lambda value: (
        isinstance(value, (int, float)) and not isinstance(value, bool)
    ),
    "boolean": lambda value: isinstance(value, bool),
    "object": lambda value: isinstance(value, dict),
    "array": lambda value: isinstance(value, list),
}


def audio_output_contract(operation: str) -> dict[str, Any]:
    """Machine contracts shared by prompt assembly and the actual audio validators."""
    text = {'type':'string', 'minLength':1}
    if operation == 'spoken-reading':
        item = {'type':'object','required':['start_char','end_char','written','spoken','kind'],
            'properties':{**{name:{'type':'integer'} for name in ('start_char','end_char')},
                'written':text,'spoken':text,'kind':{'type':'string','enum':['mathematics','english','number']}}}
        return {'type':'object','required':['source_sha256','replacements','full_spoken_text'],
            'properties':{'source_sha256':text,'replacements':{'type':'array','items':item},'full_spoken_text':{'type':'string'}}}
    if operation == 'prosody':
        return {'type':'object','required':['source_sha256','groups'],'properties':{
            'source_sha256':text,'groups':{'type':'array','minItems':1,'items':{
                'type':'object','required':['text','pause_after'],'properties':{'text':{'type':'string'},
                    'pause_after':{'type':'string','enum':['none','short','sentence','paragraph']}}}}}}
    checks = {'spoken-reading-audit':['mathematics','english','coverage','repetition'],
              'prosody-audit':['coverage','semantic_boundaries','protected_readings','pacing']}
    if operation not in checks:
        raise ValueError('unknown_audio_operation:'+operation)
    status = {'type':'string','enum':['pass','block']}
    return {'type':'object','required':['candidate_sha256','status','checks'],'properties':{
        'candidate_sha256':text,'status':status,'checks':{'type':'array','minItems':4,'maxItems':4,
            'items':{'type':'object','required':['name','status','evidence'],'properties':{
                'name':{'type':'string','enum':checks[operation]},'status':status,'evidence':text}}}}}


def contract_path_for_role(role_id: str) -> Path | None:
    filename = _ROLE_TO_CONTRACT.get(role_id)
    if not filename:
        return None
    path = _CONTRACT_DIR / filename
    if not path.exists():
        return None
    return path


def load_contract_for_role(role_id: str, recipe_name: str = '') -> dict[str, Any] | None:
    path = contract_path_for_role(role_id)
    if path is None:
        return None
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        return None
    if role_id == 'coordinator' and recipe_name == 'visual-preparation':
        return {'type': 'object', 'required': ['units'],
                'properties': {'units': {'type': 'array', 'minItems': 1, 'items': {'type': 'object'}}}}
    if role_id == 'planner' and recipe_name == 'narrative-options':
        return {'type': 'object', 'required': ['content_selection', 'routes'], 'properties': {
            'content_selection': {'type': 'array', 'minItems': 1, 'items': {'type': 'object'}},
            'routes': {'type': 'array', 'minItems': 2, 'maxItems': 3, 'items': {'type': 'object'}}}}
    if role_id=='coordinator' and recipe_name=='swiss-shot-plan':
        from .swiss_production import shot_plan_contract
        return shot_plan_contract()
    if role_id=='coordinator' and recipe_name=='audio-visual-plan':
        return {'type':'object','required':['shots'],
                'properties':{'shots':{'type':'array','minItems':1,'items':{'type':'object'}}}}
    if role_id=='coordinator' and recipe_name in {'continuous-script','humanizer-editorial','script-repair'}:
        payload = {'type':'object','required':['full_narration','narrative_contract'], 'properties':{
            'full_narration':{'type':'string','minLength':1},
            'narrative_contract':{'type':'object','required':['central_question','throughline','ending_answer'],
                'properties':{name:{'type':'string','minLength':1} for name in
                              ('central_question','throughline','ending_answer')}}}}
    return payload


def _is_type(value: Any, expected_type: str) -> bool:
    checker = _TYPE_CHECKERS.get(expected_type)
    if checker is None:
        return True
    return bool(checker(value))


def _validate_schema(
    value: Any,
    schema: dict[str, Any],
    path: str,
) -> str | None:
    expected_type = schema.get("type")
    if isinstance(expected_type, str) and not _is_type(value, expected_type):
        return f"{path}.type_mismatch:expected_{expected_type}"
    if isinstance(value,float) and not math.isfinite(value):
        return f'{path}.non_finite_number'
    if 'enum' in schema and value not in schema['enum']:
        return f'{path}.unsupported_value'
    if isinstance(value,str) and 'minLength' in schema and len(value.strip())<schema['minLength']:
        return f'{path}.empty_or_short_string'
    if isinstance(value, str) and 'maxLength' in schema and len(value) > schema['maxLength']:
        return f"{path}.max_length_exceeded"

    if expected_type == "object":
        if not isinstance(value, dict):
            return f"{path}.type_mismatch:expected_object"
        required = schema.get("required")
        if isinstance(required, list):
            for name in required:
                if isinstance(name, str) and name not in value:
                    return f"{path}.missing_required:{name}"
        properties = schema.get("properties")
        if isinstance(properties, dict):
            for key, field_schema in properties.items():
                if key not in value:
                    continue
                if not isinstance(field_schema, dict):
                    continue
                nested = _validate_schema(value[key], field_schema, f"{path}.{key}")
                if nested:
                    return nested

    if expected_type == "array":
        if not isinstance(value, list):
            return f"{path}.type_mismatch:expected_array"
        if 'maxItems' in schema and len(value) > schema['maxItems']:
            return f"{path}.max_items_exceeded"
        if 'minItems' in schema and len(value)<schema['minItems']:
            return f'{path}.min_items_required'
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            for idx, item in enumerate(value):
                nested = _validate_schema(item, item_schema, f"{path}[{idx}]")
                if nested:
                    return nested
    return None


def validate_role_output(role_id: str, payload: Any, recipe_name: str = '') -> str | None:
    schema = load_contract_for_role(role_id, recipe_name)
    if schema is None:
        return None
    return _validate_schema(payload, schema, role_id)


def required_fields_for_role(role_id: str) -> list[str]:
    schema = load_contract_for_role(role_id)
    if not isinstance(schema, dict):
        return []
    required = schema.get("required")
    if not isinstance(required, list):
        return []
    return [item for item in required if isinstance(item, str)]


def planner_segment_priority_fields() -> list[str]:
    schema = load_contract_for_role("planner")
    if not isinstance(schema, dict):
        return [
            "segment_id",
            "objective",
            "primary_worker_path",
            "estimated_seconds",
            "semantic_type",
            "cognitive_goal",
            "why_this_worker",
            "density_level",
            "prerequisites",
        ]
    props = schema.get("properties")
    if not isinstance(props, dict):
        return []
    segment_priorities = props.get("segment_priorities")
    if not isinstance(segment_priorities, dict):
        return []
    items = segment_priorities.get("items")
    if not isinstance(items, dict):
        return []
    item_props = items.get("properties")
    if not isinstance(item_props, dict):
        return []
    fields = [key for key in item_props.keys() if isinstance(key, str)]
    return fields


def coerce_str_list(value: Any, *, limit: int) -> list[str]:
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


def coerce_formula_catalog(value: Any) -> list[dict[str, Any]]:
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


def coerce_summary_text(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        for key in ("text", "summary", "content"):
            candidate = value.get(key)
            if isinstance(candidate, str) and candidate.strip():
                return candidate.strip()
    return ""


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



def _coerce_list(value: Any) -> list[Any]:
    if isinstance(value, list):
        return value
    if value is None:
        return []
    return [value]



def coordinator_outline(payload: dict[str, Any]) -> Any:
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



def normalize_role_output(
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
        normalized["research_summary"] = coerce_summary_text(summary_source)
        normalized["glossary_terms"] = coerce_str_list(
            payload.get("glossary_terms"),
            limit=32,
        )
        normalized["formula_catalog"] = coerce_formula_catalog(
            payload.get("formula_catalog")
        )
        normalized["style_guide"] = coerce_str_list(
            payload.get("style_guide"),
            limit=32,
        )
        return normalized

    if role_id == "planner":
        normalized["segment_priorities"] = normalize_segment_priorities(
            plan,
            payload.get("segment_priorities"),
        )
        normalized["must_checks"] = coerce_str_list(payload.get("must_checks"), limit=32)
        normalized["risk_flags"] = coerce_str_list(payload.get("risk_flags"), limit=32)
        normalized["visual_briefs"] = _coerce_list(payload.get("visual_briefs"))
        normalized["narrative_arc"] = coerce_str_list(payload.get("narrative_arc"), limit=32)
        return normalized

    if role_id == "coordinator":
        if isinstance(payload.get('full_narration'), str) and payload['full_narration'].strip() and not payload.get('script_outline'):
            from .humanizer import text_outline
            normalized['script_outline'] = text_outline(payload['full_narration'], payload.get('narrative_contract', {}))
            normalized.setdefault('storyboard_master', {})
            normalized.setdefault('handoff_notes', {})
            return normalized
        normalized["script_outline"] = normalize_storyboard_outline(
            plan,
            coordinator_outline(payload),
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
        normalized["summary"] = coerce_summary_text(payload.get("summary"))
        normalized["decision"] = _coerce_str(
            payload.get("decision"),
            default="pending_human_confirmation",
        )
        normalized["risk_notes"] = coerce_str_list(payload.get("risk_notes"), limit=32)
        normalized["must_check"] = coerce_str_list(payload.get("must_check"), limit=32)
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



def default_storyboard_outline(plan: ProjectPlan) -> list[dict[str, Any]]:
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



def math_spec_contract() -> dict:
    strings = {'type':'string','minLength':1}
    object_fields = ('id','definition','source','domain','units')
    parameter_fields = ('name','value','domain','units')
    schema = {'type':'object','required':['version','objects','parameters','display_map','invariants',
        'continuity','checks','approximation'], 'properties':{
        'version':{'type':'integer','enum':[1]},
        'objects':{'type':'array','minItems':1,'items':{'type':'object','required':list(object_fields),
            'properties':{name:strings for name in object_fields}}},
        'parameters':{'type':'array','items':{'type':'object','required':list(parameter_fields),
            'properties':{name:strings for name in parameter_fields}}},
        'display_map':{'type':'object','required':['mapping','metric','justification'], 'properties':{
            'mapping':strings,'justification':strings,
            'metric':{'type':'string','enum':['equal_units','projection','non_metric']}}},
        'invariants':{'type':'array','minItems':1,'items':strings},'continuity':strings,
        'checks':{'type':'array','minItems':1,'items':{'type':'object',
            'required':['id','object_id','expression','expected','tolerance'],'properties':{
                **{name:strings for name in ('id','object_id','expression')},
                'expected':{'type':'number'},'tolerance':{'type':'number'}}}},
        'approximation':{'type':'object','required':['method','error_bound','justification'],'properties':{
            'method':{'type':'string','enum':['exact','numerical']},'error_bound':{'type':'number'},
            'justification':strings}}}}
    return schema


def validate_math_spec(shot: dict) -> None:
    """Validate a construction plan, not the truth of its mathematics; never eval model expressions."""
    spec = shot.get('worker_instructions', {}).get('math_spec')
    schema = math_spec_contract()
    error = _validate_schema(spec, schema, 'math_spec')
    if not error:
        ids=[row['id'] for row in spec['objects']]
        check_ids=[row['id'] for row in spec['checks']]
        names=[row['name'] for row in spec['parameters']]
        if any(len(items)!=len(set(items)) for items in (ids,check_ids,names)):
            error='duplicate_object_parameter_or_check_id'
        elif any(row['object_id'] not in ids for row in spec['checks']):
            error='unknown_check_object_id'
        elif any(row['tolerance']<0 for row in spec['checks']):
            error='negative_check_tolerance'
        elif (spec['approximation']['error_bound']<0 or
              (spec['approximation']['method']=='exact' and spec['approximation']['error_bound']!=0)):
            error='invalid_approximation_error_bound'
    if error:
        raise ValueError('shot_math_spec_invalid:'+str(shot.get('shot_id','unknown'))+':'+error)


def validate_visual_elements(shot: dict) -> None:
    """Require traceable component intent; content meaning still belongs to the worker and user."""
    fields=('id','locator','represents','source','narration_quote','action','conclusion')
    elements=shot.get('worker_instructions',{}).get('visual_elements')
    error=_validate_schema(elements,{'type':'array','minItems':1,'items':{
        'type':'object','required':list(fields),'properties':{
            name:{'type':'string','minLength':1} for name in (*fields,'math_object_id')}}},'visual_elements')
    if not error:
        ids=[row['id'] for row in elements]
        if len(ids)!=len(set(ids)):
            error='duplicate_element_id'
        else:
            objects=({row['id'] for row in shot.get('worker_instructions',{}).get('math_spec',{}).get('objects',[])}
                     if shot.get('renderer')=='manim' else set())
            for row in elements:
                if row['narration_quote'] not in shot.get('narration',''):
                    error='quote_outside_shot:'+row['id'];break
                if shot.get('renderer')=='manim' and row.get('math_object_id') not in objects:
                    error='unknown_math_object:'+row['id'];break
    if error:
        raise ValueError('shot_visual_elements_invalid:'+str(shot.get('shot_id','unknown'))+':'+error)


def normalize_storyboard_outline(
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

        formulas = coerce_str_list(item.get("formulas"), limit=10)
        if not formulas:
            formulas = segment.formulas

        motion_notes = coerce_str_list(item.get("html_motion_notes"), limit=10)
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
                "scene_beats": coerce_str_list(item.get("scene_beats"), limit=10),
                "worker_instructions": {
                    **{name:worker_instructions[name] for name in ('math_spec','visual_elements') if name in worker_instructions},
                    "html": str(worker_instructions.get("html") or "").strip(),
                    "manim": str(worker_instructions.get("manim") or "").strip(),
                    "svg": str(worker_instructions.get("svg") or "").strip(),
                },
            }
        )
    return merged



def normalize_segment_priorities(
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
            "prerequisites": coerce_str_list(prerequisites, limit=5),
        }
        for key, field_value in optional_values.items():
            if schema_fields and key not in schema_fields:
                continue
            normalized_entry[key] = field_value
        normalized.append(normalized_entry)
    return normalized
