"""Bounded real-image review packets and dependency-bound unit audit reuse."""
from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path

from .execution_control import bounded_map, digest, PROFILES, worker_limit
from .runtime_store import _write_json
from .prompt_system import PromptRecipe
from .context_assembly import PromptSectionCache


def _file(path: str, root: Path) -> tuple[Path, str]:
    target = Path(path).resolve()
    if not target.is_relative_to(root.resolve()):
        raise ValueError('review_file_outside_outputs')
    return target, hashlib.sha256(target.read_bytes()).hexdigest()


def review_units(plan, evidence: list[dict], script: dict, *, compose_captions=False) -> list[dict]:
    root = Path(plan.runtime_layout.output_dir)
    from .artifact_store import load_summarize_context as _load_summarize_context
    from .production_quality import source_fingerprint
    facts=_load_summarize_context(plan,'unused')
    fact_context={k:facts[k] for k in ('research_summary','formula_catalog','source_highlights') if k in facts}
    facts_sha=source_fingerprint(plan)
    from .production_control import _read
    board=_read(plan,'storyboard.master')
    from .caption_track import current_caption_track, caption_review_frame
    captions = current_caption_track(plan)
    origins = {row['shot_id']:row['start_sample']/captions['sample_rate']
               for row in board.get('shots',[])} if captions else {}
    if captions and not origins:
        from .caption_track import caption_timeline
        timeline = caption_timeline(plan,script)
        cursor = 0.0
        for row in script['script_outline']:
            span = timeline['segments'][row['segment_id']]
            origins[row['segment_id']] = span.get('source_start_sample',0)/span['sample_rate'] if 'source_start_sample' in span else cursor
            cursor += span['duration_seconds']
    texts = {s['segment_id']:s for s in (board if board.get('shots') else script)['script_outline']}
    units = []
    for entry in evidence:
        metadata = entry.get('metadata', {})
        if metadata.get('dispatch_decision') == 'skipped_by_plan':
            continue
        receipt = metadata.get('swiss_production')
        records = receipt.get('shots', []) if receipt else [None]
        for record in records:
            sid = entry['segment_id']
            uid = record['shot_id'] if record else sid
            quality = (json.loads(Path(record['visual_report']).read_text(encoding='utf-8'))
                       if record else metadata['visual_quality'])
            samples = quality['samples']
            indices = sorted({0,len(samples)//3,2*len(samples)//3,len(samples)-1})
            frames = []
            for index in indices:
                sample = samples[index]
                path, sha = _file(sample['path'],root)
                if sha != sample['frame_sha256']:
                    raise ValueError('review_frame_changed')
                if captions:
                    stamp = origins[sid]+float(sample['time_seconds'])
                    if record and not board.get('shots'):
                        stamp += record['start_seconds']
                    target = root/'subtitles/review-frames'/(digest([sha,captions['input_sha256'],stamp])+'.png')
                    if compose_captions:
                        path = caption_review_frame(path,stamp,captions,target)
                    elif str(target.resolve()) not in captions['files']:
                        raise ValueError('caption_review_frame_required')
                    else:
                        path = target
                    sha = hashlib.sha256(path.read_bytes()).hexdigest()
                frames.append({'path':str(path),'sha256':sha,'time_seconds':sample.get('time_seconds'),
                               'image_bytes':path.stat().st_size,
                               'ocr':'\n'.join(line['text'] for line in sample.get('lines',[]))})
            if record:
                source_path = record['slots_path']
            else:
                source_path = next((p for p in entry['artifact_files'] if Path(p).suffix in {'.py','.svg'}),None)
            source = None
            if source_path:
                path, sha = _file(source_path,root)
                raw = path.read_text(encoding='utf-8-sig')
                source = {'sha256':sha,'text':raw[:24000],'truncated':len(raw)>24000}
            unit = {'unit_id':uid,'segment_id':sid,'frames':frames,'source':source,
                    'narration':texts[sid]['narration'],'formulas':texts[sid].get('formulas',[]),
                    'visual_beats':texts[sid].get('visual_beats',[]),'swiss':bool(record),
                    'facts_sha256':facts_sha,'fact_context':fact_context}
            if captions:
                unit['captions'] = {'input_sha256':captions['input_sha256'],
                                    'text_source':captions['text_source'], 'composited_frames':True}
            unit['binding'] = digest(unit)
            units.append(unit)
    return units


def pack_units(units: list[dict], max_images: int = 8, max_text_bytes: int | None = None) -> list[list[dict]]:
    text_limit=(max_text_bytes or PROFILES['audit']['input_bytes'])-40000
    batches, batch, hashes = [], [], set()
    for unit in units:
        frames = {f['sha256'] for f in unit['frames']}
        size = len(json.dumps([*batch,unit],ensure_ascii=False).encode())
        byte_sizes={f['sha256']:f.get('image_bytes',0) for u in [*batch,unit] for f in u['frames']}
        body_bound=sum(((value+2)//3)*4 for value in byte_sizes.values())+size+40000
        if batch and (len(hashes|frames)>max_images or size>text_limit or body_bound>8*1024*1024):
            batches.append(batch)
            batch, hashes = [], set()
        # Keep an indivisible unit intact even when it exceeds batching hints.
        batch.append(unit)
        hashes |= frames
    if batch:
        batches.append(batch)
    return batches


def unit_review_recipe() -> PromptRecipe:
    return PromptRecipe('visual-unit-review','核对实际帧与目标内容','逐镜审核JSON',
        '图片已作为实际图像输入。依据图片、相关旁白、公式及源码检查图形含义、标签、遮挡和衔接；不把OCR成功当成图形正确。',
        '返回summary、decision=pending_human_confirmation、risk_notes、must_check、evidence_checks，另有unit_checks，逐项含unit_id、status=ok|block、evidence。卡片墙镜头还需swiss_shot_checks，逐项含shot_id和system/flatness/hierarchy/chart_match四项，每项status与具体evidence，分别核对卡片组件、纸面/金边材质、层级、内容图型匹配，允许样板中的渐变与阴影。任何未看清或缺证据写block。')


def unit_packet(batch: list[dict]) -> tuple[dict, list[dict]]:
    """Build the same image payload for execution and read-only measurement."""
    images, seen, payload_units = [], {}, []
    for unit in batch:
        frames = []
        for frame in unit['frames']:
            if frame['sha256'] not in seen:
                path = Path(frame['path'])
                data = path.read_bytes()
                if hashlib.sha256(data).hexdigest()!=frame['sha256']:
                    raise ValueError('review_frame_changed')
                seen[frame['sha256']] = len(images)
                mime = 'image/png' if path.suffix.lower()=='.png' else 'image/jpeg'
                images.append({'data_url':f'data:{mime};base64,'+base64.b64encode(data).decode()})
            frames.append({k:v for k,v in frame.items() if k!='path'} | {'image_index':seen[frame['sha256']]})
        payload_units.append({k:v for k,v in {**unit,'frames':frames}.items() if k!='fact_context'})
    return {'units':payload_units,'facts':batch[0].get('fact_context'),
            'requires_math_review':any(unit.get('formulas') for unit in batch),
            'operation_key':digest([u['binding'] for u in batch])}, images


def audit_visual_units(plan, session_id: str, cfg, units: list[dict], call) -> list[dict]:
    root = Path(plan.runtime_layout.project_context_dir)/'visual-audits'
    policy_path=Path(plan.runtime_layout.project_context_dir)/'execution-policy.json'
    settings=json.loads(policy_path.read_text(encoding='utf-8')) if policy_path.exists() else {}
    resources={name:{**PROFILES[name],**settings.get('profiles',{}).get(name,{})}
               for name in ('audit','visual_audit')}
    recipe = unit_review_recipe()
    from .prompt_system import load_role_prompt, load_shared_prompts, load_skill_prompt
    review_route = getattr(cfg,'review',None)
    policy = {'recipe':str(recipe),
              'prompt_rules':digest([load_skill_prompt('production-review'),
                                     load_role_prompt('reviewer'),load_shared_prompts(),
                                     (Path(__file__).with_name('prompt_system.py')).read_text(encoding='utf-8'),
                                     (Path(__file__).resolve().parents[2]/'configs/visual-style.json').read_text(encoding='utf-8')]),
              'model':getattr(review_route,'model','unspecified'),'wire':getattr(review_route,'wire_api','unspecified'),
              'endpoint':getattr(review_route,'base_url','unspecified'),
              'provider':getattr(review_route,'provider_name','unspecified'),
              'rules':hashlib.sha256(Path(__file__).read_bytes()).hexdigest()}
    def cache_path(unit):
        limits=resources['audit' if unit.get('formulas') else 'visual_audit']
        return root/(digest([unit['binding'],{**policy,'resources':limits}])+'.json')
    def blocked_error(results):
        blocked=[result for result in results if result['status']!='ok']
        error=ValueError('visual_unit_review_blocked:'+','.join(r['unit_id'] for r in blocked))
        error.quality_diagnostic={'scope':'independent_visual_review','blocked_units':blocked,
            'detail':'审核退回结果不是执行异常；按具体镜头修复后重审，不改讲稿、录音或既有批准。'}
        return error
    cached, pending, rejected = {}, [], []
    for unit in units:
        path = cache_path(unit)
        if path.exists():
            prior = json.loads(path.read_text(encoding='utf-8'))
            if prior.get('binding')==unit['binding']:
                if prior.get('status')=='ok':
                    cached[unit['unit_id']] = prior
                    continue
                if prior.get('status')=='block':
                    rejected.append(prior)
                    continue
        pending.append(unit)
    if rejected:
        raise blocked_error(rejected)
    from .models import PipelineStage
    batches=[]
    for name,limits in resources.items():
        selected=[unit for unit in pending if bool(unit.get('formulas'))==(name=='audit')]
        batches+=pack_units(selected,max_images=limits['images'],max_text_bytes=limits['input_bytes'])
    def audit_batch(batch):
        payload, images = unit_packet(batch)
        reply, meta = call(plan=plan,session_id=session_id,cfg=cfg,role_id='reviewer',stage=PipelineStage.REVIEW,
            task_id='review.outputs',recipe=recipe,payload=payload,images=images,
            prompt_cache=PromptSectionCache())
        checks = {c.get('unit_id'):c for c in reply.get('unit_checks',[])}
        swiss = {c.get('shot_id'):c for c in reply.get('swiss_shot_checks',[])}
        if set(checks) != {u['unit_id'] for u in batch}:
            raise ValueError('visual_unit_review_coverage_required')
        results = []
        for unit in batch:
            check = checks[unit['unit_id']]
            passed=check.get('status')=='ok' and bool(str(check.get('evidence','')).strip())
            swiss_check = swiss.get(unit['unit_id'])
            if unit['swiss']:
                for name in ('system','flatness','hierarchy','chart_match'):
                    item = (swiss_check or {}).get(name,{})
                    if item.get('status')!='ok' or not str(item.get('evidence','')).strip():
                        passed=False
            result = {'unit_id':unit['unit_id'],'binding':unit['binding'],'status':'ok' if passed else 'block',
                      'check':check,'swiss_check':swiss_check,'request':meta,
                      'summary':reply.get('summary'), 'risk_notes':reply.get('risk_notes',[]),
                      'must_check':reply.get('must_check',[])}
            _write_json(cache_path(unit),result)
            results.append(result)
        # Save every verdict in a returned batch before stopping, including
        # successful siblings. A plain continue must not buy the same rejection.
        if any(result['status']!='ok' for result in results):
            raise blocked_error(results)
        return results
    try:
        for results in bounded_map(audit_batch, batches,
                                   max_workers=worker_limit('MANIMIND_REVIEW_MAX_WORKERS'), progress_label='图片审核队列'):
            for result in results:
                cached[result['unit_id']] = result
    except ValueError as exc:
        if getattr(exc,'quality_diagnostic',{}).get('scope')!='independent_visual_review':
            raise
        # bounded_map has joined in-flight batches. Include their rejections so
        # the graph repairs all known failures together, retaining passed units.
        rejected=[]
        for unit in units:
            path=cache_path(unit)
            if path.is_file():
                prior=json.loads(path.read_text(encoding='utf-8'))
                if prior.get('binding')==unit['binding'] and prior.get('status')=='block':
                    rejected.append(prior)
        if rejected:
            raise blocked_error(rejected) from exc
        raise
    return [cached[u['unit_id']] for u in units]


def compact_final_payload(plan, script: dict, evidence: list[dict], audits: list[dict]) -> dict:
    def check_summary(check, limit):
        check = check or {}
        text = str(check.get('evidence',''))
        return {'status':check.get('status'),'evidence':text[:limit],'truncated':len(text)>limit}
    authority=script['production_quality'].get('human_authority')
    receipt = script['production_quality'].get('final_audit',{})
    preparation_checks={c.get('name'):c for c in receipt.get('audit',{}).get('evidence_checks',[])}
    preparation = {'candidate_sha256':receipt.get('candidate_sha256'),'status':receipt.get('status'),
                   'checks':[{'name':name,**check_summary(preparation_checks.get(name),240)}
                             for name in ('mathematics','claim_scope','continuity','spoken_language','language_consistency','visual_load')]}
    if authority:
        preparation={'status':'human_final','authority':authority,
                     'candidate_sha256':script['production_quality']['script_sha256'],
                     'scope':'User-authored final manuscript. Do not judge, rewrite or reject its content or style.'}
    summaries = []
    for audit in audits:
        summary = {k:audit[k] for k in ('unit_id','binding','status')}
        summary['check'] = check_summary(audit.get('check'),600)
        if audit.get('swiss_check'):
            summary['swiss_check'] = {key:check_summary(audit['swiss_check'].get(key),240)
                                     for key in ('system','flatness','hierarchy','chart_match')}
        summaries.append(summary)
    return {'project_id':plan.project_id,'title':plan.title,
            'master_script':{'narrative_contract':script['narrative_contract'],
                             'segments':[{'segment_id':s['segment_id'],'narration':s['narration'],
                                          'input_state':s.get('input_state'),'output_state':s.get('output_state')}
                                         for s in script['script_outline']]},
            'preparation_audit':preparation,
            'visual_audits':summaries,
            'local_checks':[{'segment_id':e['segment_id'],'status':e.get('metadata',{}).get('visual_quality',{}).get('status'),
                             'dispatch_decision':e.get('metadata',{}).get('dispatch_decision')}
                            for e in evidence],
            'operation_key':digest([a['binding'] for a in audits]),
            'review_scope':('The human manuscript is authoritative. Check only whether visuals, captions and execution match it; '
                            'do not re-audit or reject the manuscript content or style. Do not claim to have listened to audio.'
                            if authority else
                            'Validate whole-film claims, narration and transitions using bound text and visual audits; do not claim to have listened to audio.')}


def measure_review_packets(plan, script: dict, evidence: list[dict]) -> dict:
    """Read-only assembly of every current visual packet; never writes audits."""
    from .models import PipelineStage
    from .prompt_system import build_prompt_bundle
    policy_path=Path(plan.runtime_layout.project_context_dir)/'execution-policy.json'
    policy=json.loads(policy_path.read_text(encoding='utf-8')) if policy_path.exists() else {}
    units=review_units(plan,evidence,script)
    packets=[]
    for name in ('audit','visual_audit'):
        limits={**PROFILES[name],**policy.get('profiles',{}).get(name,{})}
        selected=[unit for unit in units if bool(unit.get('formulas'))==(name=='audit')]
        for batch in pack_units(selected,max_images=limits['images'],max_text_bytes=limits['input_bytes']):
            payload,images=unit_packet(batch)
            bundle=build_prompt_bundle(plan=plan,session_id='offline-measurement',role_id='reviewer',
                stage=PipelineStage.REVIEW,recipe=unit_review_recipe(),payload=payload)
            text=bundle.system_prompt+bundle.user_prompt
            packets.append({'units':[u['unit_id'] for u in batch],'profile':name,
                            'text_characters':len(text),'text_utf8_bytes':len(text.encode()),
                            'images':len(images),'image_data_url_bytes':sum(len(i['data_url']) for i in images),
                            'max_output_tokens':limits['output_tokens']*policy['max_sends_per_operation']
                                if limits['output_tokens'] is not None and policy.get('max_sends_per_operation') is not None else None,
                            'max_sends':policy.get('max_sends_per_operation'),'estimated_sends':2})
    return {'status':'measured','units':len(units),'packets':packets,
            'totals':{key:None if any(p[key] is None for p in packets) else sum(p[key] for p in packets) for key in
                      ('text_characters','text_utf8_bytes','images','image_data_url_bytes','max_output_tokens','max_sends','estimated_sends')},
            'scope':'All current visual packets, including cache candidates, assembled once without sending; '
                    'Text/image totals are initial payload sizes; estimated sends are not enforced limits. '
                    'Null upper bounds are not configured. Final summary awaits real audits.'}
