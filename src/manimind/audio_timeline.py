"""Measured audio spans and explicit human sentence/bookmark corrections."""
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
import re
import wave

from .execution_control import digest
from .runtime_store import _write_json


def narration_identity(script: dict) -> str:
    return digest([(s['segment_id'], s.get('narration', ''), s.get('formulas', []))
                   for s in script['script_outline']])


def timeline_path(plan) -> Path:
    return Path(plan.runtime_layout.project_context_dir) / 'audio-timeline.json'


def split_complete_audio(path: Path, outline: list[dict], *, transcript: dict | None = None) -> dict:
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
            return ''.join(c for c in unicodedata.normalize('NFKC',value) if c.isalnum())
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
                raise ValueError('complete_audio_asr_boundary_unresolved:'+row['segment_id'])
            cuts.append(round(word_starts[found+left]*params.framerate))
        cuts.append(params.nframes)
        source = 'asr_boundary'
    elif len(outline) == 1:
        cuts = [0, params.nframes]
    else:
        failure = RuntimeError('complete_audio_alignment_required:' + str(path))
        failure.audio_diagnostic = {'audio_path':str(path),'scope':'complete_narration',
            'detail':'完整音轨已保存；后端未返回与整稿一致的实测时间戳，不能按字数切分或重新逐段配音。'}
        raise failure
    if any(a>=b for a,b in zip(cuts,cuts[1:])):
        raise ValueError('complete_audio_alignment_empty_segment')
    destination = path.parent/'aligned'/digest([master_sha,alignment,transcript if source=='asr_boundary' else None])
    destination.mkdir(parents=True, exist_ok=True)
    result = {}
    for index, row in enumerate(outline):
        first, last = cuts[index:index+2]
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
        result[row['segment_id']] = {'audio_path':str(target),'duration_seconds':(last-first)/params.framerate}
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
                      'bookmarks': [], 'confirmed': False}
    result = {'version': 1, 'narration_sha256': narration_identity(script), 'segments': spans}
    if previous.exists():
        old = json.loads(previous.read_text(encoding='utf-8'))
        for sid, span in spans.items():
            prior = old.get('segments', {}).get(sid, {})
            if prior.get('wav_sha256') == span['wav_sha256'] and prior.get('narration') == span['narration']:
                spans[sid] = prior
    _write_json(previous, result)
    return result


def validate_timeline(plan, script: dict, *, require_confirmed: bool = True, timeline: dict | None = None) -> dict:
    if timeline is None:
        timeline = json.loads(timeline_path(plan).read_text(encoding='utf-8'))
    if timeline.get('narration_sha256') != narration_identity(script):
        raise ValueError('timeline_narration_changed')
    expected = {r['segment_id']: r['narration'] for r in script['script_outline'] if r.get('narration')}
    if set(timeline.get('segments', {})) != set(expected):
        raise ValueError('timeline_segment_coverage_mismatch')
    for sid, span in timeline['segments'].items():
        if hashlib.sha256(Path(span['audio_path']).read_bytes()).hexdigest() != span['wav_sha256']:
            raise ValueError(f'timeline_audio_changed:{sid}')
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
    validate_timeline(plan, script, require_confirmed=False,timeline=timeline)
    _write_json(path,timeline)
    return timeline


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
