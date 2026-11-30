"""Session-owned audio prefixes and speculative visuals from one continuous take.

Prefixes never approve a recording. The owning Graph node coordinates their
consumers; formal adoption requires the completed WAV and its existing gates.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import io
import json
import os
from pathlib import Path
from queue import Empty, Full, Queue
from threading import Event, Lock, Thread
import time
import unicodedata
import wave

from .artifact_store import write_json
from .execution_control import digest


def enabled() -> bool:
    value = os.environ.get('MANIMIND_STREAM_AUDIO', '0').lower()
    if value not in {'0', '1', 'false', 'true'}:
        raise ValueError('invalid_stream_audio_setting')
    return value in {'1', 'true'}


def settings() -> dict:
    from .performance import available_resources, speech_threads, text_attention
    cpus = available_resources()['cpu_count']
    values = {'tts_threads': min(speech_threads('TTS'), max(1, cpus*3//4)),
              'asr_threads': min(speech_threads('ASR'), max(1, cpus//8)),
              'text_attention': text_attention()}
    for name, default in (('window_seconds', 20), ('overlap_seconds', 4), ('step_seconds', 8)):
        value = float(os.environ.get('MANIMIND_STREAM_'+name.upper(), default))
        if not 0 < value <= 120:
            raise ValueError('invalid_stream_audio_'+name)
        values[name] = value
    if values['overlap_seconds'] + values['step_seconds'] >= values['window_seconds']:
        raise ValueError('stream_audio_overlap_exceeds_window')
    for name, default in (('tts_memory_mb', 14336), ('asr_memory_mb', 4096)):
        value = int(os.environ.get('MANIMIND_STREAM_'+name.upper(), default))
        if value < 1:
            raise ValueError('invalid_stream_audio_'+name)
        values[name] = value
    return values


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding='utf-8'))


@contextmanager
def capture(model, folder: Path, sample_rate: int):
    """Observe decoder outputs without changing generation or its RNG state."""
    import numpy as np
    import soundfile as sf

    folder = Path(folder)
    binding = read_json(folder/'binding.json')
    identity = sha(folder/'binding.json')
    queue, failed, errors, error_lock = Queue(maxsize=32), Event(), [], Lock()
    state = {'version': 1, 'take_id': binding['take_id'], 'binding_sha256': identity,
             'sample_rate': sample_rate, 'sample_width': 2, 'channels': 1,
             'sample_count': 0, 'chunks': [], 'status': 'running'}
    if (folder/'prefix.json').exists():
        raise ValueError('stream_take_already_started')
    write_json(folder/'prefix.json', state)

    def fail(exc):
        with error_lock:
            if not errors:
                errors.append(type(exc).__name__+':'+str(exc)[:1000])
            failed.set()

    def writer():
        pending, count = [], 0
        try:
            while True:
                if failed.is_set():
                    break
                try:
                    item = queue.get(timeout=.1)
                except Empty:
                    continue
                if item is not None:
                    pending.append(item)
                    count += len(item)
                if pending and (count >= sample_rate*2 or item is None):
                    buffer = io.BytesIO()
                    sf.write(buffer, np.concatenate(pending), sample_rate, format='RAW', subtype='PCM_16', endian='LITTLE')
                    data = buffer.getvalue()
                    first = state['sample_count']
                    name = f'{first:016d}-{first+count:016d}.pcm'
                    target = folder/'chunks'/name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with target.open('xb') as handle:
                        handle.write(data); handle.flush(); os.fsync(handle.fileno())
                    state['chunks'].append({'name': name, 'start_sample': first, 'end_sample': first+count,
                                            'sha256': hashlib.sha256(data).hexdigest()})
                    state['sample_count'] += count
                    pending, count = [], 0
                    write_json(folder/'prefix.json', state)
                if item is None:
                    break
            if not failed.is_set():
                state['status'] = 'sealed'
        except Exception as exc:
            fail(exc)
        finally:
            if failed.is_set():
                state.update(status='failed', error=errors[0] if errors else 'generation_interrupted')
            try:
                write_json(folder/'prefix.json', state)
            except OSError as exc:
                fail(exc)

    thread = Thread(target=writer, name='audio-prefix-writer', daemon=True)
    thread.start()

    def observe(module, args, output):
        if not failed.is_set():
            try:
                data = output.audio[0].detach().cpu().float().numpy().reshape(-1).copy()
                if data.size == 0 or not np.isfinite(data).all():
                    raise ValueError('stream_audio_invalid_decoder_output')
                queue.put_nowait(data)
            except Exception as exc:
                fail(exc)
        return None

    hook = None
    try:
        try:
            hook = model.model.audio_tower.decoder.register_forward_hook(observe)
        except Exception as exc:
            fail(exc)
        yield state
    except BaseException:
        failed.set()
        raise
    finally:
        if hook is not None:
            hook.remove()
        deadline = time.monotonic()+15
        while thread.is_alive() and time.monotonic()<deadline:
            try:
                queue.put(None, timeout=.1)
                break
            except Full:
                continue
        thread.join(timeout=max(0,deadline-time.monotonic()))
        if thread.is_alive():
            fail(RuntimeError('stream_writer_shutdown_timeout'))
        if failed.is_set():
            state.update(status='failed', error=errors[0] if errors else 'generation_interrupted')
            try:
                write_json(folder/'prefix.json', state)
            except OSError:
                pass


def prefix(folder: Path) -> dict:
    folder = Path(folder).resolve()
    binding = read_json(folder/'binding.json')
    value = read_json(folder/'prefix.json')
    if (value.get('binding_sha256') != sha(folder/'binding.json') or value.get('take_id') != binding.get('take_id')
            or value.get('sample_width') != 2 or value.get('channels') != 1
            or type(value.get('sample_rate')) is not int or value['sample_rate'] <= 0):
        raise ValueError('stream_prefix_binding_changed')
    cursor = 0
    for row in value['chunks']:
        item = (folder/'chunks'/row['name']).resolve()
        if (item.parent != folder/'chunks' or item.suffix != '.pcm' or row['start_sample'] != cursor
                or type(row['end_sample']) is not int or row['end_sample'] <= cursor
                or item.stat().st_size != 2*(row['end_sample']-cursor) or sha(item) != row['sha256']):
            raise ValueError('stream_prefix_chunk_changed')
        cursor = row['end_sample']
    if type(value['sample_count']) is not int or cursor != value['sample_count']:
        raise ValueError('stream_prefix_coverage_changed')
    return value


def pcm_range(folder: Path, value: dict, first: int, last: int) -> bytes:
    if type(first) is not int or type(last) is not int or not 0 <= first < last <= value['sample_count']:
        raise ValueError('stream_snapshot_range_invalid')
    parts = []
    for row in value['chunks']:
        if row['end_sample'] <= first or row['start_sample'] >= last:
            continue
        data = (folder/'chunks'/row['name']).read_bytes()
        if hashlib.sha256(data).hexdigest() != row['sha256']:
            raise ValueError('stream_prefix_chunk_changed')
        start, stop = max(first, row['start_sample']), min(last, row['end_sample'])
        parts.append(data[2*(start-row['start_sample']):2*(stop-row['start_sample'])])
    result = b''.join(parts)
    if len(result) != 2*(last-first):
        raise ValueError('stream_snapshot_coverage_invalid')
    return result


def snapshot(folder: Path, first: int, last: int) -> dict:
    value = prefix(folder)
    if value['status'] == 'failed':
        raise ValueError('stream_capture_failed')
    data = pcm_range(folder, value, first, last)
    identity = digest([value['binding_sha256'], first, last, hashlib.sha256(data).hexdigest()])
    path = folder/'snapshots'/(identity+'.wav')
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        temporary = path.with_suffix('.pending.wav')
        with wave.open(str(temporary), 'wb') as stream:
            stream.setparams((1, 2, value['sample_rate'], 0, 'NONE', 'not compressed'))
            stream.writeframes(data)
        temporary.replace(path)
    with wave.open(str(path), 'rb') as stream:
        if (stream.getframerate() != value['sample_rate'] or stream.getnchannels() != 1
                or stream.getsampwidth() != 2 or stream.readframes(stream.getnframes()) != data):
            raise ValueError('stream_snapshot_changed')
    return {'take_id': value['take_id'], 'binding_sha256': value['binding_sha256'],
            'path': str(path.resolve()), 'wav_sha256': sha(path), 'start_sample': first, 'end_sample': last,
            'pcm_sha256': hashlib.sha256(data).hexdigest(), 'sample_rate': value['sample_rate']}


def finish_capture(folder: Path, master: Path, complete: bool) -> dict:
    value = prefix(folder)
    if value['status'] == 'failed':
        return value
    with wave.open(str(master), 'rb') as stream:
        count, rate = stream.getnframes(), stream.getframerate()
        if (not complete or count != value['sample_count'] or rate != value['sample_rate']
                or stream.getsampwidth() != 2 or stream.getnchannels() != 1
                or stream.readframes(count) != pcm_range(folder, value, 0, count)):
            value.update(status='failed', error='stream_final_waveform_mismatch_or_incomplete')
        else:
            value.update(status='complete', complete_audio_sha256=sha(master))
    write_json(folder/'prefix.json', value)
    return value


def text_key(value: str) -> str:
    return ''.join(c for c in unicodedata.normalize('NFKC', value).casefold() if c.isalnum())


def paragraph_ranges(rows: list[dict], words: list[dict], rate: int, count: int, *, complete=False) -> list[dict]:
    """Release only exact text at actual word boundaries, with right context."""
    expected = ''.join(text_key(row.get('spoken_text', row['narration'])) for row in rows)
    actual, starts = '', {}
    previous = 0
    for word in words:
        first, last = word['start_sample'], word['end_sample']
        if not 0 <= first < last <= count or first < previous:
            raise ValueError('stream_asr_word_range_invalid')
        normalized = text_key(word['text'])
        if normalized:
            starts[len(actual)] = first
            actual += normalized
        previous = last
    ranges, cursor, first = [], 0, 0
    for index, row in enumerate(rows):
        cursor += len(text_key(row.get('spoken_text', row['narration'])))
        right = min(8, len(expected)-cursor)
        if actual[:cursor] != expected[:cursor]:
            break
        if index == len(rows)-1:
            if not complete or actual != expected:
                break
            last = count
        elif (not right or actual[cursor:cursor+right] != expected[cursor:cursor+right]
              or cursor not in starts):
            break
        else:
            last = starts[cursor]
        if last <= first:
            break
        ranges.append({'segment_id': row['segment_id'], 'start_sample': first, 'end_sample': last})
        first = last
    return ranges


def validate_snapshot(folder: Path, reference: dict) -> dict:
    folder = folder.resolve()
    path = Path(reference['path']).resolve()
    if path.parent != folder/'snapshots' or path.suffix != '.wav' or sha(path) != reference['wav_sha256']:
        raise ValueError('stream_snapshot_changed')
    value = prefix(folder)
    if value['status']=='failed':
        raise ValueError('stream_capture_failed')
    if (reference['binding_sha256'] != value['binding_sha256'] or reference['take_id'] != value['take_id']
            or reference['sample_rate'] != value['sample_rate']):
        raise ValueError('stream_snapshot_binding_changed')
    data = pcm_range(folder, value, reference['start_sample'], reference['end_sample'])
    with wave.open(str(path), 'rb') as stream:
        if (stream.getsampwidth()!=2 or stream.getnchannels()!=1 or stream.getframerate()!=value['sample_rate']
                or stream.readframes(stream.getnframes()) != data
                or hashlib.sha256(data).hexdigest()!=reference['pcm_sha256']):
            raise ValueError('stream_snapshot_pcm_changed')
    return value


def transcribe_stream(model_dir: Path, folder: Path) -> None:
    """Recognize finite overlapping windows with one locally owned ASR model."""
    from faster_whisper import WhisperModel
    from .local_speech import model_identity, transcribe

    binding = read_json(folder/'binding.json')
    options = binding['settings']
    model = None
    windows, last_end = [], 0
    status = {'take_id':binding['take_id'], 'binding_sha256':sha(folder/'binding.json'),
              'windows':windows, 'status':'running'}
    try:
        while not (folder/'stop-asr').exists():
            value = prefix(folder)
            if value['status']=='failed':
                raise ValueError('stream_capture_failed')
            rate, count = value['sample_rate'], value['sample_count']
            done = value['status']=='complete'
            if count <= last_end or (count-last_end < options['step_seconds']*rate and not done):
                if done:
                    status['status']='complete'
                    break
                time.sleep(.2)
                continue
            if model is None:
                receipt = model_identity(model_dir)
                model = WhisperModel(str(model_dir), device='cpu', compute_type='int8',
                    cpu_threads=options['asr_threads'], local_files_only=True)
            first = max(0, last_end-round(options['overlap_seconds']*rate))
            # Never cut an already measured word in half when replacing overlap.
            if windows:
                prior = measured_words(folder, status)
                crossing = next((w for w in prior if w['start_sample']<=first<w['end_sample']),None)
                first = (crossing['start_sample'] if crossing else
                         next((w['start_sample'] for w in prior if w['start_sample']>=first),first))
            end = min(count, first+round(options['window_seconds']*rate))
            if end <= last_end:
                raise ValueError('stream_window_does_not_advance')
            audio = snapshot(folder, first, end)
            inputs = {'snapshot':audio, 'model':receipt, 'threads':options['asr_threads'],
                      'implementation':sha(Path(__file__).with_name('local_speech.py'))}
            output = folder/'asr'/(digest(inputs)+'.json')
            if output.exists():
                report = read_json(output)
                if report.get('inputs')!=inputs:
                    raise ValueError('stream_asr_cache_changed')
            else:
                temporary = output.with_suffix('.working.json')
                output.parent.mkdir(parents=True, exist_ok=True)
                transcribe(model_dir, Path(audio['path']), temporary, loaded_model=model, model_receipt=receipt)
                report = read_json(temporary)
                report.update(inputs=inputs)
                write_json(output, report)
                temporary.unlink()
            windows.append({'path':str(output.resolve()), 'sha256':sha(output)})
            last_end = end
            status['end_sample']=end
            write_json(folder/'asr.json', status)
    except Exception as exc:
        status.update(status='failed', error=type(exc).__name__+':'+str(exc)[:1000])
    finally:
        if status['status']=='running':
            status['status']='stopped'
        write_json(folder/'asr.json', status)


def measured_words(folder: Path, status: dict) -> list[dict]:
    """Rebuild words from immutable reports, never trust a progress projection."""
    folder = folder.resolve()
    value = prefix(folder)
    if status.get('take_id')!=value['take_id'] or status.get('binding_sha256')!=value['binding_sha256']:
        raise ValueError('stream_asr_binding_changed')
    words = []
    previous_end = 0
    for reference in status.get('windows', []):
        path = Path(reference['path']).resolve()
        if path.parent != folder/'asr' or sha(path)!=reference['sha256']:
            raise ValueError('stream_asr_report_changed')
        report = read_json(path)
        audio = report['inputs']['snapshot']
        validate_snapshot(folder, audio)
        if report.get('source')!='asr' or report.get('wav_sha256')!=audio['wav_sha256']:
            raise ValueError('stream_asr_snapshot_mismatch')
        first, last, rate = audio['start_sample'], audio['end_sample'], audio['sample_rate']
        if first>previous_end or last<=previous_end:
            raise ValueError('stream_asr_window_coverage_invalid')
        kept = [word for word in words if word['end_sample']<=first]
        previous = first
        for word in report['words']:
            start, end = first+round(word['start_seconds']*rate), first+round(word['end_seconds']*rate)
            if not isinstance(word.get('text'),str) or not first<=start<end<=last or start<previous:
                raise ValueError('stream_asr_word_range_invalid')
            kept.append({'text':word['text'], 'start_sample':start, 'end_sample':end})
            previous = end
        words, previous_end = kept, last
    return words


def require_candidate(plan) -> dict:
    """Validate the explicit session scope before any candidate model/tool use."""
    context = (plan.production_context or {}).get('stream_candidate')
    if not isinstance(context, dict):
        raise ValueError('stream_candidate_context_required')
    folder = Path(context['folder']).resolve()
    root = Path(plan.runtime_layout.project_context_dir).resolve()
    sessions = Path(plan.runtime_layout.session_context_root).resolve()
    parent = Path(context['parent_project_dir']).resolve()
    if (not folder.is_relative_to(sessions) or not root.is_relative_to(folder/'candidates')
            or str(root) != context['context_dir'] or (root/'production-state.sqlite3').exists()
            or parent != sessions.parent/'projects'/plan.project_id):
        raise ValueError('stream_candidate_scope_invalid')
    for name, expected in context['parent_inputs'].items():
        from .execution_control import work_input_sha256
        if work_input_sha256(name) != expected:
            raise ValueError('stream_candidate_parent_inputs_changed:'+name)
    source = Path(context['parent_script_path']).resolve()
    if not source.is_relative_to(parent) or sha(source) != context['script_sha256']:
        raise ValueError('stream_candidate_manuscript_changed')
    validate_snapshot(folder, context['snapshot'])
    report = Path(context['asr_status']['path']).resolve()
    if not report.is_relative_to(root) or sha(report) != context['asr_status']['sha256']:
        raise ValueError('stream_candidate_asr_changed')
    return context


def candidate_words(plan) -> list[dict]:
    context = require_candidate(plan)
    audio = context['snapshot']
    words = measured_words(Path(context['folder']), read_json(Path(context['asr_status']['path'])))
    first, last = audio['start_sample'], audio['end_sample']
    return [{**row, 'start_sample':row['start_sample']-first, 'end_sample':row['end_sample']-first}
            for row in words if first <= row['start_sample'] < row['end_sample'] <= last]


def make_candidate(plan, session_id, folder, row, measured, status, scheduler):
    """Use existing planners/workers in an isolated context, sharing the ledger."""
    from copy import deepcopy
    from dataclasses import replace
    from .artifact_store import read_project_output, write_project_output, output_path_for_key
    from .audio_timeline import narration_identity, build_timeline
    from .models import PipelineStage, TaskStatus
    from .production_control import work_list, prepare_agent_work_refs, commit_storyboard
    from .production_assets import spoken_record, visual_bindings
    from . import role_executor
    from .stages.storyboard import build_storyboard
    from .stages.dispatch import run_dispatch_stage

    script = read_project_output(plan, 'narration.script')
    authorization = (plan.production_context or {}).get('active_work') or {}
    if not authorization.get('stream_candidates',{}).get('enabled'):
        raise ValueError('stream_candidates_not_authorized')
    script_path = output_path_for_key(plan, session_id, plan.project_id+'.narration.script')
    audio = snapshot(folder, measured['start_sample'], measured['end_sample'])
    ident = 'p'+digest([sha(script_path), row['segment_id'], audio])[:16]
    context_root = folder/'candidates'/ident/'context'
    result_path = folder/'candidates'/ident/'result.json'
    if result_path.is_file():
        previous = read_json(result_path)
        if (previous.get('snapshot')==audio and previous.get('script_sha256')==sha(script_path)
                and previous.get('visual_bindings')==visual_bindings()
                and all(Path(name).is_file() and sha(Path(name))==expected for name,expected in previous['files'].items())):
            frozen = previous['context']['asr_status']
            if sha(Path(frozen['path']))==frozen['sha256']:
                return previous
        raise ValueError('stream_candidate_cache_changed')
    candidate = deepcopy(plan)
    candidate.runtime_layout = replace(plan.runtime_layout, project_context_dir=str(context_root.resolve()),
        output_dir=str((Path(plan.runtime_layout.output_dir)/'stream-candidates'/folder.name/ident).resolve()))
    candidate_session = session_id+'-stream-'+ident
    for name in ('research.summary','glossary','formula.catalog','style.guide'):
        write_project_output(candidate, name, read_project_output(plan, name))
    # A scoped manuscript is a candidate view, never a new human/AI approval.
    scoped = {**script, 'full_narration':row['narration'], 'script_outline':[row],
              'production_quality':{'candidate_of':sha(script_path)}}
    write_project_output(candidate, 'narration.script', scoped)
    first_char = sum(len(r['narration']) for r in script['script_outline'][:next(
        i for i,r in enumerate(script['script_outline']) if r['segment_id']==row['segment_id'])])
    reading = spoken_record(plan)
    replacements = [{**item, 'start_char':item['start_char']-first_char, 'end_char':item['end_char']-first_char}
        for item in reading.get('candidate',{}).get('replacements',[])
        if first_char <= item['start_char'] < item['end_char'] <= first_char+len(row['narration'])]
    write_json(context_root/'spoken-narration.json', {'scope':'audio_prefix_candidate', 'candidate':{
        'full_spoken_text':row.get('spoken_text',row['narration']), 'replacements':replacements}})
    # An interrupted retry resumes the same frozen ASR inputs and worker slot.
    if not (context_root/'input-asr.json').exists():
        write_json(context_root/'input-asr.json', status)
    state = {'status':'running', 'action':'storyboard', 'session_id':candidate_session,
             'revisions':deepcopy((plan.production_context or {}).get('revisions',{})),
             'approvals':[], 'feedback':[], 'stream_candidate':{
                 'folder':str(folder.resolve()), 'context_dir':str(context_root.resolve()),
                 'parent_project_dir':str(Path(plan.runtime_layout.project_context_dir).resolve()),
                 'parent_script_path':str(script_path.resolve()), 'script_sha256':sha(script_path),
                 'parent_inputs':authorization['bindings'], 'parent_work_id':authorization['work_id'], 'snapshot':audio,
                 'shot_prefix':ident+'-', 'asr_status':{'path':str((context_root/'input-asr.json').resolve()),
                                                      'sha256':sha(context_root/'input-asr.json')}}}
    candidate.production_context = state
    duration = (audio['end_sample']-audio['start_sample'])/audio['sample_rate']
    timing = {'synthesis_scope':'audio_prefix_candidate','complete_audio_path':audio['path'],
        'complete_audio_sha256':audio['wav_sha256'], 'narration_sha256':narration_identity(scoped),
        'segments':{row['segment_id']:{'audio_path':audio['path'],'duration_seconds':duration,
                    'start_sample':0,'end_sample':audio['end_sample']-audio['start_sample']}}}
    write_json(context_root/'timing_manifest.json',timing)
    build_timeline(candidate, scoped, timing)
    policy = Path(plan.runtime_layout.project_context_dir)/'execution-policy.json'
    if policy.is_file():
        write_json(context_root/'execution-policy.json',read_json(policy))
    state['active_work'] = work_list(candidate,'storyboard')
    previous = read_project_output(candidate,'storyboard.master')
    board = build_storyboard(plan=candidate,session_id=candidate_session,
        cfg=role_executor.load_llm_runtime_config(),script=scoped,previous=previous,
        call_role=role_executor.call_json_role)
    commit_storyboard(candidate,candidate_session,board,previous,'stream-candidate')
    # Research and manuscript definitions were copied from the authorized parent;
    # the scoped storyboard has just completed. No parent task is mutated.
    for task in candidate.execution_tasks:
        if task.stage in {PipelineStage.INGEST,PipelineStage.SUMMARIZE,PipelineStage.PLAN}:
            task.status=TaskStatus.COMPLETED
    state.update(action='batch', targets=[segment.id for segment in candidate.segments])
    state['active_work'] = work_list(candidate,'batch',state['targets'])
    prepare_agent_work_refs(candidate,state)
    result = run_dispatch_stage(plan=candidate,session_id=candidate_session,performance=scheduler,
                                call_role=role_executor.call_json_role)
    board = read_project_output(candidate,'storyboard.master')
    files = {name:sha(Path(name)) for entry in result['render_evidence'] for name in entry['artifact_files']}
    record = {'scope':'audio_prefix_candidate', 'snapshot':audio, 'script_sha256':sha(script_path),
        'segment_id':row['segment_id'], 'start_char':first_char, 'end_char':first_char+len(row['narration']),
        'board':board, 'evidence':result['render_evidence'], 'files':files,
        'visual_bindings':visual_bindings(), 'context':state['stream_candidate']}
    write_json(result_path,record)
    return record


def run_streamed_take(plan, session_id, job, adapter, rows):
    """The audio node owns both speculative consumers until they are joined."""
    from contextvars import copy_context
    from .artifact_store import output_path_for_key
    from .bootstrap import sanitize_identifier
    from .execution_control import run_logged_process, progress_event, redact_log
    from .performance import RenderScheduler

    root = Path(plan.runtime_layout.project_context_dir)
    session = Path(plan.runtime_layout.session_context_root)/sanitize_identifier(session_id)
    folder = session/'audio-stream'/digest([job.script_text, time.time_ns()])[:24]
    options = settings()
    scheduler = RenderScheduler(len(rows), log_path=session/'performance.jsonl', stop_path=root/'stop-requested')
    script = output_path_for_key(plan, session_id, plan.project_id+'.narration.script')
    job.stream_context = {'folder':str(folder), 'settings':options, 'scheduler':scheduler,
                          'script_sha256':sha(script), 'spoken_sha256':sha(root/'spoken-narration.json')}
    done, stop_asr = Event(), folder/'stop-asr'
    diagnostics, results = [], []

    def asr():
        try:
            with scheduler.reserve('asr', options['asr_threads'],
                    memory_bytes=options['asr_memory_mb']*1024**2, cancel=done):
                env = os.environ.copy()
                env.update(HF_HUB_OFFLINE='1', TRANSFORMERS_OFFLINE='1', HF_HUB_DISABLE_IMPLICIT_TOKEN='1',
                    PYTHONIOENCODING='utf-8', PYTHONPATH=str(Path(__file__).resolve().parents[1]),
                    MANIMIND_ASR_CPU_THREADS=str(options['asr_threads']))
                result = run_logged_process([os.environ['MANIMIND_LOCAL_SPEECH_PYTHON'], '-u', '-m',
                    'manimind.local_speech', 'asr-stream', '--model', os.environ['MANIMIND_LOCAL_ASR_MODEL_DIR'],
                    '--stream-dir', str(folder)], env=env, log_path=folder/'asr.log',
                    timeout=int(os.environ.get('MANIMIND_LOCAL_SPEECH_TIMEOUT','14400')),
                    stop_path=stop_asr, progress_label='提前画面语音定位')
                if result.returncode and not done.is_set():
                    raise RuntimeError('stream_asr_process_failed:'+str(result.returncode))
        except Exception as exc:
            if not done.is_set():
                diagnostics.append({'consumer':'asr', 'error':redact_log(str(exc))[:1000]})

    def monitor():
        asr_thread, previous, seen, handled = None, {}, None, set()
        try:
            while not done.wait(.1):
                if (root/'stop-requested').exists():
                    break
                if not (folder/'prefix.json').exists():
                    continue
                if asr_thread is None:
                    asr_thread = Thread(target=copy_context().run, args=(asr,), name='prefix-asr')
                    asr_thread.start()
                if diagnostics or not (folder/'asr.json').is_file():
                    if diagnostics:
                        break
                    continue
                status = read_json(folder/'asr.json')
                if status.get('status')=='failed':
                    raise ValueError(status.get('error','stream_asr_failed'))
                identity = digest(status['windows'])
                if identity==seen:
                    continue
                seen = identity
                value = prefix(folder)
                ranges = paragraph_ranges(rows, measured_words(folder,status), value['sample_rate'],
                                           value['sample_count'])
                current = {row['segment_id']:row for row in ranges}
                for row in rows:
                    sid = row['segment_id']
                    measured = current.get(sid)
                    # Two distinct reports must agree on this full paragraph.
                    if measured is None or previous.get(sid)!=measured or sid in handled or done.is_set():
                        continue
                    handled.add(sid)
                    progress_event('task', 'stream.'+sid, '提前制作已定位段落', state='started')
                    record = make_candidate(plan,session_id,folder,row,measured,status,scheduler)
                    path = Path(record['context']['context_dir']).parent/'result.json'
                    results.append({'path':str(path.resolve()), 'sha256':sha(path)})
                    write_json(folder/'candidates.json', {'results':results})
                    progress_event('task', 'stream.'+sid, '提前制作已定位段落', state='completed')
                previous = current
        except Exception as exc:
            error = redact_log(type(exc).__name__+':'+str(exc))
            diagnostics.append({'consumer':'visuals', 'error':error[:1000]})
            progress_event('task', 'audio.prefix', '提前画面已暂缓', detail=error[:300])
        finally:
            if asr_thread is not None:
                stop_asr.touch()
                asr_thread.join()

    thread = Thread(target=copy_context().run, args=(monitor,), name='prefix-visuals')
    thread.start()
    try:
        result = adapter.synthesize(job)
    finally:
        done.set()
        if folder.exists():
            stop_asr.touch()
        with scheduler.condition:
            scheduler.condition.notify_all()
        thread.join()
        if folder.exists():
            write_json(folder/'diagnostics.json', {'issues':diagnostics, 'candidates':results,
                'scope':'speculative only; complete take and all existing gates remain authoritative'})
    reference = job.stream_context.get('reference')
    if reference:
        recording = Path(reference['path'])
        index = recording/'candidates.json'
        # A cached WAV receipt also restores completed speculative work after a
        # crash before timing_manifest was saved. No second take is requested.
        if not index.exists():
            saved = [{'path':str(p.resolve()), 'sha256':sha(p)}
                     for p in sorted((recording/'candidates').glob('*/result.json'))]
            write_json(index, {'results':saved})
        reference = {**reference, 'candidates':{'path':str(index.resolve()), 'sha256':sha(index)}}
    return Path(result), reference


def ready_candidates(plan) -> list[dict]:
    """Validate immutable candidates against the final WAV; never approve them."""
    from copy import deepcopy
    from .artifact_store import output_path_for_key, read_project_output
    from .production_assets import visual_bindings
    from .stages.audio import _spoken_outline
    from .production_quality import require_media_quality

    if (plan.production_context or {}).get('stream_candidate'):
        return []
    root = Path(plan.runtime_layout.project_context_dir)
    timing_path = root/'timing_manifest.json'
    if not timing_path.is_file():
        return []
    timing = read_json(timing_path)
    reference = timing.get('stream_recording')
    if not reference or timing.get('synthesis_scope')!='complete_narration':
        return []
    try:
        folder = Path(reference['path']).resolve()
        sessions = Path(plan.runtime_layout.session_context_root).resolve()
        if not folder.is_relative_to(sessions) or folder.parent.name!='audio-stream':
            raise ValueError('stream_recording_outside_sessions')
        if sha(folder/'binding.json')!=reference['binding_sha256']:
            raise ValueError('stream_recording_binding_changed')
        binding, value = read_json(folder/'binding.json'), prefix(folder)
        script_path = output_path_for_key(plan,'unused',plan.project_id+'.narration.script')
        if (binding['script_sha256']!=sha(script_path) or binding['spoken_sha256']!=sha(root/'spoken-narration.json')
                or value['status']!='complete' or value['complete_audio_sha256']!=timing['complete_audio_sha256']
                or sha(Path(timing['complete_audio_path']))!=timing['complete_audio_sha256']):
            raise ValueError('stream_recording_final_binding_changed')
        with wave.open(timing['complete_audio_path'],'rb') as audio:
            if (audio.getframerate()!=value['sample_rate'] or audio.getsampwidth()!=2 or audio.getnchannels()!=1
                    or audio.getnframes()!=value['sample_count']
                    or audio.readframes(audio.getnframes())!=pcm_range(folder,value,0,value['sample_count'])):
                raise ValueError('stream_recording_final_pcm_changed')
        index = Path(reference['candidates']['path']).resolve()
        if index!=folder/'candidates.json' or sha(index)!=reference['candidates']['sha256']:
            raise ValueError('stream_candidate_index_changed')
        references = read_json(index)['results']
        script = read_project_output(plan,'narration.script')
        rows = _spoken_outline(script['script_outline'], ''.join(r['narration'] for r in script['script_outline']),
                               read_json(root/'spoken-narration.json')['candidate'])
    except (OSError,ValueError,KeyError,TypeError,wave.Error):
        return []
    records, occupied, used_shots = [], [], set()
    for ref in references:
        try:
            path = Path(ref['path']).resolve()
            if (not path.is_relative_to(folder/'candidates') or path.name!='result.json'
                    or sha(path)!=ref['sha256']):
                raise ValueError('stream_candidate_result_changed')
            record = deepcopy(read_json(path))
            audio, context = record['snapshot'], record['context']
            validate_snapshot(folder,audio)
            if (record['script_sha256']!=sha(script_path) or record['visual_bindings']!=visual_bindings()
                    or context['parent_project_dir']!=str(root.resolve())
                    or context['snapshot']!=audio or context['script_sha256']!=record['script_sha256']
                    or context['context_dir']!=str((path.parent/'context').resolve())):
                raise ValueError('stream_candidate_inputs_changed')
            if any(name not in {'local_speech_configuration','stream_speech_settings'} and
                   (not Path(name).is_file() or sha(Path(name))!=expected)
                   for name,expected in context['parent_inputs'].items()):
                raise ValueError('stream_candidate_parent_inputs_changed')
            if any(not Path(name).is_file() or sha(Path(name))!=expected for name,expected in record['files'].items()):
                raise ValueError('stream_candidate_media_changed')
            frozen = Path(context['asr_status']['path']).resolve()
            if frozen!=path.parent/'context/input-asr.json' or sha(frozen)!=context['asr_status']['sha256']:
                raise ValueError('stream_candidate_asr_changed')
            words = measured_words(folder,read_json(frozen))
            first,last = audio['start_sample'],audio['end_sample']
            ranges = paragraph_ranges(rows,words,value['sample_rate'],value['sample_count'])
            if {'segment_id':record['segment_id'],'start_sample':first,'end_sample':last} not in ranges:
                raise ValueError('stream_candidate_measured_boundary_changed')
            words = [w for w in words if first<=w['start_sample']<w['end_sample']<=last]
            row = next(r for r in rows if r['segment_id']==record['segment_id'])
            start_char = sum(len(r['narration']) for r in rows[:rows.index(row)])
            if (record['start_char']!=start_char or record['end_char']!=start_char+len(row['narration'])
                    or text_key(''.join(w['text'] for w in words))!=text_key(row['spoken_text'])
                    or any(a<last and first<b for a,b in occupied)):
                raise ValueError('stream_candidate_correspondence_changed')
            shots = record['board']['shots']
            if (not shots or shots[0]['start_sample']!=0 or shots[-1]['end_sample']!=last-first
                    or shots[0]['text_spans'][0]['start_char']!=0
                    or shots[-1]['text_spans'][-1]['end_char']!=len(row['narration'])):
                raise ValueError('stream_candidate_shot_coverage_changed')
            for shot in shots:
                if shot['shot_id'] in used_shots or not shot['shot_id'].startswith(context['shot_prefix']):
                    raise ValueError('stream_candidate_shot_identity_changed')
                shot['start_sample']+=first
                shot['end_sample']+=first
                for span in shot['text_spans']:
                    span['start_char']+=start_char; span['end_char']+=start_char
                for beat in shot.get('visual_beats',[]):
                    if beat.get('audio_anchor'):
                        beat['audio_anchor']['sample']+=first
            require_media_quality(record['evidence'])
            occupied.append((first,last)); used_shots.update(s['shot_id'] for s in shots)
            record.update(words=words, reference=ref)
            records.append(record)
        except (OSError,ValueError,KeyError,TypeError,StopIteration,wave.Error):
            continue
    return sorted(records,key=lambda r:r['snapshot']['start_sample'])


def adopt_media(plan, session_id, records):
    """Called only by the owning storyboard node after complete-shot validation."""
    from copy import deepcopy
    from .artifact_store import read_project_output, write_project_output, write_output_key
    from .models import PipelineStage, TaskStatus
    previous = read_project_output(plan,'review.evidence')
    tasks = {task.id:task for task in plan.execution_tasks}
    entries = {e['task_id']:e for e in previous.get('render_evidence',[])
               if e['task_id'] in tasks and tasks[e['task_id']].stage==PipelineStage.DISPATCH}
    for record in records:
        for original in record['evidence']:
            entry = deepcopy(original)
            task = tasks.get(entry['task_id'])
            if task is None:
                raise ValueError('stream_adoption_task_missing:'+entry['task_id'])
            entry['metadata']['stream_candidate'] = record['reference']
            entry['output_records'] = [str(write_output_key(plan,session_id,key,{
                'project_id':plan.project_id,'task_id':task.id,'output_key':key,
                'render_summary':entry['summary'],'artifact_files':entry['artifact_files'],
                'artifact_metadata':entry['metadata']})) for key in task.required_outputs]
            task.status = TaskStatus.COMPLETED
            entries[task.id] = entry
    if records:
        write_project_output(plan,'review.evidence',{**previous,'render_evidence':list(entries.values())})
