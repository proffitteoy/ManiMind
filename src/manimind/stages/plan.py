"""讲稿准备、保留原稿的续跑与历史 PlanRunner 适配。"""
from __future__ import annotations

import json
import math
from pathlib import Path
import re
from typing import Any

from .. import role_executor
from ..artifact_store import load_summarize_context, read_project_output, require_output_payload, write_role_output
from ..bootstrap import sanitize_identifier
from ..context_assembly import PromptSectionCache
from ..contract_store import (coerce_str_list, default_storyboard_outline,
                              normalize_segment_priorities, normalize_storyboard_outline)
from ..failure import classify_failure
from ..ingest import document_payloads, extract_formulas, load_source_context, relevant_documents
from ..llm_client import LLMRuntimeConfig
from ..models import EventType, PipelineStage, ProjectPlan
from ..prompt_system import planner_recipe
from ..runtime_store import log_progress, persist_agent_message
from ..task_board import complete_task
from . import StageInput, StageOutput
from . import audio as audio_stage


def has_current_script(plan: ProjectPlan) -> bool:
    """Check the current script receipt without a model call or a write."""
    from ..production_quality import require_preproduction
    script = read_project_output(plan, 'narration.script')
    if not script or script.get('writing_version') != 3:
        return False
    try:
        require_preproduction(script, plan)
    except (ValueError, KeyError, OSError):
        return False
    return True


def replan_approved_visuals(*, plan: ProjectPlan, session_id: str, cfg: LLMRuntimeConfig,
                          prompt_cache: PromptSectionCache, visual_feedback: dict | None = None,
                          attempt: int = 0) -> dict[str, Any]:
    """Recheck new visual beats while preserving the user's accepted prose."""
    from ..production_quality import (PRODUCTION_VERSION, fingerprint, script_content, source_fingerprint,
        policy_fingerprint, validate_script, require_script_audit)
    from ..prompt_system import approved_visual_recipe, visual_reference_context, script_audit_recipe
    script = require_output_payload(plan, session_id, f'{plan.project_id}.narration.script')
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
    context = load_summarize_context(plan, session_id)
    revised, meta = role_executor.call_json_role(cfg=cfg, plan=plan, session_id=session_id, role_id='coordinator',
        stage=PipelineStage.PLAN, task_id='plan.storyboard', recipe=approved_visual_recipe(),
        payload={'candidate':planning_candidate, 'visual_references':visual_reference_context(),
                 'previous_visual_audit':visual_feedback, 'narration_user_accepted':True,
                 'timing_status':'pending_audio; estimates are conservative, actual WAV controls rendering',
                 'research_summary':context['research_summary']}, prompt_cache=prompt_cache)
    outline = normalize_storyboard_outline(plan, revised.get('script_outline'))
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
    audit, _ = role_executor.call_json_role(cfg=cfg, plan=plan, session_id=session_id, role_id='reviewer',
        stage=PipelineStage.PLAN, task_id='plan.storyboard', recipe=script_audit_recipe(),
        payload={'candidate':candidate, 'candidate_sha256':fingerprint(candidate),
                 'narration_user_accepted':True,'timing_status':'pending_audio; actual WAV controls rendering',
                 'documents':document_payloads(load_source_context(plan)['docs']),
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
    write_role_output(plan=plan, session_id=session_id, role_id='coordinator',
                       key=f'{plan.project_id}.narration.script', payload=script)
    master = {**script, 'storyboard_master':revised.get('storyboard_master', {}),
              'handoff_notes':revised.get('handoff_notes', {})}
    write_role_output(plan=plan, session_id=session_id, role_id='coordinator',
                       key=f'{plan.project_id}.storyboard.master', payload=master)
    return {'script_prepared':True, 'audio_pending':True, 'accepted_prose_preserved':True}



def reaudit_preserved_script(plan, session_id, cfg):
    """Re-review a migrated draft in place; only audit metadata may change."""
    from .. import humanizer
    from ..production_quality import (script_content,fingerprint,source_fingerprint,
        policy_fingerprint,require_script_audit,require_preproduction,PRODUCTION_VERSION)
    from ..prompt_system import script_audit_recipe
    script=require_output_payload(plan,session_id,f'{plan.project_id}.narration.script')
    text=script.get('full_narration') or ''.join(r['narration'] for r in script['script_outline'])
    candidate=script_content(script['script_outline'],script['narrative_contract'])
    evidence=json.loads((Path(plan.runtime_layout.project_context_dir)/'humanizer-evidence.json').read_text(encoding='utf-8'))
    baseline=script.get('production_quality',{}).get('humanizer',{}).get('baseline',text)
    brief=load_summarize_context(plan,session_id)['production_brief']
    from ..production_control import load_control
    from ..production_assets import legacy_checkpoint_identity
    state=load_control(plan)
    try:
        previous_binding=legacy_checkpoint_identity(plan,'script',control=state)
        accepted=any(a.get('checkpoint')=='script' and a.get('binding')==previous_binding
                     for a in state.get('legacy_approvals',[]))
    except (ValueError,RuntimeError,OSError,KeyError):
        accepted=False
    payload={'audit_scope':'narration','candidate':candidate,'candidate_sha256':fingerprint(candidate),
        'narration_user_accepted':accepted,
        'full_narration':text,'production_brief':brief,'documents':relevant_documents(plan,candidate),
        'humanizer_task':humanizer.stage('mathematical_audit',evidence,baseline=baseline,candidate=text)}
    audit,_=role_executor.call_json_role(plan=plan,session_id=session_id,cfg=cfg,role_id='reviewer',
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
    write_role_output(plan=plan,session_id=session_id,role_id='coordinator',
        key=f'{plan.project_id}.narration.script',payload=script)



def resume_prepared_audio(*, plan: ProjectPlan, session_id: str, cfg: LLMRuntimeConfig) -> dict[str, Any]:
    """Generate audio from the exact reviewed script without another rewrite."""
    from ..production_quality import (require_preproduction, fingerprint, script_content, source_fingerprint,
        policy_fingerprint, require_script_audit, validate_script)
    script = require_output_payload(plan, session_id, f'{plan.project_id}.narration.script')
    try:
        require_preproduction(script, plan)
    except ValueError as exc:
        if str(exc) != 'production_policy_changed:rerun_plan':
            raise
        from ..prompt_system import script_audit_recipe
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
            'documents':relevant_documents(plan,candidate)}
        if narration_only:
            from .. import humanizer
            evidence=json.loads((Path(plan.runtime_layout.project_context_dir)/'humanizer-evidence.json').read_text(encoding='utf-8'))
            record=quality['humanizer']
            audit_input.update(audit_scope='narration',full_narration=script['full_narration'],
                production_brief=load_summarize_context(plan,session_id)['production_brief'],
                humanizer_task=humanizer.stage('mathematical_audit',evidence,
                    baseline=record['baseline'],candidate=script['full_narration']))
        audit, _ = role_executor.call_json_role(cfg=cfg,plan=plan,session_id=session_id,role_id='reviewer',stage=PipelineStage.PLAN,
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
        write_role_output(plan=plan,session_id=session_id,role_id='coordinator',
                           key=f'{plan.project_id}.narration.script',payload=script)
        require_preproduction(script,plan)
    storyboard = require_output_payload(plan, session_id, f'{plan.project_id}.storyboard.master')
    outline = script['script_outline']
    timing = audio_stage.synthesize_and_build_timing(plan=plan, session_id=session_id,
        storyboard_outline=outline, handoff_notes=storyboard.get('handoff_notes', {}), cfg=cfg)
    timing['script_sha256'] = fingerprint(script_content(outline, script['narrative_contract']))
    path = Path(plan.runtime_layout.project_context_dir)/'timing_manifest.json'
    path.write_text(json.dumps(timing, ensure_ascii=False, indent=2), encoding='utf-8')
    current = require_output_payload(plan, session_id, f'{plan.project_id}.narration.script')
    require_preproduction(current, plan)
    if fingerprint(script_content(current['script_outline'], current['narrative_contract'])) != timing['script_sha256']:
        raise ValueError('script_changed_during_audio')
    complete_task(plan, session_id, 'plan.storyboard', 'coordinator')
    return {'reused_prepared_script': True, 'timing_manifest': str(path)}



def run_script_stage(
    *,
    plan: ProjectPlan,
    session_id: str,
    cfg: LLMRuntimeConfig,
    prompt_cache: PromptSectionCache,
    script_draft: str | None = None,
) -> dict[str, Any]:
    draft = json.loads(Path(script_draft).read_text(encoding='utf-8-sig')) if script_draft else None
    if draft is not None and (not isinstance(draft, dict) or draft.get('project_id') != plan.project_id
            or not isinstance(draft.get('planner_brief'), dict)
            or not isinstance(draft.get('narrative_contract'), dict)
            or not draft.get('script_outline')):
        raise ValueError('invalid_unreviewed_script_draft')
    summarize_context = load_summarize_context(plan, session_id)
    research_summary = summarize_context["research_summary"]
    glossary_terms = summarize_context["glossary_terms"]
    formula_catalog = summarize_context["formula_catalog"]
    style_guide = summarize_context["style_guide"]
    explorer_story_beats = summarize_context["explorer_story_beats"]
    explorer_risk_flags = summarize_context["explorer_risk_flags"]
    source_highlights = summarize_context["source_highlights"]

    from .. import humanizer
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
    planner_outputs, planner_meta = (draft['planner_brief'], {'source':'unreviewed_script_draft'}) if draft else role_executor.call_json_role(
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
        "segment_priorities": normalize_segment_priorities(
            plan,
            planner_outputs.get("segment_priorities"),
        ),
        "must_checks": coerce_str_list(planner_outputs.get("must_checks"), limit=12),
        "risk_flags": coerce_str_list(planner_outputs.get("risk_flags"), limit=12)
        or explorer_risk_flags,
        "visual_briefs": planner_outputs.get("visual_briefs", []),
        "narrative_arc": coerce_str_list(planner_outputs.get("narrative_arc"), limit=8),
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
    complete_task(plan, session_id, "plan.research_brief", "planner")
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
        "seed_storyboard_outline": default_storyboard_outline(plan),
    }
    from ..prompt_system import continuous_script_recipe, humanizer_edit_recipe, script_audit_recipe, script_repair_recipe
    from ..production_quality import (PRODUCTION_VERSION, fingerprint, script_content, policy_fingerprint,
                                     source_fingerprint, validate_script, require_script_audit, NARRATION_PROFILE)
    from .. import humanizer
    from ..production_control import sync_script_segments
    evidence = json.loads((Path(plan.runtime_layout.project_context_dir)/'humanizer-evidence.json').read_text(encoding='utf-8'))
    brief = summarize_context['production_brief']
    source_sha, policy_sha = source_fingerprint(plan), policy_fingerprint()
    source_documents = relevant_documents(plan, coordinator_payload)
    coordinator_payload.update(production_brief=brief, humanizer_task=humanizer.stage('exposition',evidence))
    treatment, _ = ({'full_narration':draft.get('full_narration') or humanizer.full_text(draft['script_outline']),
                      'narrative_contract':draft['narrative_contract']}, {}) if draft else role_executor.call_json_role(
        cfg=cfg,plan=plan,session_id=session_id,role_id='coordinator',stage=PipelineStage.PLAN,
        task_id='plan.storyboard',recipe=continuous_script_recipe(),
        payload={**coordinator_payload,'documents':source_documents},prompt_cache=prompt_cache)
    continuous, narrative = treatment.get('full_narration'), treatment.get('narrative_contract')
    if not isinstance(narrative,dict):
        raise ValueError('narrative_contract_required')
    baseline_text = continuous
    storyboard_outline = humanizer.text_outline(continuous,narrative,extract_formulas(continuous),[s.id for s in plan.segments])
    if isinstance((draft or {}).get('revision_request'),dict):
        repaired, _ = role_executor.call_json_role(cfg=cfg,plan=plan,session_id=session_id,role_id='coordinator',
            stage=PipelineStage.PLAN,task_id='plan.storyboard',recipe=script_repair_recipe(),
            payload={'candidate':script_content(storyboard_outline,narrative),'full_narration':continuous,
                'audit':draft['revision_request'],'documents':source_documents,'production_brief':brief},
            prompt_cache=prompt_cache)
        continuous = repaired.get('full_narration')
        narrative = repaired.get('narrative_contract',narrative)
        storyboard_outline = humanizer.text_outline(continuous,narrative,extract_formulas(continuous),[s.id for s in plan.segments])
    # Temporary paragraph views exist only to let the existing reviewer quote
    # adjacent prose. No scene count/medium is imposed on the writer or editor.
    from ..execution_control import repair_limit
    from ..failure import failure_feedback
    correction_limit = repair_limit(plan)
    for attempt in range(1+correction_limit):
        baseline = script_content(storyboard_outline,narrative)
        audit_input = {'audit_scope':'narration','candidate':baseline,'candidate_sha256':fingerprint(baseline),
            'full_narration':continuous,'production_brief':brief,'documents':source_documents,
            'research_summary':research_summary,'formula_catalog':formula_catalog,
            'humanizer_task':humanizer.stage('mathematical_audit',evidence,
                baseline=continuous,candidate=continuous)}
        math_audit, _ = role_executor.call_json_role(cfg=cfg,plan=plan,session_id=session_id,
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
            repaired, _ = role_executor.call_json_role(cfg=cfg,plan=plan,session_id=session_id,
                role_id='coordinator',stage=PipelineStage.PLAN,task_id='plan.storyboard',
                recipe=script_repair_recipe(),payload={**audit_input,'audit':math_audit,
                    'local_validation_error':failure_feedback(exc),
                    'revision_request':(draft or {}).get('revision_request')},prompt_cache=prompt_cache)
            continuous = repaired.get('full_narration')
            narrative = repaired.get('narrative_contract',narrative)
            storyboard_outline = humanizer.text_outline(continuous,narrative,extract_formulas(continuous),[s.id for s in plan.segments])
    baseline_text = continuous
    edited, editor_meta = role_executor.call_json_role(cfg=cfg,plan=plan,session_id=session_id,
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
    storyboard_outline = humanizer.text_outline(full_narration,narrative,extract_formulas(full_narration),[s.id for s in plan.segments])
    humanizer.bind_text(full_narration,storyboard_outline)
    if validate_script(storyboard_outline,narrative):
        raise ValueError('edited_script_contract_failed')
    candidate = script_content(storyboard_outline,narrative)
    for final_attempt in range(1+correction_limit):
        final_input={**audit_input,'candidate':candidate,'baseline':baseline,'mathematical_audit':math_receipt,
            'candidate_sha256':fingerprint(candidate),'full_narration':full_narration,
            'documents':relevant_documents(plan,candidate),
            'humanizer_task':humanizer.stage('mathematical_audit',evidence,
                baseline=baseline_text,candidate=full_narration)}
        final_audit, _ = role_executor.call_json_role(cfg=cfg,plan=plan,session_id=session_id,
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
            log_progress(session_id,'script-repair','最终审核退回，按具体意见返修并重新完整审核')
            edited,editor_meta=role_executor.call_json_role(cfg=cfg,plan=plan,session_id=session_id,
                role_id='coordinator',stage=PipelineStage.PLAN,task_id='plan.storyboard',recipe=script_repair_recipe(),
                payload={**final_input,'audit':final_audit,'local_validation_error':failure_feedback(exc),
                         'protected_baseline':baseline_text},prompt_cache=prompt_cache)
            full_narration=edited['full_narration'];narrative=edited['narrative_contract']
            storyboard_outline=humanizer.text_outline(full_narration,narrative,extract_formulas(full_narration),[s.id for s in plan.segments])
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

    write_role_output(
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
    write_role_output(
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
    write_role_output(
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
    return {
        "script_prepared": True,
        "audio_pending": True,
        "script_sha256": production_quality["script_sha256"],
        "narrative_contract": narrative,
        "planner_brief": planner_brief,
        "storyboard_outline": storyboard_outline,
        "handoff_notes": handoff_notes,
    }



class PlanRunner:
    name = "plan"
    stage = PipelineStage.PLAN
    task_ids = ("plan.research_brief", "plan.storyboard")

    def run(self, stage_input: StageInput) -> StageOutput:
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

