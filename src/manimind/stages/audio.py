"""口播转换、完整录音生产与实测音频分析。"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
from typing import Any

from ..artifact_store import read_output_payload
from ..bootstrap import sanitize_identifier
from ..execution_control import progress_event
from ..llm_client import LLMRuntimeConfig, generate_json_for_role, load_llm_runtime_config
from ..models import ProjectPlan
from ..contract_store import audio_output_contract, _validate_schema
from ..runtime_store import log_progress


def prepare_spoken_narration(plan, session_id: str, outline: list[dict], cfg=None) -> list[dict]:
    """Preserve approved prose and independently audit policy-specific math speech."""
    from ..execution_control import request_task, digest
    from ..runtime_store import _write_json
    import unicodedata
    from ..production_control import active_feedback
    reading_feedback=[f['reason'] for f in active_feedback(plan) if f['checkpoint']=='audio'
                      and re.search(r'读|音译|符号|公式|英文|发音|念',f['reason'])]
    from ..prompt_system import spoken_reading_instructions, spoken_reading_input
    instruction, review_instruction = spoken_reading_instructions()
    payload={**spoken_reading_input(plan,outline),'pronunciation_feedback':reading_feedback}
    source,source_sha=payload['full_narration'],payload['source_sha256']
    boundaries,source_spans=payload['paragraph_boundaries'],payload['source_spans']
    markup = payload['markup_replacements']
    math_formulas = {(s['start_char'],s['end_char'],s['written']):s['formula'].strip()
                     for s in payload['math_spans']}
    math_keys = set(math_formulas)
    chinese=payload['speech_policy']['math_language']=='zh-CN'
    span_keys={(s['start_char'],s['end_char'],s['written']) for s in source_spans}
    policy_sha = digest([5,instruction,review_instruction,payload])
    path = Path(plan.runtime_layout.project_context_dir)/'spoken-narration.json'
    from ..production_assets import spoken_record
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
        received = value.get('replacements')
        if not isinstance(received,list) or any(not isinstance(item,dict) for item in received):
            raise ValueError('spoken_reading_replacements_required')
        if any(item not in markup for item in received if item.get('kind')=='markdown'):
            raise ValueError('spoken_reading_invalid_markup')
        replacements = [item for item in received if item.get('kind')!='markdown']
        error = _validate_schema({**value,'replacements':replacements},audio_output_contract('spoken-reading'),'spoken-reading')
        if error:
            raise ValueError('spoken_reading_invalid_source_span:'+error)
        cursor,parts,terms=0,[],{}
        for replacement_index,item in enumerate(replacements):
            if not isinstance(item,dict):raise ValueError('spoken_reading_invalid_source_span')
            start,end=item.get('start_char'),item.get('end_char')
            if (type(start) is not int or type(end) is not int or start<cursor or end<=start or end>len(source)
                    or item.get('written')!=source[start:end] or item.get('kind') not in {'mathematics','english','number'}
                    or (start,end,item.get('written')) not in span_keys
                    or (re.search(r'[\u3400-\u9fff]',source[start:end]) and (start,end,item.get('written')) not in math_keys)
                    or any(start<boundary<end for boundary in boundaries)
                    or not isinstance(item.get('spoken'),str) or not item['spoken'].strip()):
                raise ValueError('spoken_reading_invalid_source_span:'+json.dumps({
                    'replacement_index':replacement_index,'received':item,
                    'expected_source_spans':source_spans},ensure_ascii=False))
            # Identical notation may denote different objects in different
            # paragraphs. The contextual audit owns consistency for Chinese math.
            if not chinese and item['written'] in terms and terms[item['written']]!=item['spoken']:
                raise ValueError('spoken_reading_inconsistent_term:'+json.dumps({
                    'written':item['written'],'expected_spoken':terms[item['written']],
                    'received_spoken':item['spoken']},ensure_ascii=False))
            terms[item['written']]=item['spoken']
            if chinese and item['kind']!='english':
                identity=unicodedata.normalize('NFKC',math_formulas.get((start,end,item['written']),item['written']))
                if (not re.search(r'[\u3400-\u9fff]',item['spoken'])
                        and not (re.fullmatch(r'[A-Za-z]',identity) and item['spoken']==identity)):
                    raise ValueError('spoken_reading_chinese_required:'+item['written'])
            elif (re.search(r'[\u3400-\u9fff]',item['spoken'])
                    or not re.search(r'[A-Za-z]',unicodedata.normalize('NFKC',item['spoken']))):
                raise ValueError('spoken_reading_english_required:'+item['written'])
            cursor=end
        if not math_keys.issubset({(r['start_char'],r['end_char'],r['written']) for r in replacements if r['kind']=='mathematics'}):
            raise ValueError('spoken_reading_unconverted_notation:complete_formula_required')
        replacements=sorted([*replacements,*markup],key=lambda item:item['start_char'])
        cursor=0
        for item in replacements:
            start,end=item['start_char'],item['end_char']
            if start<cursor:
                raise ValueError('spoken_reading_overlapping_markup')
            parts.extend([source[cursor:start],item['spoken']]);cursor=end
        parts.append(source[cursor:])
        spoken=''.join(parts)
        if value.get('full_spoken_text')!=spoken:
            raise ValueError('spoken_reading_reconstruction_mismatch:'+json.dumps({
                'expected_full_spoken_text':spoken,'received_full_spoken_text':value.get('full_spoken_text')},ensure_ascii=False))
        normalized=unicodedata.normalize('NFKC',spoken)
        # Prose and ordinary digits are valid TTS input. Check original
        # glyphs too: NFKC would hide unconverted mathematical letters/subscripts.
        if (re.search(r'[\\$^_%*/|‖−′″\u0370-\u03ff]',normalized)
                or re.search(r'[⁰¹²³⁴⁵⁶⁷⁸⁹\u2070-\u209f\u1d2c-\u1d6a\u1d9b-\u1dbf\U0001d400-\U0001d7ff]',spoken)
                or any(unicodedata.category(c)=='Sm' for c in normalized)
                or re.search(r'(?<![A-Za-z0-9])(?:[A-Za-z]|\d+|[)\]])\s*!',normalized)
                or re.search(r"(?<![A-Za-z])[A-Za-z]'+(?![A-Za-z])",normalized)
                or re.search(r'(?<![A-Za-z0-9])(?:[A-Za-z]|\d+)\s*[-‐‑‒–—]\s*(?:[A-Za-z]|\d+)(?![A-Za-z0-9])',normalized)
                or re.search(r'(?<![A-Za-z])[A-Za-z]\s*\(',normalized)
                or re.search(r'[\[(]\s*(?:[A-Za-z]|[+-]?\d+)\s*,\s*(?:[A-Za-z]|[+-]?\d+)\s*[)\]]',normalized)):
            raise ValueError('spoken_reading_unconverted_notation:'+json.dumps({
                'remaining_characters':sorted({c for c in spoken if c in '\\$^_%*/⁰¹²³⁴⁵⁶⁷⁸⁹₀₁₂₃₄₅₆₇₈₉'
                    or '\u0370'<=c<='\u03ff' or '\U0001d400'<=c<='\U0001d7ff'
                    or unicodedata.category(c)=='Sm'})},ensure_ascii=False))
        return {**value,'replacements':replacements}
    schema=audio_output_contract('spoken-reading')
    audit=cached['audit'] if candidate is not None else None
    def validate_audit(value):
        if not isinstance(value,dict):raise ValueError('spoken_reading_audit_invalid')
        if _validate_schema(value,audio_output_contract('spoken-reading-audit'),'spoken-reading-audit'):
            raise ValueError('spoken_reading_audit_invalid')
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
        from ..execution_control import repair_limit
        # Feed every current rejection to the writer and independently re-audit.
        for _ in range(repair_limit(plan)+(1 if candidate is None else 0)):
            conversion_payload=dict(payload)
            dependencies={'source':source_sha,'policy':policy_sha}
            recipe='spoken-reading'
            if candidate is not None:
                conversion_payload.update(previous_candidate=candidate,audit_feedback=audit)
                dependencies['repair_from']=digest([candidate,audit,previous_requests])
                recipe+=':repair'
            log_progress(session_id,'spoken-reading','口播审核退回：按具体意见定向修复并重新独立审核'
                          if candidate is not None else '口播转换 part：保留正文，数学使用'+payload['speech_policy']['math_language']+'读法')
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
                'speech_policy':payload['speech_policy'],'reading_policy_version':payload['reading_policy_version'],
                'manuscript_parser_sha256':payload['manuscript_parser_sha256'],
                'context_sha256':digest(payload['math_context']),
                'candidate':candidate,'candidate_sha256':candidate_sha,
                'audit':audit,'status':audit['status'],'requests':previous_requests,
                'writer':'API spoken-reading part and independent reviewer','consumers':['tts','audio reviewer'],
                'lifecycle':'this exact approved written manuscript and reading policy',
                'invalidation':'written manuscript, language policy, definitions, instructions, candidate or audit changes'}
            candidate_path=Path(plan.runtime_layout.session_context_root)/sanitize_identifier(session_id)/'spoken-reading'/(digest(record)+'.json')
            _write_json(candidate_path,record)
            pending_path=Path(plan.runtime_layout.project_context_dir)/'spoken-reading-pending.json'
            if audit['status']=='pass':
                if path.is_file():
                    from ..production_assets import version
                    version(plan,'spoken',json.loads(path.read_text(encoding='utf-8')))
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


def prepare_narration_prosody(plan, session_id, outline, cfg=None):
    """A separately cached, independently audited part; never edits the manuscript."""
    from ..execution_control import digest, request_task, repair_limit, progress_event
    from ..runtime_store import _write_json
    from ..prompt_system import narration_prosody_instructions
    from ..tts import build_prosody_text
    from ..production_assets import spoken_record
    from ..production_control import active_feedback
    source = ''.join(row['spoken_text'] for row in outline)
    reading = spoken_record(plan)['candidate']
    if reading['full_spoken_text'] != source:
        raise ValueError('prosody_spoken_source_mismatch')
    protected, delta = [], 0
    for row in reading.get('replacements', []):
        start = row['start_char'] + delta
        if row.get('kind') != 'markdown':
            protected.append({'start_char': start, 'end_char': start + len(row['spoken']), 'text': row['spoken']})
        delta += len(row['spoken']) - (row['end_char'] - row['start_char'])
    boundaries, offset = [], 0
    for row in outline[:-1]:
        offset += len(row['spoken_text'])
        boundaries.append(offset)
    instructions = narration_prosody_instructions()
    feedback = [row['reason'] for row in active_feedback(plan) if row['checkpoint'] == 'audio']
    source_sha, policy_sha = digest(source), digest([instructions, protected, boundaries, feedback])
    payload = {'source_sha256': source_sha, 'full_spoken_text': source, 'protected_spans': protected,
               'paragraph_boundaries': boundaries, 'pronunciation_feedback': feedback}
    root = Path(plan.runtime_layout.project_context_dir)
    path = root/'narration-prosody.json'
    pending = root/'prosody-pending.json'
    cached = json.loads(path.read_text(encoding='utf-8')) if path.is_file() else {}
    if pending.is_file():
        pointer = json.loads(pending.read_text(encoding='utf-8'))
        candidate_path = Path(pointer['path'])
        sessions = Path(plan.runtime_layout.session_context_root).resolve()
        if (not candidate_path.resolve().is_relative_to(sessions) or not candidate_path.is_file()
                or hashlib.sha256(candidate_path.read_bytes()).hexdigest() != pointer['sha256']):
            raise ValueError('prosody_pending_evidence_changed')
        cached = json.loads(candidate_path.read_text(encoding='utf-8'))
    def validate_candidate(value):
        if not isinstance(value, dict) or value.get('source_sha256') != source_sha:
            raise ValueError('prosody_source_mismatch')
        error = _validate_schema(value,audio_output_contract('prosody'),'prosody')
        if error:
            raise ValueError('prosody_exact_text_coverage_required:'+error)
        build_prosody_text(source, value.get('groups'), protected)
        return value
    candidate, audit = None, None
    def validate_audit(value):
        checks = value.get('checks', []) if isinstance(value, dict) else []
        if (_validate_schema(value,audio_output_contract('prosody-audit'),'prosody-audit')
                or not isinstance(value, dict) or value.get('candidate_sha256') != digest(candidate)
                or value.get('status') not in {'pass', 'block'} or not isinstance(checks, list) or len(checks) != 4
                or any(not isinstance(row, dict) or row.get('status') not in {'pass', 'block'}
                       or not isinstance(row.get('evidence'), str) or not row['evidence'].strip() for row in checks)
                or {row.get('name') for row in checks} != {'coverage', 'semantic_boundaries', 'protected_readings', 'pacing'}
                or value['status'] == 'pass' and any(row['status'] != 'pass' for row in checks)):
            raise ValueError('prosody_audit_invalid')
        return value
    if cached.get('source_sha256') == source_sha and cached.get('policy_sha256') == policy_sha:
        candidate = validate_candidate(cached.get('candidate'))
        audit = validate_audit(cached.get('audit'))
        text = build_prosody_text(source, candidate['groups'], protected)
        if (cached.get('candidate_sha256') != digest(candidate) or cached.get('tts_text') != text
                or cached.get('status') != audit['status']):
            raise ValueError('prosody_cache_changed')
        if audit['status'] == 'pass':
            progress_event('task', 'audio.prosody', '配音断句与停顿', state='completed', detail='复用当前稿件已通过的断句')
            return cached
    cfg = cfg or load_llm_runtime_config()
    progress_event('task', 'audio.prosody', '配音断句与停顿', state='started')
    schema = audio_output_contract('prosody')
    for _ in range(repair_limit(plan) + (1 if candidate is None else 0)):
        current = {**payload}
        if candidate is not None:
            current.update(previous_candidate=candidate, audit_feedback=audit)
        with request_task(plan, session_id, task_id='audio.prosody', stage='plan', profile='script', target='audio',
                recipe='prosody', dependencies={'source': source_sha, 'policy': policy_sha, 'repair': digest([candidate, audit])}):
            candidate, meta = generate_json_for_role(cfg=cfg, role_id='coordinator', instructions=instructions[0],
                prompt=json.dumps(current, ensure_ascii=False), contract=schema, validate=validate_candidate)
        candidate = validate_candidate(candidate)
        text = build_prosody_text(source, candidate['groups'], protected)
        progress_event('task', 'audio.prosody-audit', '断句独立审核', state='started')
        with request_task(plan, session_id, task_id='audio.prosody-audit', stage='plan', profile='text_audit', target='audio',
                recipe='prosody-audit', dependencies={'candidate': digest(candidate), 'policy': policy_sha}):
            audit, audit_meta = generate_json_for_role(cfg=cfg, role_id='reviewer', instructions=instructions[1],
                prompt=json.dumps({**payload, 'candidate': candidate, 'candidate_sha256': digest(candidate),
                                   'tts_text': text}, ensure_ascii=False), validate=validate_audit)
        audit = validate_audit(audit)
        record = {'source_sha256': source_sha, 'policy_sha256': policy_sha, 'candidate': candidate,
                  'candidate_sha256': digest(candidate), 'protected_spans': protected, 'tts_text': text,
                  'tts_text_sha256': hashlib.sha256(text.encode()).hexdigest(), 'audit': audit,
                  'status': audit['status'], 'requests': [meta, audit_meta],
                  'writer': 'prosody planner and independent reviewer', 'consumers': ['tts', 'audio integrity gate'],
                  'lifecycle': 'this exact approved spoken manuscript and prosody policy',
                  'invalidation': 'spoken text, protected readings, instructions, feedback or candidate changes'}
        candidate_path = Path(plan.runtime_layout.session_context_root)/sanitize_identifier(session_id)/'prosody'/(digest(record)+'.json')
        _write_json(candidate_path, record)
        progress_event('task', 'audio.prosody-audit', '断句独立审核',
                       state='completed' if audit['status'] == 'pass' else 'failed')
        if audit['status'] == 'pass':
            _write_json(path, record)
            pending.unlink(missing_ok=True)
            progress_event('task', 'audio.prosody', '配音断句与停顿', state='completed', detail=f'{len(candidate["groups"])} 个呼吸组')
            return record
        _write_json(pending, {'path': str(candidate_path), 'sha256': hashlib.sha256(candidate_path.read_bytes()).hexdigest()})
    raise ValueError('prosody_audit_blocked:' + str(candidate_path))


def synthesize_and_build_timing(
    *, plan: ProjectPlan, session_id: str, storyboard_outline: list[dict[str, Any]],
    handoff_notes: dict[str, Any], cfg: LLMRuntimeConfig | None,
    only_segments: list[str] | None = None,
) -> dict[str, Any]:
    """Synthesize the entire manuscript once, then align the received waveform."""
    from ..tts import TTSJob, build_tts_adapter
    from ..production_quality import NARRATION_PROFILE
    from ..production_control import load_control, active_feedback
    from ..audio_timeline import narration_identity
    from ..execution_control import digest, request_task
    from ..runtime_store import _write_json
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
        from ..tts import validate_local_speech
        validate_local_speech()
    if not os.environ.get('MANIMIND_AUDIO_TRANSCRIPT_COMMAND'):
        raise RuntimeError('complete_audio_actual_transcript_required:请配置完整音轨的实际ASR命令；不以TTS时间戳冒充转写')
    rows = prepare_spoken_narration(plan,session_id,rows,cfg)
    prosody = prepare_narration_prosody(plan, session_id, rows, cfg)
    text = prosody['tts_text']
    if not text.strip():
        raise ValueError('tts_complete_narration_empty')
    control = load_control(plan)
    # A return changes the next full take. A visual/segment identifier must not
    # turn the audio job back into independent sentence or paragraph synthesis.
    spoken_path=Path(plan.runtime_layout.project_context_dir)/'spoken-narration.json'
    reading_sha=hashlib.sha256(spoken_path.read_bytes()).hexdigest()
    revision = digest([reading_sha,{key:value for key,value in control.get('revisions', {}).items() if key.startswith('audio:')}])
    # Preserve the old take/index even when the new policy passes but TTS fails.
    from ..production_assets import version
    for filename,kind in [('timing_manifest.json','audio'),('audio-timeline.json','alignment')]:
        previous=Path(plan.runtime_layout.project_context_dir)/filename
        if previous.is_file():
            version(plan,kind,json.loads(previous.read_text(encoding='utf-8')))
    output = Path(plan.runtime_layout.output_dir)/'audio/complete'/f'{digest([text,provider,revision])}.wav'
    output.parent.mkdir(parents=True, exist_ok=True)
    job = TTSJob(project_id=plan.project_id, script_text=text, output_path=str(output),
        voice='default', language='auto', complete_narration=True,
        generation_revision=int(revision[:8],16),
        instructions=(NARRATION_PROFILE['delivery']+'\n'+ '\n'.join(
            item['reason'] for item in active_feedback(plan) if item['checkpoint']=='audio'))[:2000])
    stream_reference = None
    try:
        with request_task(plan, session_id, task_id='audio.complete_narration', stage='plan',
                profile='tts', target='audio', dependencies={'text':text,'provider':provider,
                'synthesis_scope':'complete_narration','revision':revision,'reading':reading_sha}):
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
        **({'stream_recording':stream_reference} if stream_reference else {}),
        'complete_audio_sha256':hashlib.sha256(result.read_bytes()).hexdigest(),
        'spoken_narration_sha256':hashlib.sha256(spoken_path.read_bytes()).hexdigest(),
        'speech_policy':dict(plan.speech_policy),
        'prosody_sha256':hashlib.sha256((Path(plan.runtime_layout.project_context_dir)/'narration-prosody.json').read_bytes()).hexdigest(),
        'tts_text_sha256':hashlib.sha256(text.encode()).hexdigest(),
        'segments':{},'audio_quality':{},'alignment_status':'pending',
        'narration_sha256':narration_identity({'script_outline':rows})}
    # Persist the valid take before any ASR or alignment. A failure after this
    # point must never purchase another take on an ordinary continue.
    _write_json(Path(plan.runtime_layout.project_context_dir)/'timing_manifest.json',timing)
    return analyze_complete_audio(plan,session_id,storyboard_outline=rows,timing=timing)


def analyze_complete_audio(plan, session_id, *, storyboard_outline=None, timing=None):
    from ..execution_control import digest, progress_operation
    from ..audio_timeline import split_complete_audio
    from ..audio_quality import check_complete_take
    from ..bootstrap import sanitize_identifier
    from ..runtime_store import _write_json
    from ..production_quality import require_audio_timing
    root=Path(plan.runtime_layout.project_context_dir)
    timing = timing or json.loads((root/'timing_manifest.json').read_text(encoding='utf-8'))
    script=(read_output_payload(plan,session_id,f'{plan.project_id}.narration.script') or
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
        from ..failure import failure_feedback
        review={'status':'unavailable','issues':[str(exc)],'wav_sha256':timing['complete_audio_sha256'],
                'failure':failure_feedback(exc)}
        for key in ('raw_transcript', 'audio_diagnostic'):
            if hasattr(exc, key):
                review[key] = getattr(exc, key)
    transcript=review.get('transcript')
    try:
        with progress_operation('audio.alignment', '匹配实测时间与讲稿', part='audio',
                                object_id='audio.recording', object_label='完整录音与时间映射'):
            segments=split_complete_audio(result,rows,transcript=transcript,allow_partial=True)
        alignment_status='complete' if len(segments)==len(rows) else 'partial'
    except (ValueError,RuntimeError) as exc:
        segments={};alignment_status='invalid'
        review.setdefault('issues',[]).append(str(exc))
    from ..audio_timeline import validate_timeline,timeline_path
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


def audio_request_blockers(requests):
    """Unsettled narration work must be resolved before starting another take."""
    return [row for row in requests if row['identity'].get('stage')=='plan' and
            (row['identity'].get('task_id','').startswith('audio.') or row['identity'].get('recipe')=='speech')]


def run_audio_action(plan, state):
    """Produce/reuse audio in the Graph-owned transient state, preserving failures."""
    from ..artifact_store import read_project_output, write_json as _write_json
    from ..audio_timeline import build_timeline
    from ..execution_control import digest
    from ..production_quality import require_audio_timing
    session_id = state['session_id']
    script = read_project_output(plan,'narration.script')
    from ..production_quality import require_preproduction
    require_preproduction(script,plan)
    timing_path=Path(plan.runtime_layout.project_context_dir)/'timing_manifest.json'
    reuse=False
    reading_path=Path(plan.runtime_layout.project_context_dir)/'spoken-narration.json'
    if reading_path.is_file():
        reading=json.loads(reading_path.read_text(encoding='utf-8'))
        source=''.join(r['narration'] for r in script['script_outline'])
        if reading.get('source_sha256')!=hashlib.sha256(source.encode()).hexdigest():
            state['redo_audio']=True
    if not state.get('redo_audio') and timing_path.is_file():
        require_audio_timing(plan,script)
        reuse=True
    if reuse:
        timing=json.loads(timing_path.read_text(encoding='utf-8'))
        from ..audio_quality import COMPLETE_TAKE_POLICY
        previous_review=timing.get('audio_quality',{}).get('complete_take_review',{})
        if previous_review.get('status')!='unavailable' and previous_review.get('policy')!=COMPLETE_TAKE_POLICY:
            timing=analyze_complete_audio(plan,session_id,timing=timing)
    else:
        from ..execution_control import pending_requests,RequestBlocked
        if audio_request_blockers(pending_requests(plan)):
            raise RequestBlocked('request_result_unknown_in_prior_scope')
        from ..visual_preparation import during_audio
        with during_audio(plan, session_id):
            timing=synthesize_and_build_timing(plan=plan,session_id=session_id,
                storyboard_outline=script['script_outline'],handoff_notes={},cfg=None,
                only_segments=state.get('targets') if state.get('redo_audio') else None)
    state['audio_master']=timing['complete_audio_path']
    state['warnings']=list(timing.get('audio_quality',{}).get('issues',[]))
    try:
        from ..execution_control import progress_operation
        with progress_operation('audio.timeline', '提交段落时间索引', part='audio',
                                object_id='audio.recording', object_label='完整录音与时间映射'):
            build_timeline(plan,script,timing)
    except (ValueError,RuntimeError) as exc:
        from ..audio_timeline import narration_identity,timeline_path
        diagnostic={'detail':str(exc),'complete_audio_sha256':timing['complete_audio_sha256'],
                    'writer':'alignment','lifecycle':'this alignment attempt'}
        from ..bootstrap import sanitize_identifier
        reference=Path(plan.runtime_layout.session_context_root)/sanitize_identifier(session_id)/'artifacts'/('alignment-'+digest(diagnostic)+'.json')
        _write_json(reference,diagnostic)
        _write_json(timeline_path(plan),{'version':2,'narration_sha256':narration_identity(script),
            'complete_audio_sha256':timing['complete_audio_sha256'],'segments':{},
            'gaps':[r['segment_id'] for r in script['script_outline']]})
        state['warnings'].append('时间映射无效，录音保留供完整试听；诊断：'+str(reference))
    if timing.get('alignment_status')=='partial':
        state['warnings'].append('时间映射尚有缺口；保留录音，补齐句级时间后交付。')
    from ..production_quality import NARRATION_PROFILE
    provider=timing.get('tts_provider','unknown')
    state['preview']={'audio':state['audio_master'],'narration_profile':dict(NARRATION_PROFILE),
        'voice_control':{'provider':provider,'text_direction_supported':provider=='remote_speech',
            'note':'本地模型以参考音频控制声音，不声称支持文字语调指令。完整录音仍须实际转写、声学检查与人工试听。'}}
    state['redo_audio'] = False
    progress_event('artifact', 'audio.recording', '录音已就绪，等待完整试听', state='completed', ready=True,
        part='audio', object_id='audio.recording', object_label='完整录音与时间映射',
        version=timing['complete_audio_sha256'], reused=reuse,
        outcome='时间映射：'+str(timing.get('alignment_status', 'unknown')))
