"""Immutable project versions and independent text/audio/shot identities."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import wave

from .execution_control import digest
from .runtime_store import _write_json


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


def shot_view(plan, shots, *, require_complete=False):
    """Validate independent shots and derive the legacy worker input view.

    The view owns no prose. Text and audio are read through half-open ranges.
    Renderers keep their existing input protocol while the graph owns progress.
    """
    from .models import ShotSpec
    from .production_control import _read
    from .audio_timeline import measured_markers, validate_timeline
    import re
    script = _read(plan, 'narration.script')
    text = script.get('full_narration') or ''.join(r['narration'] for r in script['script_outline'])
    if require_complete:
        validate_timeline(plan, script, require_confirmed=False)
    timing = json.loads((Path(plan.runtime_layout.project_context_dir)/'timing_manifest.json').read_text(encoding='utf-8'))
    with wave.open(timing['complete_audio_path'], 'rb') as audio:
        count, rate = audio.getnframes(), audio.getframerate()
    markers = measured_markers(plan, script)
    formulas = _read(plan, 'formula.catalog').get('items', [])
    catalog = {f.get('id', 'formula-'+digest(f)[:16]):f['formula'] for f in formulas}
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
            from .production_quality import text_units,MAX_SCREEN_UNITS,MAX_LABEL_UNITS
            labels=beat['on_screen_text']
            if (not isinstance(labels,list) or any(not isinstance(s,str) for s in labels)
                    or len(labels)>4 or sum(map(text_units,labels))>MAX_SCREEN_UNITS
                    or any(text_units(s)>MAX_LABEL_UNITS for s in labels)):
                raise ValueError('shot_screen_text_budget_invalid')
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
    return result


def resolve_shots(plan, segment_id=None, shot_id=None):
    """--segment addresses manuscript blocks; --shot addresses a stable shot."""
    from .production_control import _read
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
    from .production_control import _read,_write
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
    from .production_control import _read
    state.setdefault('versions', {})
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
                'narration_sha256': data.get('narration_sha256')})
            state['audio_master']=str(master)
            if data.get('alignment_status'):
                state['alignment_status'] = data['alignment_status']
    timeline = Path(plan.runtime_layout.project_context_dir) / 'audio-timeline.json'
    if timeline.is_file():
        state['versions']['alignment'] = version(plan, 'alignment', json.loads(timeline.read_text(encoding='utf-8')))
    board = _read(plan, 'storyboard.master')
    if board.get('shots') and state.get('action') not in {'facts','script','audio'}:
        from .production_control import _visual_bindings
        state['versions']['storyboard'] = version(plan, 'storyboard', {
            'shots': board['shots'], 'visual_rules': _visual_bindings()})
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
    from .production_control import _read, _sources, _visual_bindings
    script = _read(plan, 'narration.script')
    text = script.get('full_narration') or ''.join(r['narration'] for r in script.get('script_outline', []))
    identity = {'sources': _sources(plan), 'facts': [_read(plan, k) for k in
                ('research.summary', 'glossary', 'formula.catalog')], 'text': text,
                'narrative_contract': script.get('narrative_contract'),
                'audits': {k: script.get('production_quality', {}).get(k)
                           for k in ('source_sha256', 'policy_sha256', 'mathematical_audit', 'final_audit')}}
    if checkpoint == 'facts':
        identity = {'sources': _sources(plan), 'facts': [_read(plan, k) for k in
                    ('research.summary', 'glossary', 'formula.catalog')]}
    if checkpoint in {'audio', 'storyboard', 'batch', 'final'}:
        if checkpoint=='audio':
            # Listening approves this exact text/recording/reading version;
            # reissuing a mathematical audit is not a new waveform.
            identity={'text':text}
        audio = state.get('versions', {}).get('audio')
        identity['audio'] = read_version(audio) if audio else None
        root=Path(plan.runtime_layout.project_context_dir)
        timing_path=root/'timing_manifest.json'
        timing=json.loads(timing_path.read_text(encoding='utf-8')) if timing_path.is_file() else {}
        identity['recording']={key:timing.get(key) for key in ('synthesis_scope','complete_audio_path',
            'complete_audio_sha256','narration_sha256','spoken_narration_sha256')}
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
        identity['rules'] = _visual_bindings()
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
    from .production_control import _read, _sources, _visual_bindings
    from .audio_timeline import narration_identity, timeline_path
    facts = {key: _read(plan, key) for key in ('research.summary', 'glossary', 'formula.catalog')}
    value: dict[str, Any] = {'sources': _sources(plan), 'facts': facts}
    if checkpoint != 'facts':
        script = _read(plan, 'narration.script')
        value['text'] = narration_identity(script)
        value['narrative_contract'] = script['narrative_contract']
        quality = script.get('production_quality', {})
        value['audits'] = {k:quality.get(k) for k in ('source_sha256','policy_sha256','mathematical_audit','final_audit')}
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
        value['visual_rules']=_visual_bindings()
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



def migrate_approvals(plan, state):
    """Verify old scope bindings before referencing their exact decisions.

    Original records are retained, including failed or obsolete approvals.
    Imported decisions point to the old record; no new human approval is made.
    """
    from .production_control import _read, checkpoint_binding, _media_valid
    from .models import PipelineStage, TaskStatus
    from .production_quality import require_preproduction, require_audio_timing
    from copy import deepcopy
    originals=deepcopy(state.get('approvals',[]))
    # The old passed reading remains an explicit historical version, even
    # when a skill now describes a different workflow. This never creates a
    # listening approval and never applies to changed text or a new take.
    try:
        timing=require_audio_timing(plan,_read(plan,'narration.script'),allow_historical_spoken=True)
    except (ValueError,RuntimeError,OSError,KeyError):
        pass
    else:
        reading=Path(plan.runtime_layout.project_context_dir)/'spoken-narration.json'
        state['legacy_recording']={'wav_sha256':timing['complete_audio_sha256'],
            'spoken_sha256':hashlib.sha256(reading.read_bytes()).hexdigest(),
            'text_sha256':hashlib.sha256(''.join(r['narration'] for r in _read(plan,'narration.script')['script_outline']).encode()).hexdigest()}
    state['legacy_approvals']=[*state.get('legacy_approvals',[]),*originals]
    valid=[]
    for record in originals:
        checkpoint=record.get('checkpoint')
        try:
            targets=None if checkpoint=='storyboard' else record.get('targets') or None
            if record.get('binding')!=legacy_checkpoint_identity(plan,checkpoint,targets,state):
                continue
            if checkpoint=='script':
                require_preproduction(_read(plan,'narration.script'),plan)
            if checkpoint=='audio':
                require_audio_timing(plan,_read(plan,'narration.script'))
                if not all(record.get('listening_checks',{}).get(k) is True for k in
                           ('pronunciation','sentence_flow','voice_consistency','prosody')):
                    continue
            if checkpoint in {'storyboard','batch','final'}:
                require_preproduction(_read(plan,'narration.script'),plan)
                require_audio_timing(plan,_read(plan,'narration.script'))
            samples=record.get('sample_bindings',{})
            if any(value!=legacy_checkpoint_identity(plan,'batch',[sid],state) for sid,value in samples.items()
                   if sid not in record.get('revoked_samples',[])):
                continue
            valid.append({**record,'binding':checkpoint_binding(plan,checkpoint,targets,state),
                          'legacy_binding':record['binding'],'migrated':True})
        except (ValueError,RuntimeError,OSError,KeyError):
            continue
    try:
        pending_verified=(state.get('status')=='waiting_for_human' and state.get('binding')==
            legacy_checkpoint_identity(plan,state.get('checkpoint'),state.get('targets') or None,state))
    except (ValueError,RuntimeError,OSError,KeyError):
        pending_verified=False
    converted=False
    if state.get('versions',{}).get('audio'):
        try:
            converted=migrate_shots(plan)
        except (ValueError,RuntimeError,OSError,KeyError) as exc:
            if state.get('action') not in {'facts','script','audio'}:
                valid=[a for a in valid if a['checkpoint'] in {'facts','script','audio'}]
                state.update(status='ready',action='storyboard',samples_verified=False)
                state.setdefault('warnings',[]).append('历史分镜需重新审核：'+str(exc))
    if converted:
        capture_versions(plan,state)
        for record in valid:
            targets=None if record['checkpoint']=='storyboard' else record.get('targets') or None
            record['binding']=checkpoint_identity(plan,record['checkpoint'],state,targets)
            if record.get('sample_bindings'):
                record['sample_bindings']={sid:checkpoint_identity(plan,'batch',state,[sid])
                                          for sid in record['sample_bindings']}
        if state.get('checkpoint')=='final' or any(a['checkpoint']=='final' for a in valid):
            valid=[a for a in valid if a['checkpoint']!='final']
            state.update(status='ready',action='final')
    state['approvals']=valid
    for task in plan.execution_tasks:
        from .artifact_store import has_output_key
        if task.stage==PipelineStage.DISPATCH and _media_valid(plan,task.id):
            task.status=TaskStatus.COMPLETED
        if (task.stage==PipelineStage.DISPATCH and not _media_valid(plan,task.id)
                or task.status==TaskStatus.COMPLETED and not all(has_output_key(plan,state.get('session_id','migration'),k)
                                                              for k in task.required_outputs if '.session.' not in k)):
            task.status=TaskStatus.PENDING
    script=_read(plan,'narration.script')
    if state.get('status')=='waiting_for_human':
        checkpoint=state.get('checkpoint')
        try:
            verified=pending_verified
        except (ValueError,OSError,KeyError):
            verified=False
        if verified:
            state['binding']=checkpoint_binding(plan,checkpoint,state.get('targets') or None,state)
        elif checkpoint=='script' and script:
            # Existing prose enters independent re-review. Never regenerate it
            # merely because its earlier approval cannot be proved equivalent.
            state.update(status='ready',action='script',reaudit_script=True)
        else:
            state.update(status='ready',action='script' if script else 'facts',reaudit_script=bool(script))
    approved={a['checkpoint'] for a in valid}
    if state.get('action') not in {'facts','script'} and 'script' not in approved:
        state.update(status='ready',action='script',reaudit_script=bool(script))
    if state.get('action') not in {'facts','script'} and not state.get('versions',{}).get('audio'):
        timing_path=Path(plan.runtime_layout.project_context_dir)/'timing_manifest.json'
        legacy_timing=json.loads(timing_path.read_text(encoding='utf-8')) if timing_path.is_file() else {}
        state.update(status='ready',action='audio',redo_audio=bool(legacy_timing)
                     and legacy_timing.get('synthesis_scope')!='complete_narration')
    if script and (not (Path(plan.runtime_layout.project_context_dir)/'humanizer-evidence.json').is_file()
                   or not all(_read(plan,key) for key in ('research.summary','glossary','formula.catalog'))):
        state.update(status='ready',action='facts',reaudit_script=True,rebuild_facts=True)
    state['migration']={'source_version':2,'model_calls':0,'preserved_approvals':len(originals),
                        'verified_approvals':len(valid),'status':'complete'}
