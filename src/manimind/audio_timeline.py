"""Measured audio spans and explicit human sentence/bookmark corrections."""
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
import wave

from .execution_control import digest
from .runtime_store import _write_json


def narration_identity(script: dict) -> str:
    return digest([(s['segment_id'], s.get('narration', ''), s.get('formulas', []))
                   for s in script['script_outline']])


def timeline_path(plan) -> Path:
    return Path(plan.runtime_layout.project_context_dir) / 'audio-timeline.json'


def split_complete_audio(path: Path, outline: list[dict], *, transcript: dict | None = None,
                         allow_partial: bool = False) -> dict:
    """Slice one take at provider timestamps or exact, measured ASR word boundaries."""
    from .bootstrap import sanitize_identifier
    receipt_path = path.with_suffix('.receipt.json')
    receipt = json.loads(receipt_path.read_text(encoding='utf-8')) if receipt_path.is_file() else {}
    master_sha = hashlib.sha256(path.read_bytes()).hexdigest()
    if receipt and receipt.get('wav_sha256') != master_sha:
        raise ValueError('complete_audio_receipt_changed')
    with wave.open(str(path), 'rb') as audio:
        params = audio.getparams()
        pcm = audio.readframes(params.nframes)
    if params.nchannels != 1 or params.sampwidth != 2 or not params.nframes or len(pcm) != 2*params.nframes:
        raise ValueError('complete_audio_requires_nonempty_mono_pcm16')
    text = ''.join(row.get('spoken_text',row['narration']) for row in outline)
    alignment = receipt.get('alignment')
    offsets = [0]
    for row in outline:
        offsets.append(offsets[-1]+len(row.get('spoken_text',row['narration'])))
    source = 'provider_alignment' if alignment is not None else 'full_take'
    if alignment is not None:
        if not isinstance(alignment,dict):
            raise ValueError('complete_audio_alignment_invalid')
        chars = alignment.get('characters', [])
        starts = alignment.get('character_start_times_seconds', [])
        ends = alignment.get('character_end_times_seconds', [])
        if (not isinstance(chars, list) or not isinstance(starts,list) or not isinstance(ends,list)
                or any(not isinstance(c,str) or len(c)!=1 for c in chars)
                or ''.join(chars) != text or len(starts)!=len(text) or len(ends)!=len(text)):
            raise ValueError('complete_audio_alignment_text_mismatch')
        previous = 0.0
        for start, end in zip(starts, ends):
            if (any(type(t) not in (int,float) or not math.isfinite(t) for t in (start,end))
                    or start < previous-1/params.framerate or end < start
                    or end > params.nframes/params.framerate+1/params.framerate):
                raise ValueError('complete_audio_alignment_invalid')
            previous = end
        cuts = [0] + [round(starts[index]*params.framerate) for index in offsets[1:-1]] + [params.nframes]
    elif transcript is not None and len(outline)>1:
        import unicodedata
        def key(value):
            return ''.join(c for c in unicodedata.normalize('NFKC',value).casefold() if c.isalnum())
        if transcript.get('source')!='asr' or transcript.get('wav_sha256')!=master_sha:
            raise ValueError('complete_audio_asr_binding_mismatch')
        actual, word_starts, previous = '', {}, 0.0
        for word in transcript.get('words',[]):
            a,b = word.get('start_seconds'),word.get('end_seconds')
            if (not isinstance(word.get('text'),str) or not word['text'].strip()
                    or any(type(t) not in (int,float) or not math.isfinite(t) for t in (a,b))
                    or a<previous-1/params.framerate or b<=a or b>params.nframes/params.framerate):
                raise ValueError('complete_audio_asr_time_invalid')
            normalized = key(word['text'])
            if normalized:
                word_starts[len(actual)] = a
                actual += normalized
            previous = b
        expected = key(text)
        cuts, offset = [0], 0
        for row in outline[:-1]:
            offset += len(key(row.get('spoken_text',row['narration'])))
            # Match both sides uniquely. Never interpolate inside an ASR word,
            # use approximate character ratios, or hide a missing boundary.
            left = min(8,offset); right = min(8,len(expected)-offset)
            phrase = expected[offset-left:offset+right]
            found = actual.find(phrase)
            if (not left or not right or found<0 or actual.find(phrase,found+1)>=0
                    or found+left not in word_starts):
                if allow_partial:
                    cuts.append(None)
                    continue
                raise ValueError('complete_audio_asr_boundary_unresolved:'+row['segment_id'])
            cuts.append(round(word_starts[found+left]*params.framerate))
        cuts.append(params.nframes)
        source = 'asr_boundary'
    elif len(outline) == 1:
        cuts = [0, params.nframes]
    elif allow_partial:
        cuts = [0] + [None] * (len(outline)-1) + [params.nframes]
    else:
        failure = RuntimeError('complete_audio_alignment_required:' + str(path))
        failure.audio_diagnostic = {'audio_path':str(path),'scope':'complete_narration',
            'detail':'完整音轨已保存；后端未返回与整稿一致的实测时间戳，不能按字数切分或重新逐段配音。'}
        raise failure
    known = [c for c in cuts if c is not None]
    if any(a>=b for a,b in zip(known,known[1:])):
        raise ValueError('complete_audio_alignment_empty_segment')
    destination = path.parent/'aligned'/digest([master_sha,alignment,transcript if source=='asr_boundary' else None])
    destination.mkdir(parents=True, exist_ok=True)
    result = {}
    for index, row in enumerate(outline):
        first, last = cuts[index:index+2]
        if first is None or last is None:
            continue
        target = destination/(sanitize_identifier(row['segment_id'])+'.wav')
        data = pcm[first*2:last*2]
        if target.exists():
            with wave.open(str(target),'rb') as current:
                if current.getparams() != params._replace(nframes=last-first) or current.readframes(last-first)!=data:
                    raise ValueError('complete_audio_slice_changed')
        else:
            with wave.open(str(target),'wb') as current:
                current.setparams(params._replace(nframes=last-first)); current.writeframes(data)
        # One measured paragraph range does not claim word/sentence alignment.
        record = {**receipt,'synthesis_scope':'aligned_complete_narration','complete_audio_path':str(path),
            'complete_audio_sha256':master_sha,'source_start_sample':first,'source_end_sample':last,
            'wav_sha256':hashlib.sha256(target.read_bytes()).hexdigest(),
            'chunks':[{'text':row['narration'],'sample_count':last-first,
                'duration_seconds':(last-first)/params.framerate,'sample_rate':params.framerate,
                'source':source}],
            'alignment_source':source,
            **({'asr_sha256':digest(transcript)} if source=='asr_boundary' else {}),
            'writer':'complete audio alignment','consumers':['timeline','reviewer','finalize'],
            'lifecycle':'sample slice of this complete take',
            'invalidation':'complete WAV, approved narration or provider timestamps change'}
        record.pop('alignment',None)
        _write_json(target.with_suffix('.receipt.json'),record)
        result[row['segment_id']] = {'audio_path':str(target),'duration_seconds':(last-first)/params.framerate,
                                    'start_sample':first, 'end_sample':last}
    return result


def build_timeline(plan, script: dict, timing: dict) -> dict:
    previous = timeline_path(plan)
    spans = {}
    for row in script['script_outline']:
        sid = row['segment_id']
        if sid not in timing['segments']:
            continue
        measured = timing['segments'][sid]
        path = Path(measured['audio_path'])
        wav_sha = hashlib.sha256(path.read_bytes()).hexdigest()
        with wave.open(str(path), 'rb') as audio:
            rate, frames = audio.getframerate(), audio.getnframes()
        receipt_path = path.with_suffix('.receipt.json')
        receipt = json.loads(receipt_path.read_text(encoding='utf-8')) if receipt_path.exists() else {}
        chunks = receipt.get('chunks', [])
        cursor, boundaries = 0, []
        for chunk in chunks:
            size = chunk.get('sample_count', round(chunk['duration_seconds'] * rate))
            boundaries.append({'text': chunk['text'], 'start_sample': cursor,
                               'end_sample': cursor + size, 'source': chunk.get('source','tts_chunk')})
            cursor += size
        if chunks and abs(cursor - frames) > len(chunks):
            raise ValueError(f'tts_chunk_sample_coverage_mismatch:{sid}')
        # Normalized spoken text can differ from the approved written script.
        # Only identical chunk text can be imported as written subtitle spans.
        exact = ''.join(c['text'] for c in boundaries) == row['narration']
        sentences = [{'text': c['text'], 'start_seconds': c['start_sample'] / rate,
                      'end_seconds': min(frames, c['end_sample']) / rate, 'source': c['source']}
                     for c in boundaries] if exact else []
        spans[sid] = {'audio_path': str(path), 'wav_sha256': wav_sha, 'sample_rate': rate,
                      'sample_count': frames, 'duration_seconds': frames / rate,
                      'narration': row['narration'], 'chunks': boundaries, 'sentences': sentences,
                      'bookmarks': [], 'confirmed': False,
                      'source_start_sample': receipt.get('source_start_sample', measured.get('start_sample', 0)),
                      'source_end_sample': receipt.get('source_end_sample', measured.get('end_sample', frames))}
    result = {'version': 2, 'narration_sha256': narration_identity(script), 'segments': spans,
              'complete_audio_sha256':timing.get('complete_audio_sha256'),
              'gaps':[r['segment_id'] for r in script['script_outline'] if r['segment_id'] not in spans]}
    if previous.exists():
        try:
            old = json.loads(previous.read_text(encoding='utf-8'))
        except json.JSONDecodeError:
            old={}  # Explicit realignment can replace a corrupt index.
        for sid, span in spans.items():
            prior = old.get('segments', {}).get(sid, {})
            if (old.get('version',1)<2 and prior.get('wav_sha256')==span['wav_sha256']
                    and prior.get('narration')==span['narration']):
                # Same measured slice: retain the human's local marks and add
                # the absolute source coordinates from its existing receipt.
                prior={**prior,'source_start_sample':span['source_start_sample'],
                       'source_end_sample':span['source_end_sample']}
            if (prior.get('wav_sha256') == span['wav_sha256'] and prior.get('narration') == span['narration']
                    and prior.get('source_start_sample')==span['source_start_sample']
                    and prior.get('source_end_sample')==span['source_end_sample']):
                spans[sid] = prior
    _write_json(previous, result)
    return result


def validate_timeline(plan, script: dict, *, require_confirmed: bool = True, timeline: dict | None = None,
                      allow_partial: bool = False) -> dict:
    if timeline is None:
        timeline = json.loads(timeline_path(plan).read_text(encoding='utf-8'))
    if timeline.get('narration_sha256') != narration_identity(script):
        raise ValueError('timeline_narration_changed')
    expected = {r['segment_id']: r['narration'] for r in script['script_outline'] if r.get('narration')}
    if (not set(timeline.get('segments', {})).issubset(expected) or
            (not allow_partial and set(timeline.get('segments', {})) != set(expected))):
        failure = ValueError('timeline_segment_coverage_mismatch')
        failure.audio_diagnostic = {
            'missing_segments': [{'segment_id':r['segment_id'], 'title':r.get('title') or r['segment_id']}
                for r in script['script_outline'] if r['segment_id'] in expected
                and r['segment_id'] not in timeline.get('segments', {})],
            'unexpected_segments': sorted(set(timeline.get('segments', {}))-set(expected))}
        raise failure
    timing_path=Path(plan.runtime_layout.project_context_dir)/'timing_manifest.json'
    timing=json.loads(timing_path.read_text(encoding='utf-8')) if timing_path.is_file() else {}
    master_count=None
    if timing.get('synthesis_scope')=='audio_prefix_candidate':
        from .streaming_audio import require_candidate
        require_candidate(plan)
    if timing.get('synthesis_scope') in {'complete_narration','audio_prefix_candidate'}:
        path=Path(timing['complete_audio_path'])
        if hashlib.sha256(path.read_bytes()).hexdigest()!=timing['complete_audio_sha256']:
            raise ValueError('complete_narration_waveform_changed')
        with wave.open(str(path),'rb') as audio:
            master_count,master_rate=audio.getnframes(),audio.getframerate()
    intervals={}
    for sid, span in timeline['segments'].items():
        if hashlib.sha256(Path(span['audio_path']).read_bytes()).hexdigest() != span['wav_sha256']:
            raise ValueError(f'timeline_audio_changed:{sid}')
        with wave.open(span['audio_path'],'rb') as audio:
            frames,rate=audio.getnframes(),audio.getframerate()
        if (span.get('sample_count')!=frames or span.get('sample_rate')!=rate
                or type(span.get('duration_seconds')) not in (int,float)
                or abs(span['duration_seconds']-frames/rate)>1/rate):
            raise ValueError('timeline_sample_measurement_changed:'+sid)
        if master_count is not None:
            first,last=span.get('source_start_sample'),span.get('source_end_sample')
            if (type(first) is not int or type(last) is not int or rate!=master_rate
                    or not 0<=first<last<=master_count or last-first!=frames):
                raise ValueError('timeline_invalid_master_range:'+sid)
            with wave.open(str(path),'rb') as source, wave.open(span['audio_path'],'rb') as sliced:
                source.setpos(first)
                if source.readframes(frames)!=sliced.readframes(frames):
                    raise ValueError('timeline_master_slice_mismatch:'+sid)
            intervals[sid]=(first,last)
        if require_confirmed and not span.get('confirmed'):
            raise ValueError(f'timeline_confirmation_required:{sid}')
        sentences, last = span.get('sentences', []), 0.0
        if not require_confirmed and not span.get('confirmed') and not sentences:
            continue
        if not sentences or ''.join(s['text'] for s in sentences) != expected[sid]:
            raise ValueError(f'timeline_written_text_coverage_required:{sid}')
        for sentence in sentences:
            start, end = sentence.get('start_seconds'), sentence.get('end_seconds')
            if (any(isinstance(t, bool) or not isinstance(t, (int, float)) or not math.isfinite(t) for t in (start, end))
                    or start < last - 1e-6 or end <= start or end > span['duration_seconds'] + 1e-6
                    or sentence.get('source') not in {'tts_chunk', 'human', 'provider_alignment', 'full_take', 'asr_boundary'}):
                raise ValueError(f'timeline_invalid_interval:{sid}')
            last = end
        names = set()
        for mark in span.get('bookmarks', []):
            time = mark.get('time_seconds')
            if (not mark.get('name') or mark['name'] in names or isinstance(time, bool)
                    or not isinstance(time, (int, float)) or not math.isfinite(time)
                    or not 0 <= time <= span['duration_seconds'] or mark.get('source') != 'human'):
                raise ValueError(f'timeline_invalid_bookmark:{sid}')
            names.add(mark['name'])
    ordered=[intervals[r['segment_id']] for r in script['script_outline'] if r['segment_id'] in intervals]
    if any(a[1]>b[0] for a,b in zip(ordered,ordered[1:])):
        raise ValueError('timeline_master_ranges_overlap_or_unordered')
    if master_count is not None and not allow_partial and (ordered[0][0]!=0 or ordered[-1][1]!=master_count
            or any(a[1]!=b[0] for a,b in zip(ordered,ordered[1:]))):
        raise ValueError('timeline_master_coverage_incomplete')
    return timeline


def update_timeline(plan, script: dict, segment_id: str, *, sentences: list, bookmarks: list,
                    confirmed: bool) -> dict:
    path = timeline_path(plan)
    timeline = json.loads(path.read_text(encoding='utf-8'))
    if segment_id not in timeline['segments']:
        raise ValueError('unknown_timeline_segment')
    span = timeline['segments'][segment_id]
    span.update(sentences=sentences, bookmarks=bookmarks, confirmed=confirmed)
    # Validate the candidate before replacing the only durable copy.
    validate_timeline(plan, script, require_confirmed=False,timeline=timeline,allow_partial=True)
    _write_json(path,timeline)
    return timeline


def measured_audio_words(plan) -> list[dict]:
    """Read independent ASR anchors bound to this WAV and its saved report."""
    if (getattr(plan,'production_context',None) or {}).get('stream_candidate'):
        from .streaming_audio import candidate_words
        return candidate_words(plan)
    timing = json.loads((Path(plan.runtime_layout.project_context_dir)/'timing_manifest.json').read_text(encoding='utf-8'))
    reference = timing.get('audio_quality',{}).get('complete_take_review',{})
    if not reference.get('report_path'):
        return []
    path = Path(reference['report_path']).resolve()
    if (not path.is_relative_to(Path(plan.runtime_layout.session_context_root).resolve())
            or hashlib.sha256(path.read_bytes()).hexdigest()!=reference.get('report_sha256')):
        raise ValueError('complete_audio_asr_report_changed')
    report = json.loads(path.read_text(encoding='utf-8'))
    transcript = report.get('transcript')
    if transcript is None:
        return []
    master = Path(timing['complete_audio_path'])
    sha = hashlib.sha256(master.read_bytes()).hexdigest()
    if (sha!=timing['complete_audio_sha256'] or report.get('wav_sha256')!=sha
            or transcript.get('wav_sha256')!=sha or transcript.get('source')!='asr'):
        raise ValueError('complete_audio_asr_binding_mismatch')
    with wave.open(str(master),'rb') as audio:
        count,rate = audio.getnframes(),audio.getframerate()
    words = transcript.get('words')
    if not isinstance(words,list) or not words:
        raise ValueError('complete_audio_asr_words_required')
    result,previous = [],0
    for word in words:
        if not isinstance(word,dict):raise ValueError('complete_audio_asr_time_invalid')
        start,end = word.get('start_seconds'),word.get('end_seconds')
        if (not isinstance(word.get('text'),str) or not word['text'].strip()
                or any(type(t) not in (int,float) or not math.isfinite(t) for t in (start,end))
                or start<0 or start<previous-1/rate or end<=start or end>count/rate):
            raise ValueError('complete_audio_asr_time_invalid')
        result.append({'text':word['text'],'start_sample':round(start*rate),'end_sample':round(end*rate)})
        previous=end
    return result


def measured_markers(plan, script: dict, *, stream_records=None) -> set[int]:
    """Master samples from paragraph ranges, verified ASR and confirmed cues."""
    timing = json.loads((Path(plan.runtime_layout.project_context_dir)/'timing_manifest.json').read_text(encoding='utf-8'))
    with wave.open(timing['complete_audio_path'], 'rb') as audio:
        count, rate = audio.getnframes(), audio.getframerate()
    timeline = validate_timeline(plan, script, require_confirmed=False, allow_partial=True)
    markers = {0, count}
    receipt_path=Path(timing['complete_audio_path']).with_suffix('.receipt.json')
    receipt=json.loads(receipt_path.read_text(encoding='utf-8')) if receipt_path.is_file() else {}
    alignment=receipt.get('alignment')
    if alignment is not None:
        reading=json.loads((Path(plan.runtime_layout.project_context_dir)/'spoken-narration.json').read_text(encoding='utf-8'))
        text=reading['candidate']['full_spoken_text']
        starts=alignment.get('character_start_times_seconds',[])
        ends=alignment.get('character_end_times_seconds',[])
        if ''.join(alignment.get('characters',[]))!=text or len(starts)!=len(text) or len(ends)!=len(text):
            raise ValueError('complete_audio_alignment_text_mismatch')
        previous=0.0
        for a,b in zip(starts,ends):
            if (type(a) not in (int,float) or type(b) not in (int,float) or not math.isfinite(a+b)
                    or a<previous-1/rate or b<a or b>count/rate+1/rate):
                raise ValueError('complete_audio_alignment_invalid')
            markers.update((min(count,round(a*rate)),min(count,round(b*rate))))
            previous=b
    for span in timeline['segments'].values():
        origin = span.get('source_start_sample', 0)
        markers.update((origin, span.get('source_end_sample', origin+span['sample_count'])))
        if span.get('confirmed'):
            markers.update(origin+round(t*rate) for t in cut_times(span))
    for word in measured_audio_words(plan):
        markers.update((word['start_sample'],word['end_sample']))
    if not (getattr(plan,'production_context',None) or {}).get('stream_candidate') and timing.get('stream_recording'):
        from .streaming_audio import ready_candidates
        records = ready_candidates(plan) if stream_records is None else stream_records
        for record in records:
            markers.update((record['snapshot']['start_sample'],record['snapshot']['end_sample']))
            for word in record['words']:
                markers.update((word['start_sample'],word['end_sample']))
    return markers


def update_ranges(plan, script: dict, rows: list[dict]) -> dict:
    """Import measured paragraph ranges together; never infer missing boundaries."""
    timing_path = Path(plan.runtime_layout.project_context_dir)/'timing_manifest.json'
    timing = json.loads(timing_path.read_text(encoding='utf-8'))
    path = Path(timing['complete_audio_path'])
    if hashlib.sha256(path.read_bytes()).hexdigest() != timing['complete_audio_sha256']:
        raise ValueError('complete_narration_waveform_changed')
    by_id = {r['segment_id']: r for r in script['script_outline']}
    intervals, seen = [], set()
    with wave.open(str(path), 'rb') as audio:
        params, pcm = audio.getparams(), audio.readframes(audio.getnframes())
    for row in rows:
        sid, first, last = row['segment_id'], row['start_sample'], row['end_sample']
        if (sid not in by_id or sid in seen or type(first) is not int or type(last) is not int
                or not 0 <= first < last <= params.nframes or row.get('source') != 'human'):
            raise ValueError('invalid_measured_audio_range')
        seen.add(sid); intervals.append((first,last))
    if any(a[1]>b[0] for a,b in zip(sorted(intervals),sorted(intervals)[1:])):
        raise ValueError('measured_audio_ranges_overlap')
    for row in rows:
        sid, first, last = row['segment_id'], row['start_sample'], row['end_sample']
        target = path.parent/'aligned'/digest([timing['complete_audio_sha256'],first,last])/(sid+'.wav')
        target.parent.mkdir(parents=True, exist_ok=True)
        with wave.open(str(target), 'wb') as audio:
            audio.setparams(params._replace(nframes=last-first)); audio.writeframes(pcm[first*2:last*2])
        _write_json(target.with_suffix('.receipt.json'), {'source_start_sample':first,'source_end_sample':last,
            'complete_audio_sha256':timing['complete_audio_sha256'], 'alignment_source':'human'})
        timing.setdefault('segments',{})[sid] = {'audio_path':str(target),'start_sample':first,'end_sample':last,
                                               'duration_seconds':(last-first)/params.framerate}
    timing['alignment_status'] = 'complete' if set(timing['segments'])==set(by_id) else 'partial'
    _write_json(timing_path,timing)
    return build_timeline(plan,script,timing)


def cut_times(span: dict) -> list[float]:
    return sorted({0.0,span['duration_seconds'],
                   *(s['start_seconds'] for s in span['sentences']),
                   *(s['end_seconds'] for s in span['sentences']),
                   *(m['time_seconds'] for m in span.get('bookmarks',[]))})


def bind_visual_beats(row: dict, span: dict) -> None:
    """Derive cue fractions from trusted anchors, never from text length."""
    beats=row.get('visual_beats',[])
    marks={m['name']:m['time_seconds'] for m in span.get('bookmarks',[])}
    starts=[]
    for beat in beats:
        anchor=beat.get('audio_anchor')
        if not anchor and len(beats)==1:
            beat['audio_anchor']={'segment':True};starts.append(0.0)
        elif isinstance(anchor,dict) and isinstance(anchor.get('sentence'),int) and not isinstance(anchor['sentence'],bool):
            index=anchor['sentence']
            if not 0<=index<len(span['sentences']):raise ValueError('visual_sentence_anchor_invalid')
            starts.append(span['sentences'][index]['start_seconds'])
        elif isinstance(anchor,dict) and anchor.get('bookmark') in marks:
            starts.append(marks[anchor['bookmark']])
        else:
            raise ValueError('trusted_audio_anchor_required:'+row['segment_id'])
    if not starts or any(a>=b for a,b in zip(starts,starts[1:])):
        raise ValueError('visual_audio_anchor_order_invalid')
    starts[0]=0.0
    for index,beat in enumerate(beats):
        start=starts[index];end=starts[index+1] if index+1<len(starts) else span['duration_seconds']
        beat.update(start_seconds=start,end_seconds=end,start_fraction=start/span['duration_seconds'],
                    end_fraction=end/span['duration_seconds'],timing_source='confirmed_audio_anchor')
