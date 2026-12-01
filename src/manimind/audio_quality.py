"""Local acoustic measurements; a passing measurement is not listening approval."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import math
from pathlib import Path
import wave

from .production_quality import PRODUCTION_VERSION, text_units
from .execution_control import bounded_map, worker_limit

# Signal/voice limits are gates; pace bands are observations, not timing targets.
# Video timing follows measured samples, including natural pauses.
SPEECH_POLICY = {"version": 4, "rate_control": "observe_only", "min_units_per_second": 2.5,
                 "max_units_per_second": 6.5, "max_rate_ratio": 1.6,
                 "max_pitch_window_ratio": 1.75, "min_reference_pitch_ratio": .65,
                 "max_reference_pitch_ratio": 1.5, "max_clipped_fraction": .001,
                 'max_adjacent_pitch_semitones':6.0,'max_adjacent_loudness_db':6.0,
                 'max_adjacent_rate_ratio':1.4,
                 'pause_warning_seconds':1.2, 'max_generation_silence_seconds':5.0,
                 'max_edge_silence_seconds':2.0,
                 'clause_tail_pause_seconds':.2, 'sentence_tail_pause_seconds':.45}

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
    issues,metrics,observations=[],{},[]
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
            observations.append('adjacent_rate_variation')
    return {'status':'block' if issues else 'ok' if metrics else 'unknown','issues':issues,
            'observations':observations,**metrics}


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
    spans=[(0,signal)]
    if chunks:
        cursor,local_spans=0,[]
        for chunk in chunks:
            count=chunk.get('sample_count',round(chunk['duration_seconds']*sr))
            if type(count) is not int or count<=0 or cursor+count>len(values)+len(chunks):
                break
            local_spans.append((cursor/sr,values[cursor:min(len(values),cursor+count):step]))
            cursor+=count
        else:
            if abs(cursor-len(values))<=len(chunks):
                spans=local_spans
    pitches, pitch_windows = [], {}
    pitch_track,active_track=[],[]
    voiced_frames = 0
    active_seconds = 0.0
    frames=((start+(offset+frame_size/2)/hz,signal[offset:offset+frame_size].copy())
            for start,signal in spans for offset in range(0,len(signal)-frame_size+1,hop))
    for moment,frame in frames:
        rms = float(np.sqrt(np.mean(frame**2)))
        if rms < .008:
            continue
        active_seconds += .05
        active_track.append((moment,rms))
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
        pitch_track.append((moment,pitch))
        pitch_windows.setdefault(int(moment-.025), []).append(pitch)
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
    target_scale = 1.0
    if formula_units is not None:
        if not 0 <= formula_units <= spoken_units:
            raise ValueError('invalid_formula_units')
    normalized_units = spoken_units
    normalized_rate = normalized_units/active_seconds if active_seconds > 0 else None
    issues, observations = [], []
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
        observations.append('speaking_rate_out_of_range')
    if reference_articulation_rate and normalized_rate and not .8*reference_articulation_rate <= normalized_rate <= 1.2*reference_articulation_rate:
        observations.append('calibrated_speaking_rate_drift')
    if rate_ratio is not None and rate_ratio>SPEECH_POLICY['max_rate_ratio']:
        observations.append('unstable_speaking_rate')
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
            scale=1.0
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
    observations=list(dict.fromkeys([*observations,*(item for pair in adjacent for item in pair['observations'])]))
    issues=list(dict.fromkeys([*issues,*(issue for pair in adjacent for issue in pair['issues'])]))
    return {"version":PRODUCTION_VERSION,"status":"block" if issues else "pass","issues":issues,
            'observations':observations,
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
    issues, observations = [], []
    voices={r['voice_identity'] for r in reports.values() if r['voice_identity']}
    if len(voices)>1:
        issues.append('mixed_voice_identity')
    issues.extend(sorted({issue for pair in adjacent for issue in pair['issues']}))
    observations.extend(sorted({item for pair in adjacent for item in pair['observations']}))
    if rates and max(rates)/min(rates)>SPEECH_POLICY['max_rate_ratio']:
        observations.append('cross_segment_rate_drift')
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
            'segments':reports,'master':master,'issues':issues,'observations':observations,
            'adjacent_checks':adjacent,'policy':dict(SPEECH_POLICY),
            'voice_identity_known_segments':sum(r['voice_identity'] is not None for r in reports.values()),
            'listening_required':['pronunciation','sentence_flow','voice_consistency','prosody'],
            'human_listening':'pending'}


COMPLETE_TAKE_POLICY = {'version':2,'rate_unit':'CJK glyph or Latin word or number token; diagnostic only',
    'max_prose_units_per_second':6.0,
    'max_formula_units_per_second':5.0,'max_adjacent_loudness_lu':3.0,
    'max_true_peak_dbtp':-1.0,'formula_pause_warning_seconds':1.2}


def measure_loudness(path: Path, start: float = 0, end: float | None = None) -> dict:
    """Use FFmpeg's EBU R128/true-peak measurement; never rewrite the waveform."""
    import os, re, shutil, subprocess
    ffmpeg=os.environ.get('MANIMIND_FFMPEG_PATH') or shutil.which('ffmpeg')
    if not ffmpeg:raise RuntimeError('audio_loudness_ffmpeg_required')
    command=[ffmpeg,'-hide_banner','-nostdin','-ss',str(start)]
    if end is not None:command+=['-t',str(end-start)]
    command+=['-i',str(path),'-af','loudnorm=I=-18:TP=-1:LRA=11:print_format=json','-f','null','-']
    result=subprocess.run(command,capture_output=True,text=True,encoding='utf-8',errors='replace',timeout=120)
    records=re.findall(r'\{\s*"input_i".*?\}',result.stderr,re.S)
    if result.returncode or not records:raise RuntimeError('audio_loudness_measurement_failed')
    measured=json.loads(records[-1])
    if not all(math.isfinite(float(measured[key])) for key in ('input_i','input_tp')):
        raise RuntimeError('audio_loudness_measurement_unmeasurable')
    return {'integrated_lufs':float(measured['input_i']),'true_peak_dbtp':float(measured['input_tp'])}


def check_complete_take(path: Path, spoken: str, *, transcript: dict | None = None,
                        formula_readings: list[str] | None = None, log_path: Path | None = None) -> dict:
    """Check actual ASR words and local signal evidence after one complete take."""
    import os, re, tempfile, unicodedata
    from difflib import SequenceMatcher
    from .execution_control import run_logged_process
    sha=hashlib.sha256(path.read_bytes()).hexdigest()
    with wave.open(str(path),'rb') as stream:
        rate=stream.getframerate(); duration=stream.getnframes()/rate
        pcm=stream.readframes(stream.getnframes())
    def transcribe_take():
        take = transcript
        if take is None:
            raw=os.environ.get('MANIMIND_AUDIO_TRANSCRIPT_COMMAND','')
            if not raw:raise RuntimeError('complete_audio_actual_transcript_required')
            command=json.loads(raw)
            if (not isinstance(command,list) or not command or any(not isinstance(a,str) for a in command)
                    or not any('{audio}' in a for a in command) or not any('{output}' in a for a in command)):
                raise ValueError('invalid_audio_transcript_command')
            # The command analyses the completed waveform; TTS alignment is not ASR.
            with tempfile.TemporaryDirectory(prefix='asr-',dir=path.parent) as folder:
                output=Path(folder)/'transcript.json'
                env=os.environ.copy()
                if 'manimind.local_speech' in command:
                    # Share orchestration source, not the console's vendored dependencies.
                    env['PYTHONPATH']=str(Path(__file__).resolve().parents[1])
                result=run_logged_process([a.replace('{audio}',str(path.resolve())).replace('{output}',str(output)) for a in command],
                    log_path=log_path,timeout=3600,env=env)
                if result.returncode or not output.is_file():
                    failure=RuntimeError('complete_audio_transcription_failed')
                    failure.returncode=result.returncode
                    failure.stdout=result.stdout
                    raise failure
                take=json.loads(output.read_text(encoding='utf-8'))
        words=take.get('words',[])
        if take.get('source')!='asr' or take.get('wav_sha256')!=sha or not isinstance(words,list) or not words:
            raise ValueError('complete_audio_actual_transcript_mismatch')
        def invalid_word(index, previous):
            failure = ValueError('complete_audio_word_time_invalid')
            failure.raw_transcript = take
            failure.audio_diagnostic = {'word_index':index, 'word':words[index],
                'previous_end_seconds':previous, 'duration_seconds':duration, 'sample_rate':rate}
            raise failure
        previous=0
        for index, word in enumerate(words):
            a,b=(word.get('start_seconds'),word.get('end_seconds')) if isinstance(word,dict) else (None,None)
            if (not isinstance(word,dict) or not isinstance(word.get('text'),str) or not word['text'].strip()
                    or any(type(t) not in (int,float) or not math.isfinite(t) for t in (a,b))
                    or a<previous-1/rate or b<a or b>duration+1/rate):
                invalid_word(index, previous)
            previous=b
        # Whisper can put punctuation or a tokenizer fragment at one shared
        # boundary. Keep its text in the adjacent measured group; never create
        # a duration or an internal cut for a zero-length token.
        grouped, index = [], 0
        while index < len(words):
            word = words[index]
            if word['end_seconds'] > word['start_seconds']:
                grouped.append(dict(word)); index += 1
                continue
            first, point = index, word['start_seconds']
            while index < len(words) and words[index]['start_seconds'] == words[index]['end_seconds'] == point:
                index += 1
            text = ''.join(item['text'] for item in words[first:index])
            if index < len(words) and words[index]['start_seconds'] == point and words[index]['end_seconds'] > point:
                grouped.append({**words[index], 'text':text+words[index]['text']})
                index += 1
            elif grouped and grouped[-1]['end_seconds'] == point:
                grouped[-1]['text'] += text
            else:
                invalid_word(first, grouped[-1]['end_seconds'] if grouped else 0)
        if len(grouped) != len(words):
            take = {**take, 'words':grouped, 'raw_words':words,
                    'word_timing_policy':'zero-duration tokens coalesced only at shared measured boundaries'}
        return take
    if transcript is not None or worker_limit('MANIMIND_AUDIO_ANALYSIS_MAX_WORKERS', 1) == 1:
        transcript = transcribe_take()
        level = measure_loudness(path)
    else:
        with ThreadPoolExecutor(max_workers=1) as pool:
            loudness = pool.submit(measure_loudness, path)
            transcript = transcribe_take()
            level = loudness.result()
    words=transcript['words']
    def key(text):
        return ''.join(c for c in unicodedata.normalize('NFKC',text).casefold() if c.isalnum())
    actual='';anchors=[]
    for word in words:
        normalized=key(word['text']);actual+=normalized;anchors.extend([word]*len(normalized))
    expected=key(spoken)
    if not actual or not expected:raise ValueError('complete_audio_transcript_empty')
    issues=[];findings=[]
    def finding(code,first,last,**evidence):
        issues.append(code);findings.append({'issue':code,'start_seconds':first,'end_seconds':last,**evidence})
    # A tandem ASR phrase is only a suspicion. Never classify a homophone's
    # chosen Chinese spelling as an audible pronunciation error.
    for match in re.finditer(r'([\u3400-\u9fff]{2,12}?)\1+',actual):
        phrase=match[1];count=len(match[0])//len(phrase)
        if len(match[0])>=6 and match[0] not in expected:
            finding('suspected_speech_repetition',anchors[match.start()]['start_seconds'],anchors[match.end()-1]['end_seconds'],
                text=phrase,repetitions=count,evidence='ASR tandem repetition absent from submitted speech; listening confirmation required')
    matcher=SequenceMatcher(None,expected,actual,autojunk=False)
    if sum(block.size for block in matcher.get_matching_blocks())/len(expected)<.75:
        finding('transcript_coverage_unreliable',0,duration,evidence='ASR does not reliably cover submitted speech; not a verdict on pronunciation')
    for tag,a,b,c,d in matcher.get_opcodes():
        if tag=='delete' and b-a>=4:
            finding('suspected_speech_omission',anchors[c-1]['end_seconds'] if c else 0,
                anchors[c]['start_seconds'] if c<len(anchors) else duration,
                expected_text=expected[a:b],evidence='ASR gap against submitted speech; may be recognition omission, verify the waveform')
    index=0
    while index<len(words):
        stop=index+1
        while stop<len(words) and words[stop-1]['end_seconds']-words[index]['start_seconds']<3:
            stop+=1
        first,last=words[index]['start_seconds'],words[stop-1]['end_seconds']
        if 3<=last-first<=5:
            pace=sum(text_units(w['text']) for w in words[index:stop])/(last-first)
            if pace>COMPLETE_TAKE_POLICY['max_prose_units_per_second']:
                finding('dense_explanation_pace',first,last,units_per_second=pace)
        index+=max(1,(stop-index)//2)
    for reading in formula_readings or []:
        phrase=key(reading)
        if len(phrase)<4:continue
        for match in re.finditer(re.escape(phrase),actual):
            local=anchors[match.start():match.end()];first,last=local[0]['start_seconds'],local[-1]['end_seconds']
            pace=text_units(reading)/(last-first)
            if pace>COMPLETE_TAKE_POLICY['max_formula_units_per_second']:
                finding('dense_formula_pace',first,last,reading=reading,units_per_second=pace)
            if any(b['start_seconds']-a['end_seconds']>COMPLETE_TAKE_POLICY['formula_pause_warning_seconds'] for a,b in zip(local,local[1:])):
                finding('fragmented_formula_speech',first,last,reading=reading)
    ranges=[];first=0
    for index,word in enumerate(words):
        boundary=index==len(words)-1 or words[index+1]['start_seconds']-word['end_seconds']>=.12 or bool(re.search(r'[。！？.!?]$',word['text']))
        if boundary:
            a,b=words[first]['start_seconds'],word['end_seconds']
            if b-a>=1.5:
                ranges.append((a,b))
            first=index+1
    blocks=bounded_map(lambda span:{'start_seconds':span[0],'end_seconds':span[1],
                                   **measure_loudness(path,*span)}, ranges,
                       max_workers=worker_limit('MANIMIND_AUDIO_ANALYSIS_MAX_WORKERS', 1), progress_label='局部响度分析队列')
    for a,b in zip(blocks,blocks[1:]):
        if a['integrated_lufs']>-70 and b['integrated_lufs']>-70:
            delta=abs(a['integrated_lufs']-b['integrated_lufs'])
            if delta>COMPLETE_TAKE_POLICY['max_adjacent_loudness_lu']:
                finding('local_loudness_jump',a['start_seconds'],b['end_seconds'],difference_lu=delta,left=a,right=b)
    if level['true_peak_dbtp']>COMPLETE_TAKE_POLICY['max_true_peak_dbtp']:
        finding('insufficient_true_peak_headroom',0,duration,**level)
    import numpy as np
    samples=np.frombuffer(pcm,dtype='<i2')
    constant=np.flatnonzero(np.diff(samples)!=0)
    starts=np.r_[0,constant+1];ends=np.r_[constant+1,len(samples)]
    mask=(ends-starts>=max(4,round(.0002*rate))) & (np.abs(samples[starts].astype(np.int32))>=.2*32768)
    flat=list(zip(starts[mask]/rate,ends[mask]/rate))
    for index,(a,b) in enumerate(flat):
        if index+2<len(flat) and flat[index+2][0]-a<=.1:
            finding('flat_top_waveform_suspect',a,flat[index+2][1],evidence='Repeated fixed-level plateaus; not a claim of audible noise')
            break
    pauses=[{'start_seconds':a['end_seconds'],'end_seconds':b['start_seconds'],
             'note':'contextual pause; not automatically removed'} for a,b in zip(words,words[1:]) if b['start_seconds']-a['end_seconds']>=1.2]
    return {'status':'block' if issues else 'pass','issues':list(dict.fromkeys(issues)),'findings':findings,
        'wav_sha256':sha,'spoken_text_sha256':hashlib.sha256(spoken.encode()).hexdigest(),
        'policy':dict(COMPLETE_TAKE_POLICY),'loudness':level,'local_loudness':blocks,'pauses':pauses,
        'transcript':transcript,'human_listening':'pending',
        'limitation':'ASR repetition/omission suspects are not listening confirmation; homophone spelling is not a pronunciation verdict.'}
