"""Local acoustic measurements; a passing measurement is not listening approval."""
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
import wave

from .production_quality import PRODUCTION_VERSION, text_units

# Conservative initial operating limits, not perceptual quality scores.
# One profile applies to every take/chunk in a production.
SPEECH_POLICY = {"version": 3, "min_units_per_second": 2.5,
                 "max_units_per_second": 6.5, "max_rate_ratio": 1.6,
                 "max_pitch_window_ratio": 1.75, "min_reference_pitch_ratio": .65,
                 "max_reference_pitch_ratio": 1.5, "max_clipped_fraction": .001,
                 'max_adjacent_pitch_semitones':6.0,'max_adjacent_loudness_db':6.0,
                 'max_adjacent_rate_ratio':1.4}

LEVEL_MATCH_POLICY = {'version': 1, 'max_gain_db': 12.0, 'peak_ceiling_dbfs': -1.0}


def match_wav_level(path: Path, target_dbfs: float) -> dict:
    """Apply one bounded gain to PCM; retain duration, pitch and intonation."""
    import numpy as np
    before = inspect_wav(path)
    if before['clipped_fraction'] > SPEECH_POLICY['max_clipped_fraction']:
        raise ValueError('level_match_cannot_repair_clipping')
    measured = before['active_rms_dbfs']
    if measured is None or not math.isfinite(target_dbfs):
        raise ValueError('level_match_unmeasurable')
    with wave.open(str(path), 'rb') as stream:
        params = stream.getparams()
        values = np.frombuffer(stream.readframes(params.nframes), dtype='<i2').astype(float)
    peak = float(np.max(np.abs(values)))/32768
    requested = target_dbfs - measured
    headroom = LEVEL_MATCH_POLICY['peak_ceiling_dbfs'] - 20*math.log10(max(1e-12, peak))
    gain = min(LEVEL_MATCH_POLICY['max_gain_db'], max(-LEVEL_MATCH_POLICY['max_gain_db'], requested), headroom)
    adjusted = np.rint(values * 10**(gain/20)).astype('<i2')
    with wave.open(str(path), 'wb') as stream:
        stream.setparams(params)
        stream.writeframes(adjusted.tobytes())
    return {'policy': dict(LEVEL_MATCH_POLICY), 'source_wav_sha256': before['wav_sha256'],
            'source_active_rms_dbfs': measured, 'target_dbfs': target_dbfs,
            'requested_gain_db': requested, 'applied_gain_db': gain,
            'limited': abs(gain-requested) > .01}


def compare_delivery(left: dict, right: dict) -> dict:
    """Detect register jumps; never flatten Mandarin tones or alter samples."""
    issues,metrics=[],{}
    first,second=left.get('pitch_median_hz'),right.get('pitch_median_hz')
    if first and second:
        metrics['pitch_semitones']=abs(12*math.log2(second/first))
        if metrics['pitch_semitones']>SPEECH_POLICY['max_adjacent_pitch_semitones']:
            issues.append('adjacent_pitch_drift')
    first,second=left.get('active_rms_dbfs'),right.get('active_rms_dbfs')
    if first is not None and second is not None:
        metrics['loudness_db']=abs(second-first)
        if metrics['loudness_db']>SPEECH_POLICY['max_adjacent_loudness_db']:
            issues.append('adjacent_loudness_drift')
    first,second=left.get('normalized_articulation_rate'),right.get('normalized_articulation_rate')
    if first and second:
        metrics['rate_ratio']=max(first,second)/min(first,second)
        if metrics['rate_ratio']>SPEECH_POLICY['max_adjacent_rate_ratio']:
            issues.append('adjacent_rate_drift')
    return {'status':'block' if issues else 'ok' if metrics else 'unknown','issues':issues,**metrics}


def inspect_wav(path: Path, text: str = "", *, reference: Path | None = None, chunks: list[dict] | None = None,
                speech_kind: str = 'prose', formula_units: int | None = None) -> dict:
    try:
        import numpy as np
    except ImportError as exc:
        raise RuntimeError("audio_quality_dependency_missing:install_manimind[quality]") from exc
    with wave.open(str(path), "rb") as stream:
        if stream.getsampwidth() != 2 or stream.getnchannels() != 1 or stream.getnframes() == 0:
            raise ValueError("audio_quality_requires_nonempty_mono_pcm16")
        sr = stream.getframerate()
        raw = stream.readframes(stream.getnframes())
        if len(raw) != stream.getnframes()*2:
            raise ValueError("audio_quality_truncated_wav")
    values = np.frombuffer(raw, dtype="<i2").astype(float)/32768
    duration = len(values)/sr
    step = max(1, sr//8000)
    signal, hz = values[::step], sr/step
    frame_size, hop = int(.05*hz), int(.05*hz)
    pitches, pitch_windows = [], {}
    pitch_track,active_track=[],[]
    voiced_frames = 0
    active_seconds = 0.0
    for offset in range(0, len(signal)-frame_size+1, hop):
        frame = signal[offset:offset+frame_size].copy()
        rms = float(np.sqrt(np.mean(frame**2)))
        if rms < .008:
            continue
        active_seconds += .05
        active_track.append(((offset+frame_size/2)/hz,rms))
        frame -= np.mean(frame)
        # Normalized autocorrelation with an overlap-energy denominator.
        size = 1 << (2*frame_size-1).bit_length()
        spectrum = np.fft.rfft(frame, size)
        ac = np.fft.irfft(spectrum*np.conj(spectrum), size)[:frame_size]
        energy = np.concatenate(([0.], np.cumsum(frame**2)))
        low, high = int(hz/450), min(frame_size-2, int(hz/65))
        lags = np.arange(low, high+1)
        denominator = np.sqrt(np.maximum(1e-15, energy[frame_size-lags]*(energy[frame_size]-energy[lags])))
        corr = ac[lags]/denominator
        local = [i for i in range(1,len(corr)-1) if corr[i]>corr[i-1] and corr[i]>=corr[i+1]]
        if not local:
            continue
        best = max(float(corr[i]) for i in local)
        if best < .65:
            continue
        chosen = next(i for i in local if corr[i] >= max(.65, .92*best))
        pitch = float(hz/lags[chosen])
        pitches.append(pitch)
        pitch_track.append(((offset+frame_size/2)/hz,pitch))
        pitch_windows.setdefault(int(offset/hz), []).append(pitch)
        voiced_frames += 1
    windows = [float(np.median(p)) for p in pitch_windows.values() if len(p)>=3]
    median_pitch = float(np.median(pitches)) if pitches else None
    pitch_ratio = float(np.percentile(windows,90)/np.percentile(windows,10)) if len(windows)>=3 else None
    clipped = float(np.mean(np.abs(values)>=.999))
    reference_pitch = None
    reference_rate = None
    reference_articulation_rate = None
    if reference is not None:
        reference_report = inspect_wav(reference)
        reference_pitch = reference_report['pitch_median_hz']
        receipt=reference.with_suffix('.receipt.json')
        if receipt.is_file():
            record=json.loads(receipt.read_text(encoding='utf-8'))
            target_text=record.get('inputs',{}).get('text')
            if record.get('wav_sha256')==reference_report['wav_sha256'] and isinstance(target_text,str):
                reference_rate=text_units(target_text)/reference_report['duration_seconds']
                if reference_report['active_seconds'] > 0:
                    reference_articulation_rate=text_units(target_text)/reference_report['active_seconds']
    rates = [text_units(c['text'])/c['duration_seconds'] for c in chunks or []
             if c.get('text') and type(c.get('duration_seconds')) in (int,float) and c['duration_seconds']>0]
    if not rates and text:
        rates = [text_units(text)/duration]
    articulation_rates = [c.get('quality',{}).get('normalized_articulation_rate') or
                          c.get('quality',{}).get('articulation_rate_units_per_second') for c in chunks or []]
    if not articulation_rates or any(type(rate) not in (int,float) or rate <= 0 for rate in articulation_rates):
        articulation_rates = rates
    rate_ratio = max(articulation_rates)/min(articulation_rates) if articulation_rates and min(articulation_rates)>0 else None
    spoken_units = sum(text_units(c['text']) for c in chunks) if chunks else text_units(text)
    articulation_rate = spoken_units/active_seconds if active_seconds > 0 else None
    target_scale = .8 if speech_kind == 'formula_list' else 1.0
    if formula_units is not None:
        if not 0 <= formula_units <= spoken_units:
            raise ValueError('invalid_formula_units')
        # A short equation embedded in prose must not slow the target for the
        # entire sentence. Weight only the explicit pronunciation expansion.
        target_scale = 1.0 - .2*formula_units/spoken_units if spoken_units else 1.0
    normalized_units = sum(text_units(c['text'])/c.get('quality',{}).get('target_rate_scale',1.0)
                           for c in chunks) if chunks else spoken_units/target_scale
    normalized_rate = normalized_units/active_seconds if active_seconds > 0 else None
    issues = []
    if float(np.sqrt(np.mean(values**2))) < .001:
        issues.append('silent_audio')
    if clipped > SPEECH_POLICY['max_clipped_fraction']:
        issues.append('clipping')
    if text and (not pitches or voiced_frames < 5):
        issues.append('pitch_unmeasurable')
    if pitch_ratio is not None and pitch_ratio > SPEECH_POLICY['max_pitch_window_ratio']:
        issues.append('unstable_pitch')
    if reference is not None:
        if not reference_pitch or not median_pitch:
            issues.append('reference_pitch_unmeasurable')
        elif not SPEECH_POLICY['min_reference_pitch_ratio'] <= median_pitch/reference_pitch <= SPEECH_POLICY['max_reference_pitch_ratio']:
            issues.append('reference_pitch_drift')
    if rates and (min(rates)<SPEECH_POLICY['min_units_per_second'] or max(rates)>SPEECH_POLICY['max_units_per_second']):
        issues.append('speaking_rate_out_of_range')
    if reference_articulation_rate and normalized_rate and not .8*reference_articulation_rate <= normalized_rate <= 1.2*reference_articulation_rate:
        issues.append('calibrated_speaking_rate_drift')
    if rate_ratio is not None and rate_ratio>SPEECH_POLICY['max_rate_ratio']:
        issues.append('unstable_speaking_rate')
    active_rms_dbfs=20*math.log10(max(1e-12,float(np.sqrt(np.mean([r*r for _,r in active_track]))))) if active_track else None
    delivery_units=[]
    if chunks:
        cursor=0
        for index,chunk in enumerate(chunks):
            size=chunk.get('sample_count',round(chunk['duration_seconds']*sr))
            if type(size) is not int or size<=0 or cursor+size>len(values)+len(chunks):
                issues.append('chunk_sample_coverage_mismatch');break
            start,end=cursor/sr,min(len(values),cursor+size)/sr
            local_pitch=[pitch for t,pitch in pitch_track if start<=t<end]
            local_rms=[r for t,r in active_track if start<=t<end]
            scale=chunk.get('quality',{}).get('target_rate_scale',1.0)
            if type(scale) not in (int,float) or not math.isfinite(scale) or not 0<scale<=1:
                issues.append('chunk_target_scale_invalid');break
            if not local_pitch or not local_rms:
                issues.append('chunk_voice_unmeasurable')
            delivery_units.append({'chunk_index':index,'start_seconds':start,'end_seconds':end,
                'pitch_median_hz':float(np.median(local_pitch)) if local_pitch else None,
                'active_rms_dbfs':20*math.log10(max(1e-12,float(np.sqrt(np.mean(np.square(local_rms)))))) if local_rms else None,
                'normalized_articulation_rate':text_units(chunk['text'])/scale/(len(local_rms)*.05) if local_rms else None})
            cursor+=size
        if abs(cursor-len(values))>len(chunks):
            issues.append('chunk_sample_coverage_mismatch')
    adjacent=[{'from_chunk':a['chunk_index'],'to_chunk':b['chunk_index'],**compare_delivery(a,b)}
              for a,b in zip(delivery_units,delivery_units[1:])]
    issues=list(dict.fromkeys([*issues,*(issue for pair in adjacent for issue in pair['issues'])]))
    return {"version":PRODUCTION_VERSION,"status":"block" if issues else "pass","issues":issues,
            "wav_sha256":hashlib.sha256(path.read_bytes()).hexdigest(),"duration_seconds":duration,
            "active_seconds":round(active_seconds,3),"clipped_fraction":clipped,
            "pitch_median_hz":median_pitch,"pitch_window_ratio":pitch_ratio,
            "reference_pitch_hz":reference_pitch,"chunk_rates":rates,"rate_ratio":rate_ratio,
            "chunk_articulation_rates":articulation_rates,
            "reference_rate_units_per_second":reference_rate,
            "articulation_rate_units_per_second":articulation_rate,
            "reference_articulation_rate_units_per_second":reference_articulation_rate,
            "speech_kind":speech_kind,"target_rate_scale":target_scale,"normalized_articulation_rate":normalized_rate,
            'active_rms_dbfs':active_rms_dbfs,'delivery_units':delivery_units,'adjacent_checks':adjacent,
            "pitch_coverage_seconds":round(voiced_frames*.05,3),
            "rate_coverage":"timed_synthesis_chunks" if chunks else "segment_average_only",
            "policy":SPEECH_POLICY,"limitation":"Acoustic diagnostics only; ASR and human listening remain separate."}


def check_production_audio(segments: dict[str, dict], outline: list[dict], *, reference: Path | None = None) -> dict:
    import json
    reports = {}
    for entry in outline:
        sid, text = entry['segment_id'], entry.get('narration','')
        if not text:
            continue
        path = Path(segments[sid]['audio_path'])
        receipt = path.with_suffix('.receipt.json')
        receipt_data=json.loads(receipt.read_text(encoding='utf-8')) if receipt.is_file() else {}
        chunks=receipt_data.get('chunks')
        reports[sid] = inspect_wav(path,text,reference=reference,chunks=chunks)
        provider=receipt_data.get('provider')
        inputs=receipt_data.get('inputs',{})
        identity=None
        if provider=='pocket_tts' and inputs.get('reference_sha256') and inputs.get('model_files'):
            identity={'provider':provider,'reference_sha256':inputs['reference_sha256'],'model_files':inputs['model_files']}
        elif provider=='elevenlabs' and receipt_data.get('voice_id'):
            identity={'provider':provider,'voice_id':receipt_data['voice_id'],'model':receipt_data.get('request',{}).get('model_id')}
        elif provider=='remote_speech' and receipt_data.get('requests'):
            identities={(r.get('model'),r.get('voice')) for r in receipt_data['requests']}
            identity={'provider':provider,'model_voices':sorted(identities)}
        reports[sid]['voice_identity']=hashlib.sha256(json.dumps(identity,sort_keys=True).encode()).hexdigest() if identity else None
        if receipt_data.get('provider')=='pocket_tts' and not chunks:
            reports[sid]['issues'].append('timed_synthesis_chunks_missing')
            reports[sid]['status']='block'
    rates = [r['normalized_articulation_rate'] for r in reports.values() if r['normalized_articulation_rate']]
    pitches = [r['pitch_median_hz'] for r in reports.values() if r['pitch_median_hz']]
    sequence=[{'segment_id':sid,**unit} for sid,report in reports.items()
              for unit in (report['delivery_units'] or [report])]
    adjacent=[{'from_segment':a['segment_id'],'to_segment':b['segment_id'],
               'from_chunk':a.get('chunk_index'),'to_chunk':b.get('chunk_index'),**compare_delivery(a,b)}
              for a,b in zip(sequence,sequence[1:])]
    issues = []
    voices={r['voice_identity'] for r in reports.values() if r['voice_identity']}
    if len(voices)>1:
        issues.append('mixed_voice_identity')
    issues.extend(sorted({issue for pair in adjacent for issue in pair['issues']}))
    if rates and max(rates)/min(rates)>SPEECH_POLICY['max_rate_ratio']:
        issues.append('cross_segment_rate_drift')
    if pitches and max(pitches)/min(pitches)>SPEECH_POLICY['max_reference_pitch_ratio']:
        issues.append('cross_segment_pitch_drift')
    # Inspect the complete physical waveform too; per-segment means can conceal
    # defects near joins. Keep it beside generated audio, never modify a take.
    master = None
    if reports:
        identity = hashlib.sha256(json.dumps([r['wav_sha256'] for r in reports.values()]).encode()).hexdigest()
        master_path = Path(next(iter(segments.values()))['audio_path']).parent/'master-check'/f'{identity}.wav'
        master_path.parent.mkdir(parents=True,exist_ok=True)
        params = None
        all_chunks = []
        have_chunks = True
        with wave.open(str(master_path),'wb') as destination:
            for sid in reports:
                path = Path(segments[sid]['audio_path'])
                with wave.open(str(path),'rb') as source:
                    current = (source.getnchannels(),source.getsampwidth(),source.getframerate())
                    if params is None:
                        params=current
                        destination.setnchannels(params[0]);destination.setsampwidth(params[1]);destination.setframerate(params[2])
                    if current!=params:
                        raise ValueError('production_audio_format_mismatch')
                    while data := source.readframes(65536):
                        destination.writeframesraw(data)
                receipt=path.with_suffix('.receipt.json')
                chunks=json.loads(receipt.read_text(encoding='utf-8')).get('chunks',[]) if receipt.is_file() else []
                have_chunks = have_chunks and bool(chunks)
                all_chunks.extend(chunks)
        master = inspect_wav(master_path,''.join(r.get('narration','') for r in outline),
                             reference=reference,chunks=all_chunks if have_chunks else None)
        master['path']=str(master_path)
        issues.extend('master_'+issue for issue in master['issues'])
    return {'version':PRODUCTION_VERSION,'status':'pass' if reports and not issues and all(r['status']=='pass' for r in reports.values()) else 'block',
            'segments':reports,'master':master,'issues':issues,'adjacent_checks':adjacent,'policy':dict(SPEECH_POLICY),
            'voice_identity_known_segments':sum(r['voice_identity'] is not None for r in reports.values()),
            'listening_required':['pronunciation','sentence_flow','voice_consistency','prosody'],
            'human_listening':'pending'}
