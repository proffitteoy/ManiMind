"""Local acoustic measurements; a passing measurement is not listening approval."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import wave

from .production_quality import PRODUCTION_VERSION, text_units

# Conservative initial operating limits, not perceptual quality scores.
# One profile applies to every take/chunk in a production.
SPEECH_POLICY = {"version": PRODUCTION_VERSION, "min_units_per_second": 2.5,
                 "max_units_per_second": 6.5, "max_rate_ratio": 1.6,
                 "max_pitch_window_ratio": 1.75, "min_reference_pitch_ratio": .65,
                 "max_reference_pitch_ratio": 1.5, "max_clipped_fraction": .001}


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
    voiced_frames = 0
    active_seconds = 0.0
    for offset in range(0, len(signal)-frame_size+1, hop):
        frame = signal[offset:offset+frame_size].copy()
        rms = float(np.sqrt(np.mean(frame**2)))
        if rms < .008:
            continue
        active_seconds += .05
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
        if receipt_data.get('provider')=='pocket_tts' and not chunks:
            reports[sid]['issues'].append('timed_synthesis_chunks_missing')
            reports[sid]['status']='block'
    rates = [r['normalized_articulation_rate'] for r in reports.values() if r['normalized_articulation_rate']]
    pitches = [r['pitch_median_hz'] for r in reports.values() if r['pitch_median_hz']]
    issues = []
    if rates and max(rates)/min(rates)>SPEECH_POLICY['max_rate_ratio']:
        issues.append('cross_segment_rate_drift')
    if pitches and max(pitches)/min(pitches)>SPEECH_POLICY['max_reference_pitch_ratio']:
        issues.append('cross_segment_pitch_drift')
    return {'version':PRODUCTION_VERSION,'status':'pass' if reports and not issues and all(r['status']=='pass' for r in reports.values()) else 'block',
            'segments':reports,'issues':issues,'human_listening':'pending'}
