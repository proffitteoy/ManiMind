"""Pocket inference orchestration. Reuses upstream normalization and splitting."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import os
import re
import hashlib
import time


def _generation_pieces(demo, model, text: str) -> list[str]:
    """Balance complete clauses; avoid isolated tiny takes and long EOS tails."""
    limit = int(os.environ.get('MANIMIND_POCKET_CHUNK_TOKENS', '32'))
    if limit not in (32, 40):
        raise ValueError('invalid_pocket_chunk_budget')
    # A parameter separator in X(三百，三十) is not a speech boundary.
    clauses, start, closing = [], 0, []
    pairs = {'(': ')', '（': '）', '[': ']', '【': '】', '{': '}'}
    for index, char in enumerate(text):
        if char in pairs:
            closing.append(pairs[char])
        elif closing and char == closing[-1]:
            closing.pop()
        if char in '，。！？；、,!?;：:' and not closing:
            clauses.append(text[start:index+1])
            start = index+1
    if start < len(text):
        clauses.append(text[start:])
    pieces = []
    failed_groups=set(json.loads(os.environ.get('MANIMIND_POCKET_FAILED_GROUPS','[]')))
    for clause in clauses:
        pieces.extend(demo._split_for_generation(model, clause, limit=limit, min_piece=1))
    # Choose boundaries across the whole paragraph. Greedy forward merging can
    # leave a short final clause even when a balanced grouping is available.
    best = {len(pieces): (0.0, [])}
    for start in range(len(pieces)-1, -1, -1):
        choices, group = [], ''
        for stop in range(start+1, len(pieces)+1):
            group += pieces[stop-1]
            count = demo._tok_len(model, group)
            if count > limit:
                break
            cost, tail = best[stop]
            cost += 1 + max(0, 16-count)**2 + ((count-26)/26)**2
            cost += 2 * sum(group[:-1].count(mark) for mark in '。！？')
            cost += 16 if group in failed_groups else 0
            choices.append((cost, [group]+tail))
        if not choices:
            raise ValueError('pocket_clause_exceeds_token_limit')
        best[start] = min(choices, key=lambda item: item[0])
    return best[0][1]


def synthesize(model_dir: str, reference: str, text_file: str, output: str) -> None:
    started=time.perf_counter()
    generations,cache_hits=0,0
    import torch
    import soundfile as sf
    import numpy as np
    sys.path.insert(0,model_dir)
    import demo
    from .audio_quality import SPEECH_POLICY, inspect_wav, compare_delivery, match_wav_level
    from .production_quality import text_units
    model = demo.load()
    text = demo.normalize_tn(Path(text_file).read_text(encoding='utf-8')).replace('\n','').replace('\r','').replace('\t','')
    if demo.normalize_punct_width is not None:
        text = demo.normalize_punct_width(text)
    text = re.sub(r'\s+', '', text)
    # Do not top up fragments by taking individual characters from a name.
    pieces = _generation_pieces(demo, model, text)
    # Reuse one reference-conditioned voice state throughout this request.
    prompt = demo._trim_prompt(reference)
    try:
        state = model.get_state_for_audio_prompt(prompt)
    finally:
        if prompt != reference:
            Path(prompt).unlink(missing_ok=True)
    calibration=Path(os.environ.get('MANIMIND_POCKET_CALIBRATION_AUDIO') or reference)
    target_level = inspect_wav(calibration)['active_rms_dbfs']
    if target_level is None:
        raise RuntimeError('pocket_calibration_loudness_unmeasurable')
    audio_parts, records = [], []
    temporary = Path(output).with_suffix('.chunk.wav')
    cache_root = os.environ.get('MANIMIND_POCKET_CHUNK_CACHE_DIR')
    cache_key = os.environ.get('MANIMIND_POCKET_CHUNK_CACHE_KEY','')
    attempts = int(os.environ.get('MANIMIND_POCKET_ATTEMPTS','6'))
    formula_phrases = json.loads(os.environ.get('MANIMIND_POCKET_FORMULA_PHRASES', '[]'))
    attempted = {(row['text'], row['seed']) for row in json.loads(os.environ.get('MANIMIND_POCKET_SKIP_TAKES', '[]'))}
    try:
        for index,piece in enumerate(pieces):
            accepted = False
            cached = Path(cache_root)/f'{hashlib.sha256((cache_key+piece).encode()).hexdigest()}.wav' if cache_root else None
            receipt = cached.with_suffix('.json') if cached else None
            if cached and cached.is_file() and receipt.is_file():
                record = json.loads(receipt.read_text(encoding='utf-8'))
                if record.get('text') != piece or record.get('wav_sha256') != hashlib.sha256(cached.read_bytes()).hexdigest():
                    raise RuntimeError('pocket_chunk_cache_changed')
                signal,sr = sf.read(cached,dtype='float32')
                if sr != model.sample_rate or record['quality']['status'] != 'pass':
                    raise RuntimeError('pocket_chunk_cache_invalid')
                if records and compare_delivery(records[-1]['quality'],record['quality'])['status']=='block':
                    print(json.dumps({'chunk':index,'repair':'regenerate_boundary_pair'},ensure_ascii=False),flush=True)
                    cached.unlink(missing_ok=True); receipt.unlink(missing_ok=True)
                    if records:
                        previous = records[-1]
                        if cache_root:
                            neighbor=Path(cache_root)/f'{hashlib.sha256((cache_key+previous["text"]).encode()).hexdigest()}.wav'
                            neighbor.unlink(missing_ok=True);neighbor.with_suffix('.json').unlink(missing_ok=True)
                else:
                    audio_parts.append(signal)
                    records.append({**record,'cached':True})
                    cache_hits+=1
                    continue
            for attempt in range(attempts):
                stop = os.environ.get('MANIMIND_POCKET_STOP_FILE')
                if stop and Path(stop).exists():
                    raise RuntimeError('local_audio_stop_requested')
                # Same decoding baseline across clauses; an arbitrary clause
                # index must not choose a different delivery or invalidate a
                # text-keyed chunk cache. Explicit revisions still get a new take.
                seed = (1729 + int(os.environ.get('MANIMIND_POCKET_GENERATION_REVISION','0'))*100003
                        + int(os.environ.get('MANIMIND_POCKET_SEED_OFFSET','0')) + attempt)
                if (piece, seed) in attempted:
                    print(json.dumps({'chunk':index,'text':piece,'seed':seed,'skipped':True},ensure_ascii=False),flush=True)
                    continue
                torch.manual_seed(seed)
                generations+=1
                signal = model.generate_audio(state,piece,copy_state=True).detach().cpu().numpy().squeeze()
                signal = demo._trim_edge_silence(signal, model.sample_rate,
                    pad=SPEECH_POLICY['max_edge_silence_seconds'])
                # Keep every voiced sample and all interior pauses. Only add
                # missing punctuation pauses at the tail; never stretch audio.
                tail_pause = (SPEECH_POLICY['sentence_tail_pause_seconds']
                    if re.search(r'[。！？!?][”’」』）)]*$',piece) else
                    SPEECH_POLICY['clause_tail_pause_seconds'] if re.search(r'[，；、,;：:][”’」』）)]*$',piece) else 0)
                if tail_pause:
                    window=max(1,int(.02*model.sample_rate))
                    voiced=[start for start in range(0,len(signal),window)
                            if float(np.sqrt(np.mean(signal[start:start+window]**2)))>.002]
                    if voiced:
                        tail=len(signal)-min(len(signal),voiced[-1]+window)
                        missing=max(0,round(tail_pause*model.sample_rate)-tail)
                        signal=np.pad(signal,(0,missing))
                sf.write(temporary,signal,model.sample_rate,subtype='PCM_16')
                covered = {i for phrase in formula_phrases for match in re.finditer(re.escape(phrase), piece)
                           for i in range(match.start(), match.end())}
                for match in re.finditer(r'[^，。！？；、,:：;!?]*(?:加上|减去|乘以|除以)[^，。！？；、,:：;!?]*', piece):
                    covered.update(range(match.start(), match.end()))
                formula_units = text_units(''.join(piece[i] for i in sorted(covered)))
                kind = 'mixed_formula' if formula_units else 'prose'
                check = inspect_wav(temporary,piece,reference=calibration,speech_kind=kind,
                                    formula_units=formula_units)
                check['formula_units'] = formula_units
                interior = demo._longest_interior_silence(signal, model.sample_rate)
                if interior > SPEECH_POLICY['max_generation_silence_seconds']:
                    check['issues'].append('long_interior_silence')
                    check['status'] = 'block'
                # Volume is a deterministic local repair, not a reason to
                # purchase another take. Never use gain to conceal clipping,
                # pitch/rate defects or excessive silence in the raw signal.
                if check['status'] == 'pass':
                    level = match_wav_level(temporary, target_level)
                    check = inspect_wav(temporary,piece,reference=calibration,speech_kind=kind,
                                        formula_units=formula_units)
                    check.update(formula_units=formula_units, level_match=level)
                    signal, _ = sf.read(temporary,dtype='float32')
                    if abs(check['active_rms_dbfs']-target_level)>SPEECH_POLICY['max_adjacent_loudness_db']:
                        check['issues'].append('calibrated_loudness_drift')
                        check['status']='block'
                check.update(longest_interior_silence_seconds=interior,boundary_tail_pause_seconds=tail_pause)
                if interior > SPEECH_POLICY['pause_warning_seconds']:
                    check.setdefault('observations',[]).append('long_interior_pause')
                if records:
                    pair=compare_delivery(records[-1]['quality'],check)
                    check['previous_delivery_check']=pair
                    if pair['status']=='block':
                        check['issues'].extend(pair['issues']);check['status']='block'
                print(json.dumps({'chunk':index,'text':piece,'attempt':attempt,'seed':seed,'quality':check},ensure_ascii=False),flush=True)
                if check['status'] != 'pass':
                    continue
                # A failed take never competes as a 'best' fallback.
                audio_parts.append(signal)
                record = {'text':piece,'duration_seconds':len(signal)/model.sample_rate,
                          'sample_count':len(signal),'sample_rate':model.sample_rate,'seed':seed,'quality':check}
                if cached:
                    cached.parent.mkdir(parents=True,exist_ok=True)
                    sf.write(cached,signal,model.sample_rate,subtype='PCM_16')
                    record['wav_sha256'] = hashlib.sha256(cached.read_bytes()).hexdigest()
                    receipt.write_text(json.dumps(record,ensure_ascii=False),encoding='utf-8')
                records.append(record)
                accepted = True
                break
            if not accepted:
                print(json.dumps({'chunk':index,'text':piece,'failure':'pocket_chunk_quality_failed'},ensure_ascii=False),flush=True)
                raise RuntimeError(f'pocket_chunk_quality_failed:{index}')
        sf.write(output,np.concatenate(audio_parts),model.sample_rate,subtype='PCM_16')
        print('MANIMIND_CHUNKS='+json.dumps(records,ensure_ascii=False),flush=True)
        print('TN 规范化后文本: '+text,flush=True)
    finally:
        print('MANIMIND_LOCAL_USAGE='+json.dumps({'model_generations':generations,'chunk_cache_hits':cache_hits,
              'elapsed_seconds':time.perf_counter()-started}),flush=True)
        temporary.unlink(missing_ok=True)


if __name__=='__main__':
    synthesize(*sys.argv[1:])
