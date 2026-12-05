"""Immutable project versions and independent text/audio/shot identities."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import wave

from .execution_control import digest
from .artifact_store import (
    read_project_output as _read,
    write_project_output as _write,
    write_json as _write_json,
)


def source_bindings(plan) -> dict:
    paths = plan.source_bundle.source_paths()
    return {str(p): hashlib.sha256(Path(p).read_bytes()).hexdigest() for p in paths}


def visual_bindings() -> dict:
    from .swiss_production import SKILL
    root=Path(__file__).resolve().parents[2]
    paths=[root/'configs/visual-style.json',*[p for p in SKILL.rglob('*') if p.is_file()]]
    paths += [root/'resources/skills/manim'/name for name in (
        'components.py', 'SOURCE.json')]
    return {str(p):hashlib.sha256(p.read_bytes()).hexdigest() for p in paths}



def version(plan, kind, payload):
    identity = digest(payload)
    path = Path(plan.runtime_layout.project_context_dir) / 'versions' / kind / (identity + '.json')
    if path.exists():
        if json.loads(path.read_text(encoding='utf-8')) != payload:
            raise ValueError('immutable_version_changed:' + kind)
    else:
        _write_json(path, payload)
    return {'version': identity, 'path': str(path),
            'sha256': hashlib.sha256(path.read_bytes()).hexdigest()}


def read_version(reference):
    path = Path(reference['path'])
    if hashlib.sha256(path.read_bytes()).hexdigest() != reference['sha256']:
        raise ValueError('immutable_version_changed:' + str(path))
    return json.loads(path.read_text(encoding='utf-8'))


def spoken_record(plan, *, include_pending=False):
    root=Path(plan.runtime_layout.project_context_dir)
    pointer=root/'spoken-reading-pending.json'
    if include_pending and pointer.is_file():
        reference=json.loads(pointer.read_text(encoding='utf-8'))
        path=Path(reference['path']).resolve()
        if not path.is_relative_to(Path(plan.runtime_layout.session_context_root).resolve()):
            raise ValueError('spoken_candidate_outside_session')
        return read_version(reference)
    path=root/'spoken-narration.json'
    return json.loads(path.read_text(encoding='utf-8')) if path.is_file() else {}


def script_formula_catalog(plan, script=None) -> list[dict]:
    """Reference source formulas and exact written formulas without editing facts."""
    from .manuscript import math_spans
    script = _read(plan, 'narration.script') if script is None else script
    text = script.get('full_narration') or ''.join(r['narration'] for r in script.get('script_outline', []))
    items = [{**item, 'id': item.get('id', 'formula-'+digest(item)[:16])}
             for item in _read(plan, 'formula.catalog').get('items', [])]
    by_formula = {item['formula']: item for item in items}
    for span in math_spans(text, strict=True):
        formula = span['formula'].strip()
        if formula not in by_formula:
            item = {'id': 'manuscript-formula-'+digest(formula)[:16], 'formula': formula,
                    'source': 'approved_manuscript', 'manuscript_spans': []}
            items.append(item)
            by_formula[formula] = item
        by_formula[formula].setdefault('manuscript_spans', []).append(
            {key: span[key] for key in ('start_char', 'end_char', 'written', 'display')})
    return items


def shot_view(plan, shots, *, require_complete=False):
    """Validate independent shots and derive the legacy worker input view.

    The view owns no prose. Text and audio are read through half-open ranges.
    Renderers keep their existing input protocol while the graph owns progress.
    """
    from .models import ShotSpec
    from .audio_timeline import measured_markers, measured_audio_words, validate_timeline
    import re
    script = _read(plan, 'narration.script')
    text = script.get('full_narration') or ''.join(r['narration'] for r in script['script_outline'])
    if require_complete:
        # Independent shots can use verified ASR word boundaries even when an
        # exact paragraph split is unavailable. Subtitle coverage stays separate.
        words = measured_audio_words(plan)
        timeline = validate_timeline(plan, script, require_confirmed=False, allow_partial=bool(words))
    timing = json.loads((Path(plan.runtime_layout.project_context_dir)/'timing_manifest.json').read_text(encoding='utf-8'))
    with wave.open(timing['complete_audio_path'], 'rb') as audio:
        count, rate = audio.getnframes(), audio.getframerate()
    from .streaming_audio import ready_candidates
    stream_records = ready_candidates(plan)
    markers = measured_markers(plan, script, stream_records=stream_records)
    catalog = {f['id']: f['formula'] for f in script_formula_catalog(plan, script)}
    result, seen, previous, text_end = [], set(), 0, 0
    if not isinstance(shots, list) or not shots:
        raise ValueError('independent_shots_required')
    for row in shots:
        if not isinstance(row,dict):raise ValueError('independent_shot_object_required')
        try:
            shot = ShotSpec(**{k:row[k] for k in ShotSpec.__dataclass_fields__ if k in row})
        except TypeError as exc:
            raise ValueError('independent_shot_required_fields:'+str(exc)) from exc
        shot.validate(text, count)
        if not re.fullmatch(r'[a-zA-Z0-9_-]+', shot.shot_id) or shot.shot_id in seen:
            raise ValueError('duplicate_or_invalid_shot_id')
        seen.add(shot.shot_id)
        if shot.start_sample < previous:
            raise ValueError('shot_audio_ranges_overlap_or_unordered')
        if require_complete and shot.start_sample != previous:
            raise ValueError(f'shot_audio_coverage_gap:{previous}:{shot.start_sample}')
        if shot.start_sample not in markers or shot.end_sample not in markers:
            raise ValueError('shot_measured_audio_marker_required')
        previous = shot.end_sample
        if any(ref not in catalog for ref in shot.formula_refs):
            raise ValueError('unknown_shot_formula_reference')
        if any(a['end_char']>b['start_char'] for a,b in zip(shot.text_spans,shot.text_spans[1:])):
            raise ValueError('shot_text_ranges_overlap_or_unordered')
        if require_complete:
            for span in shot.text_spans:
                if span['start_char'] != text_end:
                    raise ValueError(f'shot_text_coverage_invalid:{text_end}:{span["start_char"]}')
                text_end = span['end_char']
        duration = (shot.end_sample-shot.start_sample)/rate
        if shot.renderer=='html' and duration>45.001:
            raise ValueError('html_shot_duration_over_45:split_at_measured_markers')
        beats = shot.visual_beats or [{'action':shot.title or shot.shot_id,'start_fraction':0,'end_fraction':1}]
        if not isinstance(row.get('worker_instructions',{}),dict):
            raise ValueError('shot_worker_instructions_object_required')
        for index,beat in enumerate(beats):
            if not isinstance(beat.get('action'),str) or not beat['action'].strip():
                raise ValueError('shot_visual_action_required')
            beat.setdefault('on_screen_text',[])
            labels=beat['on_screen_text']
            if not isinstance(labels,list) or any(not isinstance(s,str) for s in labels):
                raise ValueError('shot_screen_text_invalid')
            if len(beats)==1:
                if beat.get('start_fraction',0)!=0 or beat.get('end_fraction',1)!=1:
                    raise ValueError('single_beat_must_cover_measured_shot')
                beat.update(start_fraction=0,end_fraction=1)
            if len(beats)>1:
                start=beat.get('audio_anchor',{}).get('sample')
                stop=(beats[index+1].get('audio_anchor',{}).get('sample') if index+1<len(beats) else shot.end_sample)
                if (type(start) is not int or type(stop) is not int or start not in markers or stop not in markers
                        or not shot.start_sample<=start<stop<=shot.end_sample
                        or (index==0 and start!=shot.start_sample)):
                    raise ValueError('shot_beat_measured_anchor_required')
                beat.update(start_fraction=(start-shot.start_sample)/(shot.end_sample-shot.start_sample),
                            end_fraction=(stop-shot.start_sample)/(shot.end_sample-shot.start_sample))
            if require_complete and duration*(beat['end_fraction']-beat['start_fraction'])>45.001:
                raise ValueError('shot_visual_beat_duration_over_45:split_at_measured_markers:'+shot.shot_id)
        result.append({**row, 'segment_id':shot.shot_id, 'title':shot.title or shot.shot_id,
            'narration':''.join(text[s['start_char']:s['end_char']] for s in shot.text_spans),
            'formulas':[catalog[ref] for ref in shot.formula_refs], 'modality':shot.renderer,
            'goal':row.get('goal',shot.title), 'duration_seconds':duration,'estimated_seconds':duration,
            'visual_beats':beats, 'allowed_cut_times':[0,duration],
            'audio_path':timing['complete_audio_path'], 'timing_source':'measured_master_samples',
            'worker_instructions':row.get('worker_instructions', {}),
            'audio_timeline':{'audio_path':timing['complete_audio_path'],
                'wav_sha256':timing['complete_audio_sha256'], 'duration_seconds':duration,
                'source_start_sample':shot.start_sample,'source_end_sample':shot.end_sample,
                'sample_rate':rate,'sentences':[],'bookmarks':[]}})
    if require_complete and (previous != count or text_end != len(text)):
        raise ValueError(f'shot_full_coverage_required:text={text_end}/{len(text)},audio={previous}/{count}')
    if require_complete:
        require_audio_text_correspondence(plan, script, shots, timeline=timeline, words=words,
                                          stream_records=stream_records)
    return result


def resolve_shots(plan, segment_id=None, shot_id=None):
    """--segment addresses manuscript blocks; --shot addresses a stable shot."""
    board = _read(plan, 'storyboard.master')
    shots = board.get('shots', [])
    if not shots:
        return [segment_id] if segment_id else [s.id for s in plan.segments]
    if shot_id:
        if shot_id not in {s['shot_id'] for s in shots}:
            raise ValueError('unknown_shot')
        return [shot_id]
    if not segment_id:
        return [s['shot_id'] for s in shots]
    script = _read(plan, 'narration.script')
    cursor, block = 0, None
    for row in script['script_outline']:
        end = cursor+len(row['narration'])
        if row['segment_id']==segment_id:
            block=(cursor,end)
        cursor=end
    if block is None:
        # An existing shot id remains an accepted legacy rendering target.
        if segment_id in {s['shot_id'] for s in shots}:
            return [segment_id]
        raise ValueError('unknown_segment')
    return [s['shot_id'] for s in shots if any(r['start_char']<block[1] and r['end_char']>block[0]
                                             for r in s['text_spans'])]


def migrate_shots(plan):
    """Equivalent legacy paragraph scenes become explicit measured shot refs."""
    from .audio_timeline import validate_timeline,build_timeline
    board=_read(plan,'storyboard.master')
    if not board or board.get('shots'):return False
    script=_read(plan,'narration.script')
    timing=json.loads((Path(plan.runtime_layout.project_context_dir)/'timing_manifest.json').read_text(encoding='utf-8'))
    build_timeline(plan,script,timing)
    timeline=validate_timeline(plan,script,require_confirmed=False)
    choices={r['segment_id']:r for r in board.get('media_choices',[])}
    if set(choices)!={r['segment_id'] for r in script['script_outline']}:
        raise ValueError('legacy_shot_route_cannot_be_proved')
    catalog={f['formula']:f.get('id','formula-'+digest(f)[:16]) for f in _read(plan,'formula.catalog').get('items',[])}
    cursor,shots=0,[]
    for row in script['script_outline']:
        sid=row['segment_id'];span=timeline['segments'][sid]
        receipt=Path(span['audio_path']).with_suffix('.receipt.json')
        record=json.loads(receipt.read_text(encoding='utf-8')) if receipt.is_file() else {}
        first=span.get('source_start_sample',record.get('source_start_sample'))
        last=span.get('source_end_sample',record.get('source_end_sample'))
        if type(first) is not int or type(last) is not int:
            raise ValueError('legacy_shot_samples_cannot_be_proved')
        if any(f not in catalog for f in row.get('formulas',[])):
            raise ValueError('legacy_formula_source_cannot_be_proved')
        end=cursor+len(row['narration'])
        shots.append({'shot_id':sid,'text_spans':[{'start_char':cursor,'end_char':end}],
            'start_sample':first,'end_sample':last,'renderer':choices[sid]['renderer'],
            'title':row.get('title',sid),'reason':choices[sid].get('reason','历史等价镜头'),
            'formula_refs':[catalog[f] for f in row.get('formulas',[])],
            # Keep old cue metadata in the rendering projection. The new shot
            # owns only its measured range; no unmeasured cue is invented.
            'worker_instructions':row.get('worker_instructions',{})})
        cursor=end
    shot_view(plan,shots)
    _write(plan,'storyboard.master',{**board,'shots':shots,'legacy_projection':True})
    return True


def capture_versions(plan, state):
    state.setdefault('versions', {})
    transitions = _read(plan, 'visual.transitions')
    if transitions:
        state['versions']['transitions'] = version(plan, 'transitions', transitions)
    script = _read(plan, 'narration.script')
    if script:
        text = script.get('full_narration') or ''.join(r['narration'] for r in script['script_outline'])
        blocks, cursor = [], 0
        for row in script['script_outline']:
            end = cursor + len(row['narration'])
            blocks.append({'id': row['segment_id'], 'start_char': cursor, 'end_char': end})
            cursor = end
        if cursor != len(text):
            raise ValueError('manuscript_span_coverage_invalid')
        state['versions']['script'] = version(plan, 'script', {
            'full_text': text, 'blocks': blocks, 'narrative_contract': script.get('narrative_contract', {}),
            'source_sha256': script.get('production_quality', {}).get('source_sha256'),
            **({'narrative_decision_sha256': script['production_quality']['narrative_decision_sha256']}
               if script.get('production_quality', {}).get('narrative_decision_sha256') else {}),
            'source_references': script.get('source_references', script.get('focus_coverage', []))})
    spoken = Path(plan.runtime_layout.project_context_dir) / 'spoken-narration.json'
    if spoken.is_file() and json.loads(spoken.read_text(encoding='utf-8')).get('status')=='pass':
        state['versions']['spoken'] = version(plan, 'spoken', json.loads(spoken.read_text(encoding='utf-8')))
    timing = Path(plan.runtime_layout.project_context_dir) / 'timing_manifest.json'
    if timing.is_file():
        data = json.loads(timing.read_text(encoding='utf-8'))
        master = Path(data.get('complete_audio_path', ''))
        if data.get('synthesis_scope') == 'complete_narration' and master.is_file():
            sha = hashlib.sha256(master.read_bytes()).hexdigest()
            if sha != data.get('complete_audio_sha256'):
                raise ValueError('complete_narration_waveform_changed')
            with wave.open(str(master), 'rb') as stream:
                samples, rate = stream.getnframes(), stream.getframerate()
            state['versions']['audio'] = version(plan, 'audio', {
                'path': str(master), 'wav_sha256': sha, 'sample_rate': rate, 'sample_count': samples,
                'spoken_narration_sha256': data.get('spoken_narration_sha256'),
                **{key:data[key] for key in ('prosody_sha256', 'tts_text_sha256') if key in data},
                'narration_sha256': data.get('narration_sha256')})
            state['audio_master']=str(master)
            if data.get('alignment_status'):
                state['alignment_status'] = data['alignment_status']
    timeline = Path(plan.runtime_layout.project_context_dir) / 'audio-timeline.json'
    if timeline.is_file():
        state['versions']['alignment'] = version(plan, 'alignment', json.loads(timeline.read_text(encoding='utf-8')))
    board = _read(plan, 'storyboard.master')
    if board.get('shots') and state.get('action') not in {'facts','script','audio'}:
        state['versions']['storyboard'] = version(plan, 'storyboard', {
            'shots': board['shots'], 'visual_rules': visual_bindings()})
    # Keep prior source/media bytes available even when an existing renderer
    # writes its next candidate into a conventional scene path.
    import shutil
    media={}
    completed={t.id for t in plan.execution_tasks if t.status.value=='completed'}
    for entry in _read(plan,'review.evidence').get('render_evidence',[]):
        if entry.get('task_id') not in completed:continue
        files={}
        for name in entry.get('artifact_files',[]):
            source=Path(name)
            if source.name in {'card-wall-index.html','swiss-index.html'}:continue
            if not source.is_file():continue
            sha=hashlib.sha256(source.read_bytes()).hexdigest()
            archive=Path(plan.runtime_layout.output_dir)/'versions/media'/sha/source.name
            archive.parent.mkdir(parents=True,exist_ok=True)
            if not archive.exists():shutil.copyfile(source,archive)
            if hashlib.sha256(archive.read_bytes()).hexdigest()!=sha:
                raise ValueError('immutable_media_version_changed')
            files[name]={'path':str(archive),'sha256':sha}
        if files:
            media[entry['segment_id']]=version(plan,'media',{'shot_id':entry['segment_id'],'files':files,
                                                          'evidence':entry.get('metadata',{})})
    if media:state['media_versions']=media
    for kind,values in [('preview',state.get('preview',{})),('delivery',state.get('delivery',{}))]:
        files={}
        for key,name in values.items():
            if not isinstance(name,str) or key not in {'video','subtitles','final_video','subtitle_file','asset_manifest'}:
                continue
            source=Path(name)
            if not source.is_file():continue
            sha=hashlib.sha256(source.read_bytes()).hexdigest()
            archive=Path(plan.runtime_layout.output_dir)/'versions'/kind/sha/source.name
            archive.parent.mkdir(parents=True,exist_ok=True)
            if not archive.exists():shutil.copyfile(source,archive)
            if hashlib.sha256(archive.read_bytes()).hexdigest()!=sha:raise ValueError('immutable_delivery_changed')
            files[key]={'path':str(archive),'sha256':sha}
        if files:state['versions'][kind]=version(plan,kind,files)


def checkpoint_identity(plan, checkpoint, state, targets=None):
    """Audio listening is independent of alignment and all visual fields."""
    if checkpoint == 'narrative':
        from .production_quality import source_fingerprint
        return digest({'inputs': source_fingerprint(plan), 'options': _read(plan, 'narrative.options')})
    script = _read(plan, 'narration.script')
    text = script.get('full_narration') or ''.join(r['narration'] for r in script.get('script_outline', []))
    identity = {'sources': source_bindings(plan), 'facts': [_read(plan, k) for k in
                ('research.summary', 'glossary', 'formula.catalog')], 'text': text,
                'narrative_contract': script.get('narrative_contract'),
                'audits': {k: script.get('production_quality', {}).get(k)
                           for k in ('source_sha256', 'policy_sha256', 'mathematical_audit', 'final_audit', 'human_authority')
                           if k!='human_authority' or script.get('production_quality',{}).get(k)}}
    if script.get('production_quality', {}).get('narrative_decision_sha256'):
        identity['narrative_decision_sha256'] = script['production_quality']['narrative_decision_sha256']
    if checkpoint == 'facts':
        identity = {'sources': source_bindings(plan), 'facts': [_read(plan, k) for k in
                    ('research.summary', 'glossary', 'formula.catalog')]}
    if checkpoint in {'audio', 'storyboard', 'batch', 'final'}:
        if checkpoint=='audio':
            # Listening approves this exact text/recording/reading version;
            # reissuing a mathematical audit is not a new waveform.
            identity={'text':text}
        from .prompt_system import spoken_reading_input
        current=spoken_reading_input(plan,script.get('script_outline',[]))
        identity['speech_policy']=current['speech_policy']
        identity['reading_policy_version']=current['reading_policy_version']
        identity['manuscript_parser_sha256']=current['manuscript_parser_sha256']
        identity['math_context_sha256']=digest(current['math_context'])
        audio = state.get('versions', {}).get('audio')
        identity['audio'] = read_version(audio) if audio else None
        root=Path(plan.runtime_layout.project_context_dir)
        timing_path=root/'timing_manifest.json'
        timing=json.loads(timing_path.read_text(encoding='utf-8')) if timing_path.is_file() else {}
        identity['recording']={key:timing.get(key) for key in ('synthesis_scope','complete_audio_path',
            'complete_audio_sha256','narration_sha256','spoken_narration_sha256')}
        identity['recording'].update({key:timing[key] for key in ('prosody_sha256', 'tts_text_sha256') if key in timing})
        reading=root/'spoken-narration.json'
        identity['spoken_narration_sha256']=hashlib.sha256(reading.read_bytes()).hexdigest() if reading.is_file() else None
        if timing.get('complete_audio_path'):
            path=Path(timing['complete_audio_path'])
            identity['recording']['actual_sha256']=hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
        if audio and hashlib.sha256(Path(identity['audio']['path']).read_bytes()).hexdigest() != identity['audio']['wav_sha256']:
            raise ValueError('complete_narration_waveform_changed')
    if checkpoint in {'storyboard', 'batch', 'final'}:
        board = _read(plan, 'storyboard.master')
        # Each batch approval covers only its own shots; another shot's repair
        # cannot revoke it. Storyboard approval covers the immutable shot plan.
        identity['board'] = ({**board, 'shots': [s for s in board['shots'] if s['shot_id'] in targets],
                              'script_outline': [s for s in board.get('script_outline', []) if s['segment_id'] in targets],
                              'media_choices': [s for s in board.get('media_choices', []) if s['segment_id'] in targets],
                              'swiss_shots': [s for s in board.get('swiss_shots', []) if s['segment_id'] in targets]}
                            if checkpoint == 'batch' and targets and board.get('shots') else board)
        identity['rules'] = visual_bindings()
    if checkpoint in {'batch', 'final'} or (checkpoint == 'storyboard' and targets):
        entries = _read(plan, 'review.evidence').get('render_evidence', [])
        identity['media'] = {p: hashlib.sha256(Path(p).read_bytes()).hexdigest()
            for e in entries if targets is None or e.get('segment_id') in targets
            for p in e.get('artifact_files', []) if Path(p).is_file()
            and Path(p).name not in {'card-wall-index.html', 'swiss-index.html'}}
    if checkpoint == 'final':
        from .artifact_store import review_input_bindings
        identity['review'] = review_input_bindings(plan, state.get('session_id', 'manual-session'))
    return digest(identity)


def legacy_checkpoint_identity(plan, checkpoint: str, targets: list[str] | None = None, control: dict | None = None) -> str:
    from .audio_timeline import narration_identity, timeline_path
    facts = {key: _read(plan, key) for key in ('research.summary', 'glossary', 'formula.catalog')}
    value: dict[str, Any] = {'sources': source_bindings(plan), 'facts': facts}
    if checkpoint != 'facts':
        script = _read(plan, 'narration.script')
        value['text'] = narration_identity(script)
        value['narrative_contract'] = script['narrative_contract']
        quality = script.get('production_quality', {})
        value['audits'] = {k:quality.get(k) for k in ('source_sha256','policy_sha256','mathematical_audit','final_audit','human_authority')
                           if k!='human_authority' or quality.get(k)}
    if checkpoint in {'audio', 'storyboard', 'batch', 'final'}:
        reading=Path(plan.runtime_layout.project_context_dir)/'spoken-narration.json'
        value['spoken_narration_sha256']=hashlib.sha256(reading.read_bytes()).hexdigest() if reading.is_file() else None
        path = timeline_path(plan)
        value['timeline'] = json.loads(path.read_text(encoding='utf-8')) if path.exists() else None
        if value['timeline']:
            value['waves'] = {sid: hashlib.sha256(Path(span['audio_path']).read_bytes()).hexdigest()
                              for sid, span in value['timeline']['segments'].items()}
        master=control.get('audio_master')
        if master:
            value['audio_master'] = hashlib.sha256(Path(master).read_bytes()).hexdigest()
    if checkpoint in {'storyboard', 'batch', 'final'}:
        value['storyboard'] = _read(plan, 'storyboard.master')
        value['visual_rules']=visual_bindings()
    if checkpoint in {'batch', 'final'} or (checkpoint=='storyboard' and targets):
        evidence = _read(plan, 'review.evidence').get('render_evidence', [])
        selected = [e for e in evidence if targets is None or e.get('segment_id') in targets]
        value['media'] = {p: hashlib.sha256(Path(p).read_bytes()).hexdigest()
                          for e in selected for p in e.get('artifact_files', [])
                          if Path(p).is_file() and Path(p).name not in {'card-wall-index.html','swiss-index.html'}}
    if checkpoint == 'final':
        from .artifact_store import review_input_bindings
        value['review'] = review_input_bindings(plan, control.get('session_id', 'manual-session'))
    return digest(value)


def require_audio_text_correspondence(plan, script, shots, *, timeline, words, stream_records=None):
    """Require content evidence in each shot, independently of listening approval.

    ASR spelling differences remain tolerable; a long unrecognized passage is
    missing alignment evidence, not a verdict that the speaker mispronounced it.
    Confirmed sentence times can supply that evidence without changing the WAV.
    """
    import unicodedata
    from difflib import SequenceMatcher

    text = script.get('full_narration') or ''.join(r['narration'] for r in script['script_outline'])
    candidate = spoken_record(plan).get('candidate', {})
    # Keep exact written origins for expanded formula/English readings. Never
    # interpolate a written character's location inside a spoken replacement.
    spoken, origins, cursor = '', [], 0
    for item in candidate.get('replacements', []):
        a, b = item['start_char'], item['end_char']
        if not cursor <= a < b <= len(text) or text[a:b] != item['written']:
            raise ValueError('spoken_reading_replacement_mismatch')
        spoken += text[cursor:a] + item['spoken']
        origins.extend((i, i + 1) for i in range(cursor, a))
        origins.extend([(a, b)] * len(item['spoken']))
        cursor = b
    spoken += text[cursor:]
    origins.extend((i, i + 1) for i in range(cursor, len(text)))
    if candidate.get('full_spoken_text', spoken) != spoken:
        raise ValueError('spoken_reading_text_mismatch')
    def key(value):
        return ''.join(c for c in unicodedata.normalize('NFKC', value).casefold() if c.isalnum())
    # ASR renders spoken percentages and dimensions as digits. Compare whole
    # values atomically, so 93% matches ninety-three percent but never ninety-four.
    # These units only establish content correspondence, not new timestamps.
    import re
    small='zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen'.split()
    tens='twenty thirty forty fifty sixty seventy eighty ninety'.split()
    names=small+[tens[n//10-2]+(' '+small[n%10] if n%10 else '') for n in range(20,100)]+['one hundred']
    values={key(name):n for n,name in enumerate(names)}
    number_pattern='|'.join(re.escape(name).replace(r'\ ',r'[\s-]+') for name in sorted(names,key=len,reverse=True))
    integer=r'(?:\d{1,3}|'+number_pattern+r')'
    expression=re.compile(
        r'(?<![A-Za-z0-9_.])(?P<sign>(?:minus|negative|plus|positive)[\s-]+|[+−-]\s*)?'
        r'(?P<percent>'+integer+r')(?:\s*%|[\s-]+percent\b)'
        r'|(?<![A-Za-z0-9_.+−-])(?P<rows>'+integer+r')'
        r'(?:\s*[x×]\s*|\s+by\s+)(?P<columns>'+integer+r')(?![A-Za-z0-9_]|\.\d)')

    def number_value(value):
        number=int(value) if value.isdecimal() else values.get(key(value))
        return number if number is not None and 0<=number<=100 else None

    def comparison_units(raw):
        raw=''.join(unicodedata.normalize('NFKC',char).casefold() for char in raw)
        units, spans, cursor, position=[],[],0,0
        def literal(value):
            nonlocal position
            for char in value:
                for normalized in key(char):
                    units.append(normalized)
                    spans.append((position,position+1))
                    position+=1
        for match in expression.finditer(raw):
            if match.group('percent') is not None:
                number=number_value(match.group('percent'))
                if number is None:
                    continue
                sign=match.group('sign') or ''
                sign=-1 if sign.startswith(('-', '−', 'minus', 'negative')) else 1
                unit=('percent',sign,number)
            else:
                rows,columns=(number_value(match.group(name)) for name in ('rows','columns'))
                if rows is None or columns is None:
                    continue
                unit=('dimensions',rows,columns)
            literal(raw[cursor:match.start()])
            end=position+sum(len(key(char)) for char in match.group())
            units.append(unit)
            spans.append((position,end))
            position=end
            cursor=match.end()
        literal(raw[cursor:])
        return units,spans
    timing = json.loads((Path(plan.runtime_layout.project_context_dir) / 'timing_manifest.json').read_text(encoding='utf-8'))
    master = Path(timing['complete_audio_path'])
    with wave.open(str(master), 'rb') as audio:
        rate = audio.getframerate()
    # Caller validates provider character times through measured_markers. They
    # are a fallback when ASR is unavailable, never a way to hide an ASR gap.
    receipt = master.with_suffix('.receipt.json')
    alignment = (json.loads(receipt.read_text(encoding='utf-8')).get('alignment')
                 if not words and receipt.is_file() else None)
    confirmed, offset = [], 0
    stream_shots = {}
    if not (getattr(plan,'production_context',None) or {}).get('stream_candidate') and timing.get('stream_recording'):
        from .streaming_audio import ready_candidates
        records = ready_candidates(plan) if stream_records is None else stream_records
        for record in records:
            for shot in record['board']['shots']:
                stream_shots[shot['shot_id']] = (shot, record['words'])
    for block in script['script_outline']:
        span = timeline['segments'].get(block['segment_id'], {})
        position = offset
        if span.get('confirmed'):
            origin = span['source_start_sample']
            for sentence in span['sentences']:
                end = position + len(sentence['text'])
                confirmed.append((position, end,
                    origin + round(sentence['start_seconds'] * rate),
                    origin + round(sentence['end_seconds'] * rate)))
                position = end
        offset += len(block['narration'])
    for shot in shots:
        first, last = shot['start_sample'], shot['end_sample']
        # Full-shot validation has already required contiguous written spans;
        # adjacent spans within one shot may split an expression's spelling.
        text_first, text_last = shot['text_spans'][0]['start_char'], shot['text_spans'][-1]['end_char']
        selected = [(index, a, b) for index, (a, b) in enumerate(origins)
                    if text_first <= a and b <= text_last]
        # A cut through a converted expression has no exact spoken boundary.
        if any(a < text_last and b > text_first and not text_first <= a < b <= text_last
               for a, b in origins):
            raise ValueError('shot_spoken_replacement_boundary_required:' + shot['shot_id'])
        expected, evidence = '', []
        for index, a, b in selected:
            value = key(spoken[index])
            expected += value
            evidence.extend([(index, a, b)] * len(value))
        if not expected:
            continue
        expected_units,expected_spans=comparison_units(''.join(spoken[index] for index,_,_ in selected))
        measured = stream_shots.get(shot['shot_id'])
        # Frozen window words measure the same final PCM for this exact shot;
        # complete-take ASR and subtitle measurements retain their own source.
        local_words = measured[1] if measured and all(shot.get(k)==measured[0].get(k)
            for k in ('start_sample','end_sample','text_spans')) else words
        actual_units,_=comparison_units(' '.join(w['text'] for w in local_words
                         if first <= w['start_sample'] < w['end_sample'] <= last))
        matched = set()
        for match in SequenceMatcher(None, expected_units, actual_units, autojunk=False).get_matching_blocks():
            for start,end in expected_spans[match.a:match.a+match.size]:
                matched.update(range(start,end))
        for i, (index, a, b) in enumerate(evidence):
            if any(c <= a and b <= d and first <= start < end <= last for c, d, start, end in confirmed):
                matched.add(i)
            if (alignment and first <= round(alignment['character_start_times_seconds'][index] * rate)
                    <= round(alignment['character_end_times_seconds'][index] * rate) <= last):
                matched.add(i)
        missing, run = [], []
        for i in range(len(expected)):
            if i not in matched:
                run.append(i)
            elif run:
                missing.append(run); run = []
        if run:
            missing.append(run)
        # Short homophone substitutions are ASR observations. Long unsupported
        # passages, including silent/gibberish tails, cannot be declared aligned.
        if len(matched) / len(expected) < .5 or any(len(gap) >= 12 for gap in missing):
            gap = max(missing, key=len)
            failure = ValueError('shot_audio_text_correspondence_required:' + shot['shot_id'])
            failure.audio_diagnostic = {'shot_id': shot['shot_id'], 'start_sample': first, 'end_sample': last,
                'unmatched_spoken_text': expected[gap[0]:gap[-1] + 1],
                'matched_units': len(matched), 'expected_units': len(expected),
                'detail': '缺少当前正文与所选音频的对应证据；请核对录音或补入已确认的实测句级时间，不会按字数估时或自动重录。'}
            raise failure
