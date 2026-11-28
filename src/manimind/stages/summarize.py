"""Summarize runner（explorer + lead）。"""

from __future__ import annotations

from dataclasses import asdict
import hashlib
import json
import math
from pathlib import Path
from typing import Any

from ..artifact_store import write_role_output
from ..bootstrap import sanitize_identifier
from ..contract_store import (coerce_formula_catalog, coerce_str_list,
                              coerce_summary_text, validate_role_output)
from ..context_assembly import PromptSectionCache
from ..execution_control import bounded_map, worker_limit
from ..failure import classify_failure
from ..ingest import document_payloads, load_source_context, relevant_documents, source_chunks
from ..llm_client import LLMRuntimeConfig
from ..models import EventType, PipelineStage, ProjectPlan, TaskStatus
from ..prompt_system import build_prompt_bundle, explorer_recipe, lead_summary_recipe
from ..runtime_store import log_progress, persist_agent_message
from ..task_board import complete_task
from . import StageInput, StageOutput


def research_merge_count(count: int) -> int:
    total=0
    while count>4:
        count=math.ceil(count/4);total+=count
    return total+1


def _source_findings_cache(plan, chunks):
    """Resume source scans as unreviewed candidates, never as approvals."""
    from ..execution_control import digest
    root = Path(__file__).resolve().parents[3]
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
            from ..production_control import load_control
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
    from ..execution_control import PROFILES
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
    call_role,
) -> dict[str, Any]:
    source_bundle = load_source_context(plan)
    docs = source_bundle["docs"]
    from .. import humanizer
    from ..ingest import production_brief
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
        "documents": document_payloads(docs),
        "source_excerpt": source_excerpt,
        "seed_formulas": seed_formulas,
        "seed_glossary": seed_glossary,
    }
    chunks = source_chunks(plan)
    cache_path,cache_identity,findings=_source_findings_cache(plan,chunks)
    explorer_meta={'source':'source_findings_cache','cache_hit':True}
    pending_chunks = chunks if findings is None else []
    if findings is None:
        findings=[]
    else:
        log_progress(session_id,'explorer-findings',f'复用已完成的 {len(findings)} 个材料读取结果')
    def scan_chunk(chunk):
        from ..execution_control import digest
        part={**explorer_payload,'documents':[chunk],'source_excerpt':'',
              'humanizer_document_id':next((d['document_id'] for d in papers if d['source']==chunk['path']),None),
              'operation_key':digest([chunk['path'],chunk['source_sha256'],chunk['start_char'],chunk['end_char']])}
        return call_role(cfg=cfg,plan=plan,session_id=session_id,role_id='explorer',
            stage=PipelineStage.SUMMARIZE,task_id='explore.references',recipe=explorer_recipe(),payload=part,
            prompt_cache=PromptSectionCache())
    scanned = bounded_map(scan_chunk, pending_chunks,
                          max_workers=worker_limit('MANIMIND_RESEARCH_MAX_WORKERS'))
    for finding, explorer_meta in scanned:
        findings.append(finding)
    explorer_findings = {key:[item for finding in findings for item in finding.get(key,[])] for key in
        ('document_findings','formula_candidates','glossary_candidates','story_beats','risk_flags','source_highlights')}
    from ..runtime_store import _write_json
    from ..execution_control import digest
    _write_json(cache_path,{'identity':cache_identity,'findings_sha256':digest(findings),
        'writer':'explorer/executor','consumer_roles':['lead','reviewer'],
        'lifecycle':'current source ranges and explorer input/prompt identity',
        'invalidation':'source, recipe, input outline or explorer rules change; not a mathematical approval',
        'coverage':[{k:v for k,v in c.items() if k!='excerpt'} for c in chunks], 'findings':findings})
    explorer_formulas = coerce_str_list(explorer_findings.get("formula_candidates"), limit=16)
    if not explorer_formulas:
        explorer_formulas = seed_formulas
    explorer_glossary = coerce_str_list(explorer_findings.get("glossary_candidates"), limit=12)
    if not explorer_glossary:
        explorer_glossary = seed_glossary
    explorer_story_beats = coerce_str_list(explorer_findings.get("story_beats"), limit=12)
    explorer_risk_flags = coerce_str_list(explorer_findings.get("risk_flags"), limit=12)
    source_highlights = coerce_str_list(explorer_findings.get("source_highlights"), limit=12)
    document_findings = explorer_findings.get("document_findings")
    if not isinstance(document_findings, list):
        document_findings = document_payloads(docs)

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
        complete_task(plan, session_id, "explore.references", "explorer")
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
    lead_payload['documents'] = relevant_documents(plan,{'explorer_findings':findings})
    level=0
    while len(findings)>4 and not _research_payload_fits(plan,session_id,
            {**lead_payload,'explorer_findings':findings},lead_summary_recipe(),prompt_cache):
        def merge_group(index):
            result,_ = call_role(cfg=cfg,plan=plan,session_id=session_id,role_id='lead',
                stage=PipelineStage.SUMMARIZE,task_id='summarize.research',recipe=lead_summary_recipe(),
                payload={**lead_payload,'explorer_findings':findings[index:index+4],
                         'operation_key':digest(['merge',level,index,[c['source_sha256'] for c in chunks]])},
                prompt_cache=PromptSectionCache())
            return result
        findings=bounded_map(merge_group, range(0,len(findings),4),
                             max_workers=worker_limit('MANIMIND_RESEARCH_MAX_WORKERS'))
        level+=1
    lead_payload['explorer_findings'] = findings
    lead_payload['documents'] = relevant_documents(plan,{'explorer_findings':findings})
    lead_payload['operation_key'] = digest(['final',[c['source_sha256'] for c in chunks]])
    lead_outputs, lead_meta = call_role(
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
            research_summary = coerce_summary_text(lead_outputs.get('research_summary')) or coerce_summary_text(lead_outputs.get('summary'))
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
                selected = relevant_documents(plan,lead_outputs,max_bytes=18000)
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
            log_progress(session_id,'humanizer','原文证据校验退回，复用已有汇总并补读原文修复')
            def validate_summary(value):
                if not (coerce_summary_text(value.get('research_summary')) or coerce_summary_text(value.get('summary'))):
                    raise ValueError('invalid_research_summary')
                humanizer.understanding(papers,value.get('humanizer_annotations'),ranges=ranges)
                return value
            lead_outputs, lead_meta = call_role(cfg=cfg,plan=plan,session_id=session_id,
                role_id='lead',stage=PipelineStage.SUMMARIZE,task_id='summarize.research',
                recipe=lead_summary_recipe(),payload=retry_payload,prompt_cache=prompt_cache,validate=validate_summary)
    _write_json(Path(plan.runtime_layout.project_context_dir)/'humanizer-evidence.json',
        {'writer':'lead','consumer_roles':['planner','coordinator','reviewer'],
         'lifecycle':'current source texts and Humanizer runtime', **evidence})

    glossary_terms = coerce_str_list(lead_outputs.get("glossary_terms"), limit=12)
    if not glossary_terms:
        glossary_terms = explorer_glossary
    formula_catalog = coerce_formula_catalog(lead_outputs.get("formula_catalog"))
    if not formula_catalog and explorer_formulas:
        formula_catalog = [
            {"formula": item, "explanation": "", "usage": ""}
            for item in explorer_formulas
        ]
    style_guide = coerce_str_list(lead_outputs.get("style_guide"), limit=12)
    if not style_guide:
        style_guide = list(plan.source_bundle.style_refs)

    write_role_output(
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
    write_role_output(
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
    write_role_output(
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
    write_role_output(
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
    write_role_output(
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
    complete_task(plan, session_id, "summarize.research", "lead")
    return {
        "research_summary": research_summary.strip(),
        "glossary_terms": glossary_terms,
        "formula_catalog": formula_catalog,
        "style_guide": style_guide,
        "explorer_story_beats": explorer_story_beats,
        "explorer_risk_flags": explorer_risk_flags,
        "source_highlights": source_highlights,
    }


class SummarizeRunner:
    name = "summarize"
    stage = PipelineStage.SUMMARIZE
    task_ids = ("explore.references", "summarize.research")

    def run(self, stage_input: StageInput) -> StageOutput:
        from .. import executor as _executor

        try:
            data = run_summarize_stage(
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

