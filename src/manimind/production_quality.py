"""Versioned production gates. Reports bind the text/media actually inspected."""
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
import re
from typing import Any

PRODUCTION_VERSION = 2
MAX_SCREEN_UNITS = 70
NARRATION_PROFILE = {
    'register':'自然、克制的科学讲解，保留原稿的中文或英文；全片由同一位讲述者连续解释。',
    'viewpoint':'以客观陈述为主，需要共同操作时中文统一用“我们”、英文用we；不随意切换人称或语体。',
    'terminology':'同一概念保持同一名称、简称和读法，首次解释后沿用，不逐句更换同义称呼。',
    'delivery':'语气平稳且有自然重音，按因果与语义停连；保留对应语言的声调或重音、正常问句和必要强调，不逐句重新开场或播报式收尾。',
    'expression':'用常见、准确的动词讲清对象、操作和结果；术语先解释再沿用，避免抽象名词堆叠，不把制作要求和审核字段读进旁白。句长随内容变化，不为套句式删条件。',
}


def policy_files() -> list[Path]:
    root = Path(__file__).resolve().parents[2]
    files = [Path(__file__),Path(__file__).with_name('audio_quality.py'),Path(__file__).with_name('pocket_worker.py'),
             Path(__file__).with_name('prompt_system.py'),Path(__file__).with_name('contract_store.py'),Path(__file__).with_name('visual_quality.py'),
             Path(__file__).with_name('context_assembly.py'),
             Path(__file__).with_name('swiss_production.py'), Path(__file__).with_name('worker_adapters.py'),
             Path(__file__).with_name('humanizer.py'), Path(__file__).with_name('manuscript.py'), Path(__file__).with_name('tts.py'),
             root/'scripts/html_to_video.js',root/'scripts/manim_layout.py',root/'scripts/frame-ocr.ps1',root/'configs/visual-style.json']
    files += list((root/'resources/skills/mathematician-humanizer').rglob('*.*'))
    files += [p for p in (root/'resources/skills/html-animation').rglob('*') if p.is_file()]
    return sorted(set(files))


def policy_fingerprint() -> str:
    root = Path(__file__).resolve().parents[2]
    paths = [Path(__file__).with_name(name) for name in ('contract_store.py','humanizer.py')]
    paths += list((root/'resources/skills/mathematician-humanizer').rglob('*.*'))
    from dataclasses import asdict
    from .prompt_system import script_audit_recipe, humanizer_edit_recipe
    from .manuscript import parser_fingerprint
    return fingerprint({'version':'text-policy-v5','audit':asdict(script_audit_recipe()),
                        'narration_audit':asdict(script_audit_recipe(narration_only=True)),
                        'narration_profile':NARRATION_PROFILE,
                        'editor':asdict(humanizer_edit_recipe()),
                        'manuscript_parser':parser_fingerprint(),
                        'files':{str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
                                 for p in paths if p.is_file()}})


def source_fingerprint(plan) -> str:
    from .artifact_store import output_path_for_key
    paths={Path(p) for p in plan.source_bundle.source_paths()}
    evidence = Path(plan.runtime_layout.project_context_dir)/'humanizer-evidence.json'
    if evidence.is_file():
        paths.add(evidence)
    paths.update(output_path_for_key(plan,'unused',f'{plan.project_id}.{key}') for key in
                 ['research.summary','glossary','formula.catalog'])
    bundle = plan.source_bundle.to_dict()
    bundle.pop('style_refs', None)
    return fingerprint({'source_bundle':bundle,
        'files':{str(p):hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(paths)}})


def fingerprint(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def text_units(text: str) -> int:
    """Layout units, not a linguistic quality score: CJK glyphs plus word tokens."""
    return len(re.findall(r"[\u3400-\u9fff]|[A-Za-z0-9]+", text))


def script_content(outline: list[dict], narrative: dict) -> dict:
    return {"narrative_contract": narrative, "segments": outline}


def preserve_formula_math(baseline: list[dict], edited: list[dict]) -> None:
    """Ignore only TeX spacing tokens; keep the audited formula's exact bytes."""
    spacing = {r'\ ',r'\,',r'\;',r'\:',r'\!',r'\quad',r'\qquad',r'\enspace',
               r'\thinspace',r'\medspace',r'\thickspace'}
    labels = re.compile(r'\\(?:text|textrm|textsf|texttt|textit|textbf|mbox|operatorname|mathrm|mathbf|mathsf|mathtt|mathit)\*?\s*\{')
    def tokens(formula):
        result=[];cursor=0
        while True:
            match=labels.search(formula,cursor)
            end=match.start() if match else len(formula)
            result.extend(t for t in re.findall(r'\\[A-Za-z]+|\\.|[^\\\s]',formula[cursor:end]) if t not in spacing)
            if not match:
                return result
            depth=1;stop=match.end()
            while stop<len(formula) and depth:
                if formula[stop]=='\\':
                    stop+=2;continue
                if formula[stop]=='{':depth+=1
                elif formula[stop]=='}':depth-=1
                stop+=1
            if depth:
                return [('unparsed',formula)]
            # Spaces inside labels/operators can change visible words; keep
            # the entire balanced group literal rather than normalizing it.
            result.append(('label',formula[match.start():stop]));cursor=stop
    if [s['segment_id'] for s in baseline]!=[s['segment_id'] for s in edited]:
        raise ValueError('humanizer_changed_segment_order')
    for before,after in zip(baseline,edited):
        left,right=before['formulas'],after['formulas']
        if len(left)!=len(right) or any(tokens(a)!=tokens(b) for a,b in zip(left,right)):
            raise ValueError('humanizer_changed_protected_formulas:'+before['segment_id'])
    for before,after in zip(baseline,edited):
        after['formulas']=list(before['formulas'])


def validate_script(outline: list[dict], narrative: dict) -> list[dict]:
    issues = []
    for field in ("central_question", "throughline", "ending_answer"):
        if not isinstance(narrative.get(field), str) or not narrative[field].strip():
            issues.append({"field": f"narrative_contract.{field}", "reason": "missing"})
    for index, entry in enumerate(outline):
        sid = entry["segment_id"]
        for field in ("narration", "input_state", "output_state", "purpose"):
            if not isinstance(entry.get(field), str) or not entry[field].strip():
                issues.append({"segment_id": sid, "field": field, "reason": "missing"})
        # State handoffs are explicit references. Semantic adequacy is checked by
        # a separate full-script reviewer, never inferred from string overlap.
        if index and entry.get("input_from") != outline[index-1].get("segment_id"):
            issues.append({"segment_id": sid, "field": "input_from", "reason": "broken_handoff"})
        beats = entry.get("visual_beats")
        if not isinstance(beats, list) or not beats:
            issues.append({"segment_id": sid, "field": "visual_beats", "reason": "missing"})
            continue
        end = 0.0
        for beat in beats:
            if not isinstance(beat, dict):
                issues.append({"segment_id": sid, "reason": "invalid_visual_beat"})
                continue
            start, stop = beat.get("start_fraction"), beat.get("end_fraction")
            valid = (type(start) in (int, float) and type(stop) in (int, float)
                     and math.isfinite(start) and math.isfinite(stop) and 0 <= start < stop <= 1
                     and abs(start-end) < .001)
            if not valid:
                issues.append({"segment_id": sid, "reason": "invalid_beat_coverage"})
            else:
                end = float(stop)
            labels = beat.get("on_screen_text")
            if not isinstance(labels, list) or any(not isinstance(s, str) for s in labels):
                issues.append({"segment_id": sid, "reason": "invalid_screen_text"})
            if not isinstance(beat.get("action"), str) or not beat["action"].strip():
                issues.append({"segment_id": sid, "reason": "missing_visual_action"})
        if abs(end-1) > .001:
            issues.append({"segment_id": sid, "reason": "incomplete_beat_coverage"})
    return issues


def require_script_audit(audit: dict, candidate: dict, *, phase: str, require_language: bool = True,
                         mathematical_only: bool = False, contract_only: bool = False,
                         narration_only: bool = False) -> dict:
    if not isinstance(audit,dict):
        raise ValueError(f'{phase}:audit_object_required')
    if audit.get("candidate_sha256") != fingerprint(candidate):
        raise ValueError(f"{phase}:audit_version_mismatch")
    checks = audit.get("evidence_checks")
    required = {"mathematics", "claim_scope"} if mathematical_only else {"mathematics", "claim_scope", "continuity", "spoken_language", "visual_load"}
    if narration_only:
        required.discard('visual_load')
        if audit.get('audit_scope') != 'narration':
            raise ValueError(f'{phase}:narration_scope_required')
    if require_language and not mathematical_only:
        required.add('language_consistency')
    if (not isinstance(checks,list)
            or any(not isinstance(c,dict) or not isinstance(c.get('name'),str)
                   or c.get('status') not in ('ok','block','missing') for c in checks)):
        raise ValueError(f'{phase}:audit_unique_typed_checks_required:'
                         'evidence_checks must be an array of objects with name:string, '
                         'status:ok|block|missing and evidence:string; '
                         f'required names={",".join(sorted(required))}')
    by_name = {c['name']:c for c in checks}
    if narration_only and 'visual_load' in by_name:
        raise ValueError(f'{phase}:visual_check_outside_narration_scope')
    if len(by_name)!=len(checks):
        raise ValueError(f'{phase}:audit_unique_typed_checks_required:duplicate evidence_checks.name')
    if not required.issubset(by_name):
        raise ValueError(f"{phase}:audit_coverage_missing:{','.join(sorted(required-set(by_name)))}")
    for name in required:
        check = by_name[name]
        if ((not contract_only and check.get("status") != "ok")
                or not isinstance(check.get("evidence"), str) or not check["evidence"].strip()):
            raise ValueError(f"{phase}:audit_blocked:{name}")
    if mathematical_only:
        # This is permission to edit the mathematically checked baseline,
        # never a language approval or permission to synthesize speech.
        return {"phase": phase, "candidate_sha256": fingerprint(candidate), "status": "contract_valid" if contract_only else "pass",
                "scope": "mathematics_and_claim_scope", "editorial_pending": True, "audit": audit}
    recommendation=audit.get('return_recommendation_if_needed')
    if not isinstance(recommendation,dict) or type(recommendation.get('should_return')) is not bool:
        raise ValueError(f'{phase}:return_recommendation_required')
    if not contract_only and recommendation['should_return'] is not False:
        raise ValueError(f"{phase}:return_recommended_or_unknown")
    # The auditor must cite the actual adjacent narration, not merely say
    # 'has bridge'. Verify quoted spans; the LLM supplies the semantic judgment.
    pairs = audit.get("continuity_pairs")
    segments = candidate["segments"]
    expected = {(a["segment_id"], b["segment_id"]): (a, b) for a, b in zip(segments, segments[1:])}
    if not isinstance(pairs, list) or len(pairs) != len(expected):
        raise ValueError(f"{phase}:continuity_coverage_missing")
    seen = set()
    for pair in pairs:
        if not isinstance(pair,dict):
            raise ValueError(f'{phase}:invalid_continuity_pair')
        key = (pair.get("from_segment"), pair.get("to_segment"))
        if any(not isinstance(k,str) for k in key) or key not in expected or key in seen:
            raise ValueError(f"{phase}:invalid_continuity_pair")
        seen.add(key)
        left, right = expected[key]
        if contract_only and pair.get('status') in ('block','missing') and pair.get('reason'):
            continue
        if (pair.get("status") != "ok" or not pair.get("reason")
                or not pair.get("from_quote") or pair["from_quote"] not in left["narration"]
                or not pair.get("to_quote") or pair["to_quote"] not in right["narration"]):
            raise ValueError(f"{phase}:unsupported_continuity_claim")
    if require_language:
        language=audit.get('language_checks',[])
        if not isinstance(language,list) or any(not isinstance(c,dict) or not isinstance(c.get('segment_id'),str) for c in language):
            raise ValueError(f'{phase}:language_checks_array_required')
        if contract_only:
            # A model may quote across the sentence boundary. Resolve only a
            # unique, verbatim span and keep its actual intersection with the
            # required sentence; never rewrite its assessment or source text.
            language=[dict(item) for item in language]
            audit={**audit,'language_checks':language}
        by_segment={c.get('segment_id'):c for c in language if isinstance(c,dict)}
        if len(language)!=len(segments) or set(by_segment)!={s['segment_id'] for s in segments}:
            raise ValueError(f'{phase}:language_coverage_missing')
        for segment in segments:
            item=by_segment[segment['segment_id']]
            if contract_only and item.get('status') in ('block','missing') and str(item.get('evidence','')).strip():
                continue
            sentences=[s for s in re.split(r'(?<=[。！？!?])\s*',segment['narration']) if s.strip()]
            if not sentences:
                raise ValueError(f'{phase}:language_empty_narration')
            if contract_only:
                narration=segment['narration']
                for key,sentence in [('first_quote',sentences[0]),('last_quote',sentences[-1])]:
                    quote=item.get(key)
                    if not isinstance(quote,str) or not quote:
                        continue
                    start=narration.find(quote)
                    if start<0 or narration.find(quote,start+1)>=0:
                        continue
                    boundary=narration.find(sentence) if key=='first_quote' else narration.rfind(sentence)
                    left,right=max(start,boundary),min(start+len(quote),boundary+len(sentence))
                    if left>=right:
                        continue
                    resolved=narration[left:right]
                    resolved=resolved[:80] if key=='first_quote' else resolved[-80:]
                    if resolved!=quote:
                        item['requested_'+key]=quote
                        item[key]=resolved
            if (item.get('status')!='ok' or not str(item.get('evidence','')).strip()
                or any(not isinstance(item.get(key),str) or not item[key].strip() or len(item[key])>80
                       or item[key] not in sentence for key,sentence in
                       [('first_quote',sentences[0]),('last_quote',sentences[-1])])):
                raise ValueError(f'{phase}:language_consistency_blocked:{segment["segment_id"]}')
    return {"phase": phase, "candidate_sha256": fingerprint(candidate),
            "status": "contract_valid" if contract_only else "pass", "audit": audit,
            **({'scope':'narration'} if narration_only else {})}


def require_narrative_audit(audit: dict, candidate: dict, approved: dict, *, contract_only=False) -> None:
    route = approved['route']
    if any(candidate['narrative_contract'].get(key) != route[key]
           for key in ('central_question', 'throughline', 'ending_answer')):
        raise ValueError('approved_narrative_contract_changed')
    checks = audit.get('evidence_checks', [])
    by_name = {row['name']: row for row in checks}
    segments = {row['segment_id']: row['narration'] for row in candidate['segments']}
    for name in ('mainline_relevance', 'abstraction_level', 'cognitive_continuity'):
        row = by_name.get(name, {})
        if row.get('status') not in {'ok', 'block', 'missing'} or not str(row.get('evidence') or '').strip():
            raise ValueError('narrative_audit_missing:' + name)
        if row['status'] != 'ok':
            findings = row.get('findings', [])
            if not findings or any(not isinstance(f, dict) or f.get('segment_id') not in segments
                    or not isinstance(f.get('quote'), str) or not f['quote'] or f['quote'] not in segments[f['segment_id']]
                    or not str(f.get('reason') or '').strip() or not str(f.get('suggestion') or '').strip()
                    for f in findings):
                raise ValueError('narrative_audit_location_required:' + name)
            if not contract_only:
                raise ValueError('narrative_audit_blocked:' + name)


def require_preproduction(script: dict, plan=None) -> None:
    if script.get('production_quality',{}).get('candidate_of'):
        raise ValueError('stream_candidate_is_not_approved_manuscript')
    quality=script.get('production_quality',{})
    authority=quality.get('human_authority')
    if authority:
        from .humanizer import bind_text
        from .production_control import _load_script_import
        if plan is None or authority.get('decision')!='use_exact_text':
            raise ValueError('human_manuscript_authority_required')
        submitted=_load_script_import(plan,authority['submission'])['script']
        content=script_content(script.get('script_outline',[]),script.get('narrative_contract',{}))
        bind_text(script['full_narration'],[dict(row) for row in script['script_outline']])
        if (script['full_narration']!=submitted['full_narration']
                or content!=script_content(submitted['script_outline'],submitted['narrative_contract'])
                or quality.get('script_sha256')!=fingerprint(content)
                or quality.get('version')!=PRODUCTION_VERSION
                or validate_script(content['segments'],content['narrative_contract'])):
            raise ValueError('human_manuscript_changed:请重新导入用户定稿')
        # This is the user's authoritative text, not a fabricated model audit.
        # Only exact submission/format bindings apply; content has no AI veto.
        return
    if plan is not None and plan.source_bundle.creative_brief:
        from .context_assembly import approved_narrative
        approved = approved_narrative(plan)
        if quality.get('narrative_decision_sha256') != fingerprint(approved):
            raise ValueError('script_narrative_decision_changed')
        require_narrative_audit(quality.get('final_audit', {}).get('audit', {}),
            script_content(script.get('script_outline', []), script.get('narrative_contract', {})), approved)
    if script.get('writing_version') == 3:
        from . import humanizer
        humanizer.bind_text(script['full_narration'], [dict(row) for row in script['script_outline']])
        record = script['production_quality'].get('humanizer', {})
        if plan is None:
            raise ValueError('humanizer_source_plan_required')
        evidence = json.loads((Path(plan.runtime_layout.project_context_dir)/'humanizer-evidence.json').read_text(encoding='utf-8'))
        humanizer.require_receipt(record.get('final',{}), evidence, record['baseline'], script['full_narration'])
        from .ingest import production_brief, load_source_documents
        humanizer.focus_coverage(production_brief(load_source_documents(plan.source_bundle)),
                                 script.get('focus_coverage',[]),script['full_narration'])
    content = script_content(script.get("script_outline", []), script.get("narrative_contract", {}))
    quality = script.get("production_quality", {})
    if quality.get("version") != PRODUCTION_VERSION or quality.get("script_sha256") != fingerprint(content):
        raise ValueError("preproduction_required:rerun_plan")
    if quality.get('policy_sha256') != policy_fingerprint():
        raise ValueError('production_policy_changed:rerun_plan')
    if plan is not None and quality.get('source_sha256') != source_fingerprint(plan):
        raise ValueError('production_source_changed:rerun_plan')
    if validate_script(content["segments"], content["narrative_contract"]):
        raise ValueError("preproduction_contract_invalid:rerun_plan")
    # The first audit applies to the pre-edit baseline. The final audit must
    # cover the exact edited candidate; changed prose invalidates its receipt.
    first = quality.get("mathematical_audit", {})
    if first.get("status") != "pass" or not first.get("candidate_sha256"):
        raise ValueError("mathematical_audit_required:rerun_plan")
    final = quality.get("final_audit", {})
    audited = quality.get('audited_script', content)
    if audited['narrative_contract'] != content['narrative_contract']:
        raise ValueError('audited_narrative_changed')
    from .audio_timeline import narration_identity
    if narration_identity({'script_outline': audited['segments']}) != narration_identity(script):
        raise ValueError('audited_narration_changed')
    require_script_audit(final.get("audit", {}), audited, phase="final_audit",
                         narration_only=script.get('writing_version')==3 and final.get('scope')=='narration')


def require_media_quality(evidence: list[dict]) -> None:
    from .swiss_production import require_swiss_evidence
    for entry in evidence:
        meta = entry.get("metadata", {})
        if meta.get("dispatch_decision") == "skipped_by_plan":
            continue
        require_swiss_evidence({**entry,'worker_role':'html_worker'} if meta.get('swiss_production') else entry)
        visual = meta.get("visual_quality", {})
        supported=(entry.get('worker_role') in {'html_worker','svg_worker','manim_worker'}
                   or meta.get('worker') in {'html','svg','manim'})
        if (supported and meta.get('backend')!='manimgl' and not meta.get('swiss_production')
                and visual.get('layout_gate_version')!=1):
            raise ValueError('layout_revalidation_required:'+str(entry.get('segment_id')))
        if visual.get('layout_gate_version'):
            from .visual_quality import require_layout_quality
            path = Path(visual.get('layout_report_path',''))
            if (not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest()
                    != visual.get('layout_report_sha256')):
                raise ValueError('layout_report_changed')
            require_layout_quality(json.loads(path.read_text(encoding='utf-8')))
        if (not visual.get('samples')
                or visual.get('technical_status') not in (None, 'pass')):
            raise ValueError(f"visual_quality_required:{entry.get('segment_id')}")
        video = next((Path(p) for p in entry.get("artifact_files", []) if p.endswith(".mp4")), None)
        if video is None or visual.get("video_sha256") != hashlib.sha256(video.read_bytes()).hexdigest():
            raise ValueError("visual_quality_version_mismatch")
        for sample in visual["samples"]:
            if hashlib.sha256(Path(sample["path"]).read_bytes()).hexdigest() != sample.get("frame_sha256"):
                raise ValueError("visual_quality_frame_changed")


def require_current_production(plan, session_id: str) -> None:
    """Shared approval/finalize guard; old trial files cannot satisfy v2."""
    from .artifact_store import output_path_for_key
    script = json.loads(output_path_for_key(plan, session_id, f"{plan.project_id}.narration.script").read_text(encoding="utf-8"))
    require_preproduction(script,plan)
    require_audio_timing(plan,script)
    evidence = json.loads(output_path_for_key(plan,session_id,f"{plan.project_id}.review.evidence").read_text(encoding="utf-8"))
    require_media_quality(evidence["render_evidence"])


def require_audio_timing(plan, script: dict, *, allow_historical_spoken: bool = False) -> dict:
    timing_path=Path(plan.runtime_layout.project_context_dir)/'timing_manifest.json'
    if not timing_path.is_file():
        raise RuntimeError('audio_timing_required:rerun_plan')
    timing = json.loads(timing_path.read_text(encoding="utf-8"))
    if timing.get('synthesis_scope') != 'complete_narration':
        raise ValueError('complete_narration_required:legacy_segmented_audio')
    complete = Path(timing.get('complete_audio_path',''))
    if not complete.is_file() or timing.get('complete_audio_sha256') != hashlib.sha256(complete.read_bytes()).hexdigest():
        raise ValueError('complete_narration_waveform_changed')
    from .audio_timeline import narration_identity
    if (timing.get('narration_sha256') != narration_identity(script)
            and timing.get("script_sha256") != fingerprint(script_content(script["script_outline"],script["narrative_contract"]))):
        raise ValueError("audio_script_version_mismatch:rerun_plan")
    import wave
    with wave.open(str(complete), 'rb') as audio:
        if (audio.getnchannels()!=1 or audio.getsampwidth()!=2 or audio.getnframes()<=0
                or len(audio.readframes(audio.getnframes()))!=2*audio.getnframes()):
            raise ValueError('complete_audio_requires_nonempty_mono_pcm16')
    receipt=complete.with_suffix('.receipt.json')
    if receipt.is_file():
        record=json.loads(receipt.read_text(encoding='utf-8'))
        if record.get('wav_sha256') not in (None,timing['complete_audio_sha256']):
            raise ValueError('complete_audio_receipt_changed')
        if record.get('generation_status') not in (None,'complete','completed','eos'):
            raise ValueError('complete_audio_generation_unfinished')
    whole=timing.get('audio_quality',{}).get('complete_take_review',{})
    if whole.get('report_path'):
        report=Path(whole['report_path'])
        if not report.is_file() or hashlib.sha256(report.read_bytes()).hexdigest()!=whole.get('report_sha256'):
            raise ValueError('complete_take_review_evidence_changed')
    reading_path=Path(plan.runtime_layout.project_context_dir)/'spoken-narration.json'
    if (not reading_path.is_file() or hashlib.sha256(reading_path.read_bytes()).hexdigest()!=timing.get('spoken_narration_sha256')):
        raise ValueError('spoken_narration_changed:recheck_audio')
    reading=json.loads(reading_path.read_text(encoding='utf-8'))
    from .prompt_system import spoken_reading_instructions, spoken_reading_input
    from .execution_control import digest
    current=spoken_reading_input(plan,script['script_outline'])
    if (reading.get('manuscript_parser_sha256') is not None
            and reading['manuscript_parser_sha256'] != current['manuscript_parser_sha256']):
        raise ValueError('spoken_narration_parser_changed:recheck_audio')
    chinese=current['speech_policy']['math_language']=='zh-CN'
    # This check precedes *all* historical compatibility. An approved English
    # take can be viewed in history but cannot satisfy a Chinese target.
    if reading.get('speech_policy',{'math_language':'en-US'})!=current['speech_policy']:
        raise ValueError('spoken_narration_policy_changed:math_language:recheck_audio')
    if (chinese or 'context_sha256' in reading) and (
            reading.get('context_sha256')!=digest(current['math_context'])
            or reading.get('reading_policy_version')!=current['reading_policy_version']):
        raise ValueError('spoken_narration_context_changed:recheck_audio')
    if timing.get('speech_policy',reading.get('speech_policy',{'math_language':'en-US'}))!=current['speech_policy']:
        raise ValueError('spoken_narration_policy_changed:recording:recheck_audio')
    if reading.get('instruction_sha256') != digest(list(spoken_reading_instructions())):
        from .production_control import load_control
        historical=load_control(plan).get('legacy_recording',{})
        exact=(historical.get('wav_sha256')==timing['complete_audio_sha256']
               and historical.get('spoken_sha256')==hashlib.sha256(reading_path.read_bytes()).hexdigest()
               and historical.get('text_sha256')==hashlib.sha256(''.join(r['narration'] for r in script['script_outline']).encode()).hexdigest())
        if chinese or not reading.get('instruction_sha256') or not (allow_historical_spoken or exact):
            raise ValueError('spoken_narration_policy_changed:recheck_audio')
    candidate=reading.get('candidate',{})
    source=''.join(row['narration'] for row in script['script_outline'])
    if (reading.get('status')!='pass' or reading.get('source_sha256')!=hashlib.sha256(source.encode()).hexdigest()
            or reading.get('candidate_sha256') not in {fingerprint(candidate),digest(candidate)}
            or reading.get('audit',{}).get('status')!='pass'
            or reading.get('audit',{}).get('candidate_sha256')!=reading.get('candidate_sha256')):
        raise ValueError('spoken_narration_audit_binding_changed')
    if timing.get('prosody_sha256'):
        from .tts import build_prosody_text
        prosody_path = Path(plan.runtime_layout.project_context_dir)/'narration-prosody.json'
        if not prosody_path.is_file() or hashlib.sha256(prosody_path.read_bytes()).hexdigest() != timing['prosody_sha256']:
            raise ValueError('prosody_evidence_changed:recheck_audio')
        prosody = json.loads(prosody_path.read_text(encoding='utf-8'))
        if (prosody.get('status') != 'pass' or prosody.get('source_sha256') != digest(candidate['full_spoken_text'])
                or prosody.get('candidate_sha256') != digest(prosody.get('candidate'))
                or prosody.get('audit', {}).get('status') != 'pass'
                or prosody['audit'].get('candidate_sha256') != prosody['candidate_sha256']):
            raise ValueError('prosody_audit_binding_changed')
        tts_text = build_prosody_text(candidate['full_spoken_text'], prosody['candidate']['groups'], prosody['protected_spans'])
        if (prosody.get('tts_text') != tts_text or hashlib.sha256(tts_text.encode()).hexdigest() != timing.get('tts_text_sha256')
                or prosody.get('tts_text_sha256') != timing.get('tts_text_sha256')):
            raise ValueError('prosody_tts_text_changed')
    # Acoustic/ASR suspects are advisory. Human listening approves the whole
    # recording. Alignment has its own version and delivery gate.
    return timing
