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
from ..llm_client import LLMRuntimeConfig, generate_json_for_role, load_llm_runtime_config
from ..models import ProjectPlan
from ..runtime_store import log_progress


def prepare_spoken_narration(plan, session_id: str, outline: list[dict], cfg=None) -> list[dict]:
    """Preserve bilingual prose, convert notation to English speech, then audit it."""
    from ..execution_control import request_task, digest
    from ..runtime_store import _write_json
    import unicodedata
    source = ''.join(row['narration'] for row in outline)
    source_sha = hashlib.sha256(source.encode()).hexdigest()
    from ..production_control import active_feedback
    reading_feedback=[f['reason'] for f in active_feedback(plan) if f['checkpoint']=='audio'
                      and re.search(r'读|音译|符号|公式|英文|发音|念',f['reason'])]
    from ..prompt_system import spoken_reading_instructions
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
    policy_sha = digest([4,instruction,review_instruction,reading_feedback,boundaries,source_spans])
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
            if (re.search(r'[\u3400-\u9fff]',item['spoken'])
                    or not re.search(r'[A-Za-z]',unicodedata.normalize('NFKC',item['spoken']))):
                raise ValueError('spoken_reading_english_required:'+item['written'])
            parts.extend([source[cursor:start],item['spoken']]);cursor=end
        parts.append(source[cursor:])
        spoken=''.join(parts)
        if value.get('full_spoken_text')!=spoken:
            raise ValueError('spoken_reading_reconstruction_mismatch:'+json.dumps({
                'expected_full_spoken_text':spoken,'received_full_spoken_text':value.get('full_spoken_text')},ensure_ascii=False))
        normalized=unicodedata.normalize('NFKC',spoken)
        # English prose and ordinary digits are valid TTS input. Check original
        # glyphs too: NFKC would hide unconverted mathematical letters/subscripts.
        if (re.search(r'[\\$^_%*/\u0370-\u03ff]',normalized)
                or re.search(r'[⁰¹²³⁴⁵⁶⁷⁸⁹₀-₉\U0001d400-\U0001d7ff]',spoken)
                or any(unicodedata.category(c)=='Sm' for c in normalized)):
            raise ValueError('spoken_reading_unconverted_notation:'+json.dumps({
                'remaining_characters':sorted({c for c in spoken if c in '\\$^_%*/⁰¹²³⁴⁵⁶⁷⁸⁹₀₁₂₃₄₅₆₇₈₉'
                    or '\u0370'<=c<='\u03ff' or '\U0001d400'<=c<='\U0001d7ff'
                    or unicodedata.category(c)=='Sm'})},ensure_ascii=False))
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
                          if candidate is not None else '口播转换 part：保留中英文，数学书面式转英文读法')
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
        voice='default', language='auto', complete_narration=True,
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
    return analyze_complete_audio(plan,session_id,storyboard_outline=rows,timing=timing)


def analyze_complete_audio(plan, session_id, *, storyboard_outline=None, timing=None):
    from ..execution_control import digest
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
    transcript=review.get('transcript')
    try:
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
        if not timing.get('audio_quality'):
            timing=analyze_complete_audio(plan,session_id,timing=timing)
    else:
        timing=synthesize_and_build_timing(plan=plan,session_id=session_id,
            storyboard_outline=script['script_outline'],handoff_notes={},cfg=None,
            only_segments=state.get('targets') if state.get('redo_audio') else None)
    state['audio_master']=timing['complete_audio_path']
    state['warnings']=list(timing.get('audio_quality',{}).get('issues',[]))
    try:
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
