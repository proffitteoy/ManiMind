"""TTS 适配层：本地、命令、F5、Pocket TTS 与托管声音服务。"""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import io
import json
import os
import re
from pathlib import Path
import shlex
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import wave
import base64
from types import SimpleNamespace
from typing import Protocol


@dataclass(slots=True)
class TTSJob:
    project_id: str
    script_text: str
    output_path: str
    voice: str = "neutral"
    language: str = "zh-CN"
    generation_revision: int = 0
    instructions: str = ''
    complete_narration: bool = False
    # Owned by the running audio node; never serialized as a production version.
    stream_context: dict | None = field(default=None, repr=False)


class TTSAdapter(Protocol):
    def synthesize(self, job: TTSJob) -> str:
        """执行 TTS 并返回产物路径。"""


def build_prosody_text(source: str, groups: list[dict], protected_spans: list[dict]) -> str:
    """Apply breath boundaries without changing words, numbers or formula readings."""
    if (not isinstance(groups, list) or not groups
            or any(not isinstance(row, dict) or not isinstance(row.get('text'), str)
                   or not row['text'] or row.get('pause_after') not in {'none', 'short', 'sentence', 'paragraph'}
                   for row in groups)
            or ''.join(row['text'] for row in groups) != source):
        raise ValueError('prosody_exact_text_coverage_required')
    spans = [(row['start_char'], row['end_char']) for row in protected_spans]
    spans += [match.span() for match in re.finditer(r'[+-]?\d+(?:[.,]\d+)*|[A-Za-z]+(?:[.\x27’\-][A-Za-z]+)*', source)]
    result, cursor = [], 0
    chinese = bool(re.search(r'[\u3400-\u9fff]', source))
    for row in groups:
        text, pause = row['text'], row['pause_after']
        cursor += len(text)
        if pause == 'none':
            result.append(text)
            continue
        if any(a < cursor < b for a, b in spans):
            raise ValueError('prosody_boundary_inside_protected_reading')
        following = source[cursor:].lstrip()
        if following and following[0] in ',，;；:：.。!?！？':
            raise ValueError('prosody_boundary_before_punctuation')
        # The only replaceable characters are trailing soft punctuation/space.
        # A mathematical replacement's own punctuation is protected as well.
        tail = re.search(r'[,，;；:：\s]*$', text).group()
        stem = text[:-len(tail)] if tail else text
        if not stem:
            raise ValueError('prosody_empty_breath_group')
        if pause in {'sentence', 'paragraph'} and not re.search(r'[。.!?！？…][”\x27\x22’）)]*$', stem):
            start = cursor - len(tail)
            if any(a < cursor and b > start for a, b in spans):
                raise ValueError('prosody_punctuation_inside_protected_reading')
            text = stem + ('。' if chinese else '. ')
        elif pause == 'short' and not tail.strip() and not re.search(r'[。.!?！？…][”\x27\x22’）)]*$', stem):
            text = stem + ('，' if chinese else ', ')
        if pause == 'paragraph':
            text = text.rstrip() + '\n\n'
        result.append(text)
    return ''.join(result)


def split_remote_text(text: str) -> list[str]:
    pieces = []
    text = text.strip()
    while text:
        end = min(len(text),600)
        if end < len(text):
            boundary = max(text.rfind(mark,0,end) for mark in '。！？；\n.!?; ')
            if boundary > 300:
                end = boundary+1
        pieces.append(text[:end])
        text = text[end:]
    return pieces


def _reading_pattern(word: str) -> str:
    if not word:
        raise ValueError('empty_pronunciation_key')
    pattern = (r'\s*'.join(re.escape(c) for c in word if not c.isspace())
               if re.search(r'[=^_≤≥−+()⁹]', word) else re.escape(word))
    return ((r'(?<![A-Za-z])' if word[0].isascii() and word[0].isalpha() else '') + pattern +
            (r'(?![A-Za-z])' if word[-1].isascii() and word[-1].isalpha() else ''))


def pocket_spoken_text(text: str, pronunciations: dict[str, str]) -> str:
    """Pronunciation-only frontend; the canonical written script is unchanged."""
    text = re.sub(r'(?<!\d)(\d{4})(?=\s*年)',
        lambda m: ''.join('零一二三四五六七八九'[int(c)] for c in m[1]), text)
    # Match the source once: a replacement must never become input for another
    # alias/operator replacement. Compound formula readings win over letters.
    patterns = []
    for index, word in enumerate(sorted(pronunciations, key=len, reverse=True)):
        patterns.append((f'reading_{index}', word, _reading_pattern(word)))
    if patterns:
        pattern = '|'.join(r'(?P<'+name+'>'+value+r')'
                           for name, _, value in patterns)
        replacements = {name: pronunciations[word] for name, word, _ in patterns}
        text = re.sub(pattern, lambda match: replacements[match.lastgroup], text)
    text = re.sub(r'(?<=[\u3400-\u9fff])\s+(?=[\u3400-\u9fff])', '', text)
    text = re.sub(r'(?<=[\u3400-\u9fff])·(?=[\u3400-\u9fff])', '', text)
    text = re.sub(r'[—–]+', '，', text)
    return text


def require_spoken_reading(text: str) -> None:
    """Unknown formula syntax needs a reviewed reading, never generic TN guesses."""
    unresolved = re.search(r'[\\$^_⁰¹²³⁴⁵⁶⁷⁸⁹+−≥≤×÷∈∑∏√]|[A-Za-z]\s*\(', text)
    if unresolved:
        raise ValueError('tts_formula_reading_required:' + text[max(0,unresolved.start()-18):unresolved.end()+30])


class NoopTTSAdapter:
    """占位实现。"""

    def synthesize(self, job: TTSJob) -> str:
        target = Path(job.output_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            "\n".join(
                [
                    "# TTS Placeholder",
                    f"project_id={job.project_id}",
                    f"voice={job.voice}",
                    f"language={job.language}",
                    "",
                    job.script_text,
                ]
            ),
            encoding="utf-8",
        )
        return str(target)


class PowerShellSapiTTSAdapter:
    """Windows 本地语音合成（System.Speech）。"""

    def synthesize(self, job: TTSJob) -> str:
        target = Path(job.output_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        # System.Speech SaveToWaveFile 只支持 wav。
        if target.suffix.lower() != ".wav":
            target = target.with_suffix(".wav")

        text_file = target.with_suffix(".txt")
        text_file.write_text(job.script_text, encoding="utf-8")
        script_file = target.with_suffix(".sapi.ps1")

        script = r"""
param([string]$TextFile,[string]$OutputFile,[string]$VoiceHint,[string]$LanguageHint)
Add-Type -AssemblyName System.Speech
$text = Get-Content -Raw -LiteralPath $TextFile -Encoding UTF8
$synth = New-Object System.Speech.Synthesis.SpeechSynthesizer
if ($VoiceHint -and $VoiceHint -ne 'neutral') {
  try { $synth.SelectVoice($VoiceHint) } catch {}
}
if ($LanguageHint) {
  $candidate = $synth.GetInstalledVoices() |
    Where-Object { $_.VoiceInfo.Culture.Name -like "$LanguageHint*" } |
    Select-Object -First 1
  if ($null -ne $candidate) {
    try { $synth.SelectVoice($candidate.VoiceInfo.Name) } catch {}
  }
}
$synth.SetOutputToWaveFile($OutputFile)
$synth.Speak($text)
$synth.Dispose()
"""
        script_file.write_text(script, encoding="utf-8")
        command = [
            "powershell",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(script_file),
            "-TextFile",
            str(text_file),
            "-OutputFile",
            str(target),
            "-VoiceHint",
            job.voice,
            "-LanguageHint",
            job.language,
        ]
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if result.returncode != 0:
            raise RuntimeError(
                "tts_powershell_failed:"
                + (result.stderr.strip() or result.stdout.strip() or "unknown")
            )
        if script_file.exists():
            script_file.unlink()
        if text_file.exists():
            text_file.unlink()
        return str(target)


class CommandTTSAdapter:
    """外部命令适配器。命令模板通过环境变量 MANIMIND_TTS_COMMAND 提供。"""

    def __init__(self, command_template: str) -> None:
        self.command_template = command_template

    def synthesize(self, job: TTSJob) -> str:
        target = Path(job.output_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        text_file = target.with_suffix(".txt")
        text_file.write_text(job.script_text, encoding="utf-8")

        rendered = (
            self.command_template.replace("{text_file}", str(text_file))
            .replace("{output}", str(target))
            .replace("{voice}", job.voice)
            .replace("{language}", job.language)
        )
        command = shlex.split(rendered, posix=False)
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if result.returncode != 0:
            raise RuntimeError(
                "tts_command_failed:"
                + (result.stderr.strip() or result.stdout.strip() or "unknown")
            )
        if not target.exists():
            raise RuntimeError(f"tts_output_not_found:{target}")
        return str(target)


def validate_local_speech() -> dict:
    """Check the selected offline environment without loading either model."""
    python = os.environ.get('MANIMIND_LOCAL_SPEECH_PYTHON','')
    tts_dir = os.environ.get('MANIMIND_LOCAL_TTS_MODEL_DIR','')
    asr_dir = os.environ.get('MANIMIND_LOCAL_ASR_MODEL_DIR','')
    reference = os.environ.get('MANIMIND_LOCAL_SPEECH_REFERENCE_AUDIO','')
    if not python or not Path(python).is_file() or not reference or not Path(reference).is_file():
        raise RuntimeError('local_speech_setup_required:请先运行scripts/setup-local-speech.ps1')
    env = os.environ.copy()
    env['PYTHONPATH'] = str(Path(__file__).resolve().parents[1])
    result = subprocess.run([python,'-m','manimind.local_speech','check','--tts',tts_dir,'--asr',asr_dir],
                            env=env, capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=180)
    if result.returncode:
        raise RuntimeError('local_speech_setup_incomplete:'+result.stderr[-1000:])
    return json.loads(result.stdout)


class VibeVoiceTTSAdapter:
    """One local long-form generation; no independent sentence candidates."""

    def synthesize(self, job: TTSJob) -> str:
        from .local_speech import model_identity, cpu_threads, text_attention
        from .execution_control import current_task, digest, run_logged_process
        from .runtime_store import _write_json
        started = time.perf_counter()
        streaming = job.stream_context
        if streaming and not job.complete_narration:
            raise ValueError('stream_requires_complete_narration')
        model = Path(os.environ.get('MANIMIND_LOCAL_TTS_MODEL_DIR',''))
        reference = Path(os.environ.get('MANIMIND_LOCAL_SPEECH_REFERENCE_AUDIO',''))
        python = os.environ.get('MANIMIND_LOCAL_SPEECH_PYTHON','')
        if not python or not Path(python).is_file() or not reference.is_file():
            raise RuntimeError('local_speech_setup_required')
        env = os.environ.copy()
        env.update(HF_HUB_OFFLINE='1',TRANSFORMERS_OFFLINE='1',HF_HUB_DISABLE_IMPLICIT_TOKEN='1',PYTHONIOENCODING='utf-8')
        env['PYTHONPATH'] = str(Path(__file__).resolve().parents[1])
        versions = subprocess.run([python,'-c','import importlib.metadata as m,json; print(json.dumps({n:m.version(n) for n in ["torch","transformers","diffusers","soundfile","librosa","accelerate"]}))'],
            env=env,capture_output=True,text=True,encoding='utf-8',timeout=30,check=True)
        inputs = {'provider':'vibevoice','text':job.script_text,'model':model_identity(model),
            'reference_sha256':hashlib.sha256(reference.read_bytes()).hexdigest(),
            'versions':json.loads(versions.stdout),'generation_revision':job.generation_revision,
            'device':'cpu','dtype':'float32','generation_limit':'model_context',
            'cpu_threads':streaming['settings']['tts_threads'] if streaming else cpu_threads('TTS'), 'interop_threads':1,
            'text_attention':streaming['settings']['text_attention'] if streaming else text_attention(),
            'adapter_sha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            'worker_sha256':hashlib.sha256(Path(__file__).with_name('local_speech.py').read_bytes()).hexdigest()}
        if streaming:
            inputs['stream_capture_sha256'] = hashlib.sha256(Path(__file__).with_name('streaming_audio.py').read_bytes()).hexdigest()
            env['MANIMIND_TTS_CPU_THREADS'] = str(inputs['cpu_threads'])
            env['MANIMIND_TTS_ATTENTION'] = inputs['text_attention']
        request_sha = digest(inputs)
        target = Path(job.output_path).resolve().parent/'vibevoice'/f'{request_sha}.wav'
        receipt_path = target.with_suffix('.receipt.json')
        if target.is_file() and receipt_path.is_file():
            receipt = json.loads(receipt_path.read_text(encoding='utf-8'))
            if receipt.get('inputs') != inputs or receipt.get('wav_sha256') != hashlib.sha256(target.read_bytes()).hexdigest():
                raise ValueError('local_speech_cache_changed')
            _local_compute_event(job,{'provider':'vibevoice','phase':'cache_hit','request_sha256':request_sha,
                                     'elapsed_seconds':time.perf_counter()-started})
            if streaming:
                streaming['reference'] = receipt.get('stream_recording')
            return str(target)
        pending = target.with_suffix('.pending.wav')
        if target.exists() or receipt_path.exists() or pending.exists():
            raise RuntimeError('local_speech_incomplete_candidate_requires_explicit_return:'+str(target if target.exists() else pending))
        target.parent.mkdir(parents=True, exist_ok=True)
        text = target.with_suffix('.input.txt'); text.write_text(job.script_text,encoding='utf-8')
        scope = current_task()
        log = (Path(scope['plan'].runtime_layout.session_context_root)/scope['session_id']/'local-speech.log'
               if scope else target.with_suffix('.log'))
        event = digest([request_sha,os.getpid(),time.time_ns()])
        stream_reference = None
        if streaming:
            from .streaming_audio import sha
            folder = Path(streaming['folder'])
            _write_json(folder/'binding.json', {'version':1, 'take_id':folder.name, 'request_sha256':request_sha,
                'script_sha256':streaming['script_sha256'], 'spoken_sha256':streaming['spoken_sha256'],
                'settings':streaming['settings'], 'event_id':event,
                'writer':'continuous TTS', 'lifecycle':'one generation attempt; not an approval'})
            stream_reference = {'path':str(folder.resolve()), 'binding_sha256':sha(folder/'binding.json')}
            streaming['reference'] = stream_reference
        _local_compute_event(job,{'provider':'vibevoice','phase':'started','event_id':event,'request_sha256':request_sha})
        try:
            from contextlib import nullcontext
            command = [python,'-u','-m','manimind.local_speech','tts','--model',str(model.resolve()),
                '--reference',str(reference.resolve()),'--text',str(text),'--output',str(pending),
                '--seed',str(job.generation_revision)]
            if streaming:
                command += ['--stream-dir', str(streaming['folder'])]
            allocation = (streaming['scheduler'].reserve('tts',inputs['cpu_threads'],
                memory_bytes=streaming['settings']['tts_memory_mb']*1024**2)
                if streaming else nullcontext())
            with allocation:
                result = run_logged_process(command,env=env,log_path=log,
                    timeout=int(os.environ.get('MANIMIND_LOCAL_SPEECH_TIMEOUT','14400')),
                    stop_path=scope['root']/'stop-requested' if scope else None)
            if result.returncode or not pending.is_file():
                from .execution_control import redact_log
                raise RuntimeError('local_speech_generation_failed:'+str(log)+'\n'
                    +redact_log(getattr(result,'stdout','') or 'worker returned no diagnostics'))
            with wave.open(str(pending),'rb') as audio:
                if audio.getnchannels()!=1 or audio.getsampwidth()!=2 or not audio.getnframes():
                    raise ValueError('local_speech_invalid_wave')
            pending.replace(target)
            _write_json(receipt_path,{'inputs':inputs,'request_sha256':request_sha,
                'synthesis_scope':'complete_narration','wav_sha256':hashlib.sha256(target.read_bytes()).hexdigest(),
                **({'stream_recording':stream_reference} if stream_reference else {}),
                'text_direction_supported':False,'delivery_control':'reference audio; complete-take ASR and human listening required',
                'writer':'local VibeVoice adapter','consumers':['timeline','reviewer','finalize'],
                'lifecycle':'this full manuscript, model, reference and revision',
                'invalidation':'any input, dependency, model, waveform or worker change'})
        except Exception as exc:
            saved = target if target.is_file() else pending
            from .failure import failure_feedback
            exc.audio_diagnostic = {'detail':str(exc),'scope':'complete_narration','log_path':str(log),
                'tool_failure':failure_feedback(exc),
                **({'audio_path':str(saved)} if saved.is_file() else {})}
            _local_compute_event(job,{'provider':'vibevoice','phase':'failed','event_id':event,'counts_known':False,
                                     'worker_runs':1,'elapsed_seconds':time.perf_counter()-started})
            raise
        _local_compute_event(job,{'provider':'vibevoice','phase':'completed','event_id':event,'counts_known':True,
            'worker_runs':1,'model_generations':1,'chunk_cache_hits':0,'elapsed_seconds':time.perf_counter()-started})
        return str(target)


class _NoSpeechRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _audio_request(job: TTSJob, *, endpoint: str, payload: dict, route: str, opener,
                   request, timeout: float) -> tuple[bytes, dict]:
    from .execution_control import current_task, request_task, execute_request
    parent = current_task()
    if parent:
        plan, session, target = parent['plan'], parent['session_id'], parent['identity']['target']
        task_id = parent['identity']['task_id']
    else:
        root = Path(job.output_path).resolve().parent
        plan = SimpleNamespace(runtime_layout=SimpleNamespace(project_context_dir=str(root/'request-control'),
                              session_context_root=str(root/'request-sessions')))
        session, target, task_id = 'standalone', job.project_id, 'audio.' + job.project_id
    def send():
        try:
            with opener.open(request, timeout=timeout) as response:
                data = response.read(32 * 1024 * 1024 + 1)
                if len(data) > 32 * 1024 * 1024:
                    raise RuntimeError('speech_response_too_large')
                return {'data': base64.b64encode(data).decode('ascii'),
                        'headers': dict(response.headers.items()),
                        'content_type': response.headers.get_content_type(),
                        'id': response.headers.get('X-Request-ID') or response.headers.get('request-id'),
                        'usage': {'input_characters': len(payload.get('text', payload.get('input', '')))}}
        except urllib.error.HTTPError as exc:
            from .request_admission import http_failure
            content = exc.read(65536).decode('utf-8', errors='replace')
            exc.metadata = http_failure(exc.code, exc.headers, content)
            exc.rejected = exc.metadata['rejected']
            exc.retryable = exc.metadata['retryable']
            raise
    with request_task(plan, session, task_id=task_id, stage='plan', profile='tts', target=target,
                      recipe='speech', dependencies={'request': payload, 'voice': job.voice, 'endpoint': endpoint,
                        'generation_revision':job.generation_revision,
                        'cache_version':os.environ.get('ELEVENLABS_CACHE_VERSION' if route=='elevenlabs' else 'MANIMIND_SPEECH_CACHE_VERSION','1')}):
        result = execute_request(payload=payload, route=route, endpoint=endpoint, send=send)
    return base64.b64decode(result['data']), result


def _local_compute_event(job: TTSJob, payload: dict) -> None:
    from .execution_control import current_task,now
    from .runtime_store import _append_jsonl
    scope=current_task()
    root=scope['root'] if scope else Path(job.output_path).resolve().parent
    _append_jsonl(root/'local-compute.jsonl',{'provider':'pocket_tts','at':now(),
        'session_id':scope['session_id'] if scope else 'standalone',
        'target':scope['identity']['target'] if scope else job.project_id,**payload})


def pocket_failure_details(log: str) -> dict:
    """Read bounded, structured candidate evidence, including historical logs."""
    candidates, budget, failed = [], None, {}
    for line in log.splitlines():
        if line.startswith('CHUNK_BUDGET='):
            budget = line.split('=', 1)[1]
        if not line.startswith('{'):
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row,dict) and row.get('failure')=='pocket_chunk_quality_failed':
            failed = {**row,'chunk_token_budget':budget}
        if isinstance(row, dict) and isinstance(row.get('quality'), dict) and row['quality'].get('status') == 'block':
            candidates.append({**row, 'chunk_token_budget': budget})
    if not candidates:
        return {}
    failures = re.findall(r'pocket_chunk_quality_failed:(\d+)',log)
    if failed.get('text'):
        candidates = [row for row in candidates if row.get('text')==failed['text']]
    elif failures:
        candidates = [row for row in candidates if row.get('chunk')==int(failures[-1])]
    if not candidates:
        return {}
    last = candidates[-1]
    rows = [row for row in candidates if row.get('text') == last.get('text')]
    return {'chunk_index': failed.get('chunk',last.get('chunk')), 'text': last.get('text'),
            'issues': list(dict.fromkeys(issue for row in rows for issue in row['quality'].get('issues', []))),
            'quality': last['quality'], 'failed_candidates': len(rows),
            'distinct_takes': len({row.get('seed') for row in rows}),
            'chunk_token_budget': failed.get('chunk_token_budget',last['chunk_token_budget'])}


class PocketTTSAdapter:
    """在独立 Python 进程中调用已准备的中文模型，不在编排进程加载 PyTorch。"""

    def synthesize(self, job: TTSJob) -> str:
        if job.complete_narration:
            raise RuntimeError('tts_complete_narration_unsupported:pocket_tts:当前中文实现依赖短块独立生成，不支持本次整稿连续配音要求')
        started=time.perf_counter()
        python = os.environ.get("MANIMIND_POCKET_PYTHON", "").strip()
        model_dir = Path(os.environ.get("MANIMIND_POCKET_MODEL_DIR", ""))
        reference = Path(os.environ.get("MANIMIND_POCKET_REFERENCE_AUDIO", ""))
        calibration = Path(os.environ.get("MANIMIND_POCKET_CALIBRATION_AUDIO") or str(reference))
        if not python or not Path(python).is_file() or not reference.is_file() or not calibration.is_file():
            raise ValueError("pocket_tts_requires_python_model_and_reference")
        model_files = {}
        for name in ("demo.py", "tn.py", "config.yaml", "tokenizer.model", "model_int8.pt"):
            path = model_dir / name
            if not path.is_file():
                raise ValueError(f"pocket_tts_model_file_missing:{name}")
            with path.open("rb") as stream:
                model_files[name] = hashlib.file_digest(stream, "sha256").hexdigest()
        if not job.script_text.strip():
            raise ValueError("pocket_tts_text_empty")
        if not job.language.lower().startswith("zh"):
            raise ValueError("pocket_tts_zh_language_required")
        timeout = float(os.environ.get("MANIMIND_POCKET_TIMEOUT", "600"))
        if not 0 < timeout <= 3600:
            raise ValueError("invalid_pocket_tts_timeout")
        identity = subprocess.run([python, "-c",
            "import importlib.metadata as m,json; print(json.dumps({n:m.version(n) for n in ['pocket-tts','torch','wetext']}))"],
            capture_output=True, text=True, encoding="utf-8", timeout=30, check=True)
        versions = json.loads(identity.stdout)
        if versions.get("pocket-tts") != "3.0.2":
            raise ValueError("pocket_tts_zh_requires_pocket_tts_3_0_2")
        with reference.open("rb") as stream:
            reference_sha = hashlib.file_digest(stream, "sha256").hexdigest()
        from .audio_quality import SPEECH_POLICY, LEVEL_MATCH_POLICY, inspect_wav
        worker_path = Path(__file__).with_name("pocket_worker.py")
        quality_path = Path(__file__).with_name("audio_quality.py")
        pronunciation_path = Path(os.environ.get('MANIMIND_POCKET_PRONUNCIATION_FILE') or
                                  str(Path(__file__).resolve().parents[2]/'configs/speech-pronunciation.json'))
        pronunciations = json.loads(pronunciation_path.read_text(encoding='utf-8')) if pronunciation_path.is_file() else {}
        if not isinstance(pronunciations, dict) or any(not isinstance(k,str) or not isinstance(v,str) for k,v in pronunciations.items()):
            raise ValueError('invalid_pocket_pronunciation_dictionary')
        attempts = int(os.environ.get('MANIMIND_POCKET_ATTEMPTS','6'))
        if not 1 <= attempts <= 12:
            raise ValueError('pocket_attempts_must_be_between_1_and_12')
        spoken_text = pocket_spoken_text(job.script_text.strip(), pronunciations)
        require_spoken_reading(spoken_text)
        inputs = {"adapter_version": 6, "max_chunk_tokens": 40, "soft_chunk_tokens":26,
                  'seed_policy':'diagnostic-local-repair-v2','supports_text_instructions':False,
                  'requested_instructions_sha256':hashlib.sha256(job.instructions.encode()).hexdigest(),
                  'delivery_control':'reference conditioning plus acoustic rejection; human listening required',
                  'generation_revision':job.generation_revision,
                  "chunk_token_budgets": [32, 40],
                  "clause_merge_below_tokens":16, "text": job.script_text.strip(), "model_files": model_files,
                  'spoken_text':spoken_text,
                  'pronunciations':{key:value for key,value in pronunciations.items()
                      if re.search(_reading_pattern(key),job.script_text)},
                  'adapter_sha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                  'max_attempts':attempts,
                  "speech_policy": SPEECH_POLICY,
                  'level_match_policy': LEVEL_MATCH_POLICY,
                  "orchestration_sha256": hashlib.sha256(worker_path.read_bytes()+quality_path.read_bytes()).hexdigest(),
                  "reference_sha256": reference_sha, "runtime_versions": versions,
                  "calibration_sha256": hashlib.sha256(calibration.read_bytes()).hexdigest(),
                  "calibration_receipt_sha256": hashlib.sha256(calibration.with_suffix('.receipt.json').read_bytes()).hexdigest() if calibration.with_suffix('.receipt.json').is_file() else None,
                  "cache_version": os.environ.get("MANIMIND_POCKET_CACHE_VERSION", "1")}
        inputs['formula_phrases'] = sorted({part for key, value in inputs['pronunciations'].items()
            if re.search(r'[=^_≤≥−+⁰¹²³⁴⁵⁶⁷⁸⁹\u0370-\u03ff()]', key)
            for part in re.split(r'[，。！？；、,:：;!?]', value) if part})
        request_sha = hashlib.sha256(json.dumps(inputs, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
        target = Path(job.output_path).resolve().parent / "pocket-tts" / f"{request_sha}.wav"
        receipt_path = target.with_suffix(".receipt.json")
        if target.exists() or receipt_path.exists():
            if not target.is_file() or not receipt_path.is_file():
                raise RuntimeError("pocket_tts_cache_incomplete")
            receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
            with target.open("rb") as stream:
                actual_sha = hashlib.file_digest(stream, "sha256").hexdigest()
            if (receipt.get("request_sha256") != request_sha or receipt.get("inputs") != inputs
                    or receipt.get("wav_sha256") != actual_sha):
                raise RuntimeError("pocket_tts_cache_changed")
            _local_compute_event(job,{'phase':'cache_hit','request_sha256':request_sha,
                'elapsed_seconds':time.perf_counter()-started,'model_generations':0})
            return str(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        pending = target.with_suffix(".pending.wav")
        text_path = target.with_suffix(".input.txt")
        text_path.write_text(inputs["spoken_text"], encoding="utf-8")
        env = os.environ.copy()
        env.update(TORCH_FORCE_WEIGHTS_ONLY_LOAD="1", HF_HUB_OFFLINE="1",
                   TRANSFORMERS_OFFLINE="1", HF_HUB_DISABLE_IMPLICIT_TOKEN="1",
                   PYTHONIOENCODING="utf-8")
        env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1]) + os.pathsep + env.get("PYTHONPATH", "")
        chunk_identity = {key:value for key,value in inputs.items() if key not in {'text','spoken_text','pronunciations','max_attempts'}}
        env['MANIMIND_POCKET_CHUNK_CACHE_KEY'] = hashlib.sha256(json.dumps(chunk_identity,sort_keys=True).encode()).hexdigest()
        env['MANIMIND_POCKET_CHUNK_CACHE_DIR'] = str(target.parent/'chunks')
        env['MANIMIND_POCKET_ATTEMPTS'] = str(attempts)
        env['MANIMIND_POCKET_GENERATION_REVISION'] = str(job.generation_revision)
        env['MANIMIND_POCKET_FORMULA_PHRASES'] = json.dumps(inputs['formula_phrases'], ensure_ascii=False)
        temporary_dir = target.parent / "tmp"
        temporary_dir.mkdir(exist_ok=True)
        env.update(TEMP=str(temporary_dir), TMP=str(temporary_dir))
        event_id=hashlib.sha256(f'{request_sha}:{os.getpid()}:{time.time_ns()}'.encode()).hexdigest()
        metrics={'phase':'failed','event_id':event_id,'request_sha256':request_sha,
                 'worker_runs':0,'model_generations':0,'chunk_cache_hits':0,'counts_known':True}
        _local_compute_event(job,{'phase':'started','event_id':event_id,'request_sha256':request_sha})
        from .execution_control import current_task, run_logged_process
        from .runtime_store import _write_json
        scope = current_task()
        session_dir = (Path(scope['plan'].runtime_layout.session_context_root)/scope['session_id']
                       if scope else target.parent)
        repair_path = session_dir/'audio-repair'/f'{request_sha}.json'
        repair = json.loads(repair_path.read_text(encoding='utf-8')) if repair_path.is_file() else {}
        local_round = repair.get('next_round',0)
        failed_groups=list(repair.get('failed_groups',[]))[-8:]
        if scope:
            env['MANIMIND_POCKET_STOP_FILE'] = str(scope['root']/'stop-requested')
        try:
            logs = []
            while True:
                chunk_budget = inputs['chunk_token_budgets'][local_round % len(inputs['chunk_token_budgets'])]
                env['MANIMIND_POCKET_SEED_OFFSET'] = str(local_round*attempts)
                env['MANIMIND_POCKET_FAILED_GROUPS'] = json.dumps(failed_groups,ensure_ascii=False)
                _write_json(repair_path,{'request_sha256':request_sha,'next_round':local_round+1,
                    'writer':'Pocket adapter','consumer_roles':['Pocket adapter','reviewer'],
                    'lifecycle':'current source/voice/policy request','invalidation':'request SHA changes',
                    'strategy':'balanced complete clauses; new seeds; boundary recheck',
                    'chunk_budget':chunk_budget,'failed_groups':failed_groups})
                env['MANIMIND_POCKET_CHUNK_TOKENS'] = str(chunk_budget)
                # Monotone round seeds cannot repeat a previous take. Do not
                # grow an environment variable with every failed local round.
                metrics['worker_runs']+=1
                previous_counts_known=metrics['counts_known']
                metrics['counts_known']=False
                result = run_logged_process([python, "-u", "-m", "manimind.pocket_worker", str(model_dir.resolve()),
                    str(reference.resolve()), str(text_path), str(pending)],
                    log_path=session_dir/'audio-repair'/f'{request_sha}.log',env=env,timeout=timeout,
                    stop_path=scope['root']/'stop-requested' if scope else None)
                result.stderr = result.stderr or ''
                failure_output = result.stdout+'\n'+result.stderr
                usage_line=next((line for line in result.stdout.splitlines() if line.startswith('MANIMIND_LOCAL_USAGE=')),None)
                if usage_line:
                    usage=json.loads(usage_line.split('=',1)[1])
                    for key in ('model_generations','chunk_cache_hits'):
                        metrics[key]+=usage[key]
                    metrics['counts_known']=previous_counts_known
                logs.append(f'CHUNK_BUDGET={chunk_budget}\n{result.stdout}\n{result.stderr}')
                with target.with_suffix('.generation.log').open('a',encoding='utf-8') as history:
                    history.write(logs[-1]+'\n');history.flush()
                logs=logs[-2:]  # Complete history stays on disk, diagnostics use recent rounds.
                if result.returncode == 0:
                    chunks_line = next((line for line in result.stdout.splitlines() if line.startswith('MANIMIND_CHUNKS=')),None)
                    if chunks_line is None:
                        raise RuntimeError('pocket_tts_chunk_evidence_missing')
                    with wave.open(str(pending),'rb') as current_wave:
                        if not any(current_wave.readframes(current_wave.getnframes())):
                            raise RuntimeError('pocket_tts_audio_silent')
                    chunks = json.loads(chunks_line.split('=',1)[1])
                    segment_check = inspect_wav(pending,inputs['text'],reference=calibration,chunks=chunks)
                    if segment_check['status']=='pass':
                        break
                    affected = {pair[key] for pair in segment_check.get('adjacent_checks',[]) if pair['status']=='block'
                                for key in ('from_chunk','to_chunk')}
                    if not affected:
                        affected = set(range(len(chunks)))
                    for index in affected:
                        chunk_name=hashlib.sha256((env['MANIMIND_POCKET_CHUNK_CACHE_KEY']+chunks[index]['text']).encode()).hexdigest()
                        cached = Path(env['MANIMIND_POCKET_CHUNK_CACHE_DIR'])/f'{chunk_name}.wav'
                        cached.unlink(missing_ok=True);cached.with_suffix('.json').unlink(missing_ok=True)
                    _local_compute_event(job,{'phase':'repair','scope':'complete_segment',
                        'round':local_round,'quality':segment_check,'targets':sorted(affected)})
                    failure_output += '\npocket_chunk_rate_drift'
                if not any(code in failure_output for code in ('pocket_chunk_quality_failed:',
                        'pocket_chunk_rate_drift','pocket_cached_delivery_drift')):
                    break
                diagnostic = pocket_failure_details('\n'.join(logs))
                if diagnostic.get('text'):
                    failed_groups=[text for text in failed_groups if text!=diagnostic['text']]
                    failed_groups=(failed_groups+[diagnostic['text']])[-8:]
                _local_compute_event(job,{'phase':'repair','round':local_round,'diagnostic':diagnostic,
                    'strategy':'repartition_and_new_seed','request_sha256':request_sha})
                print(f'[manimind] 本地配音自动返修第 {local_round+1} 轮',flush=True)
                local_round += 1
            if result.returncode != 0:
                diagnostic = pocket_failure_details('\n'.join(logs))
                if not diagnostic:
                    diagnostic['detail'] = failure_output[-1600:]
                diagnostic['log_path'] = str(target.with_suffix('.generation.log'))
                diagnostic['log_sha256'] = hashlib.sha256(target.with_suffix('.generation.log').read_bytes()).hexdigest()
                diagnostic['request_sha256'] = request_sha
                failure = RuntimeError('pocket_tts_generation_failed:' +
                    (','.join(diagnostic.get('issues', [])) or failure_output[-1600:]))
                failure.audio_diagnostic = diagnostic
                raise failure
            with wave.open(str(pending), "rb") as audio:
                if audio.getnchannels() != 1 or audio.getsampwidth() != 2 or audio.getnframes() <= 0:
                    raise RuntimeError("pocket_tts_requires_nonempty_mono_pcm16")
                sample_rate = audio.getframerate()
                frame_count = audio.getnframes()
                frames = audio.readframes(frame_count)
            if len(frames) != frame_count * 2:
                raise RuntimeError("pocket_tts_audio_truncated")
            import array

            samples = array.array("h", frames)
            if sys.byteorder != "little":
                samples.byteswap()
            rms = (sum(value * value for value in samples) / len(samples)) ** 0.5 / 32768
            if rms < 0.001:
                raise RuntimeError("pocket_tts_audio_silent")
            chunks_line = next((line for line in result.stdout.splitlines() if line.startswith("MANIMIND_CHUNKS=")), None)
            if chunks_line is None:
                raise RuntimeError("pocket_tts_chunk_evidence_missing")
            chunks = json.loads(chunks_line.split("=", 1)[1])
            quality = inspect_wav(pending, inputs["text"], reference=calibration, chunks=chunks)
            if quality["status"] != "pass":
                raise RuntimeError("pocket_tts_quality_failed:" + ",".join(quality["issues"]))
            pending.replace(target)
            with target.open("rb") as stream:
                wav_sha = hashlib.file_digest(stream, "sha256").hexdigest()
            receipt = {"schema_version": 1, "provider": "pocket_tts", "request_sha256": request_sha,
                       "chosen_chunk_tokens": chunk_budget,
                       "inputs": inputs, "wav_sha256": wav_sha, "sample_rate": sample_rate,
                       "duration_seconds": frame_count / sample_rate, "rms": rms,
                       "chunks": chunks, "audio_quality": quality,
                       "acceptance": "generated_not_listening_approved", "writer": "Pocket TTS adapter",
                       "consumers": ["timing", "reviewer", "finalize"], "lifecycle": "This exact local synthesis",
                       "invalidation": "Model, runtime, text, reference, cache version, audio or receipt changes"}
            with receipt_path.open("x", encoding="utf-8") as stream:
                json.dump(receipt, stream, ensure_ascii=False, indent=2)
            metrics['phase']='completed'
        finally:
            _local_compute_event(job,{**metrics,'elapsed_seconds':time.perf_counter()-started})
            text_path.unlink(missing_ok=True)
            pending.unlink(missing_ok=True)
        return str(target)


class ElevenLabsTTSAdapter:
    """通过官方文字转语音 API 获取 PCM，并缓存可审核的 WAV 与回执。"""

    def synthesize(self, job: TTSJob) -> str:
        api_key = os.environ.get("ELEVENLABS_API_KEY", "").strip()
        voice_id = os.environ.get("ELEVENLABS_VOICE_ID", "").strip()
        if not api_key:
            raise ValueError("missing_ELEVENLABS_API_KEY")
        if not voice_id or any(char not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-" for char in voice_id):
            raise ValueError("missing_or_invalid_ELEVENLABS_VOICE_ID")
        text = job.script_text.strip()
        if not text or len(text) > 10000:
            raise ValueError("elevenlabs_text_requires_1_to_10000_characters")
        speed = float(os.environ.get("ELEVENLABS_SPEED", "0.95"))
        timeout = float(os.environ.get("ELEVENLABS_TIMEOUT", "600"))
        if not 0.7 <= speed <= 1.2 or not 0 < timeout <= 3600:
            raise ValueError("invalid_elevenlabs_speed_or_timeout")
        suffix = '/with-timestamps' if job.complete_narration else ''
        endpoint = f"https://api.elevenlabs.io/v1/text-to-speech/{voice_id}{suffix}?output_format=pcm_24000"
        payload = {"text": text, "model_id": os.environ.get("ELEVENLABS_MODEL", "eleven_multilingual_v2"),
                   "voice_settings": {"speed": speed}}
        request_sha = hashlib.sha256(json.dumps(
            {"endpoint": endpoint, "request": payload,
             'generation_revision':job.generation_revision,
             "cache_version": os.environ.get("ELEVENLABS_CACHE_VERSION", "1")},
            sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
        target = Path(job.output_path).parent / "elevenlabs" / f"{request_sha}.wav"
        receipt_path = target.with_suffix(".receipt.json")
        if target.exists() or receipt_path.exists():
            if not target.is_file() or not receipt_path.is_file():
                raise RuntimeError("elevenlabs_cache_incomplete")
            receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
            with target.open("rb") as stream:
                actual_sha = hashlib.file_digest(stream, "sha256").hexdigest()
            if (receipt.get("request_sha256") != request_sha or receipt.get("request") != payload
                    or receipt.get("voice_id") != voice_id or receipt.get("wav_sha256") != actual_sha):
                raise RuntimeError("elevenlabs_cache_changed")
            return str(target)
        opener = urllib.request.build_opener(_NoSpeechRedirects())
        request = urllib.request.Request(endpoint, json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            {"Content-Type": "application/json", "xi-api-key": api_key})
        data, response = _audio_request(job, endpoint=endpoint, payload=payload, route='elevenlabs',
                                        opener=opener, request=request, timeout=timeout)
        alignment = None
        if job.complete_narration:
            if response['content_type'] != 'application/json':
                raise RuntimeError('elevenlabs_response_alignment_required')
            result = json.loads(data)
            data = base64.b64decode(result['audio_base64'], validate=True)
            alignment = result.get('alignment')
            if not isinstance(alignment, dict):
                raise RuntimeError('elevenlabs_response_alignment_required')
        elif response['content_type'] not in {"audio/pcm", "audio/x-pcm", "audio/raw", "application/octet-stream"}:
            raise RuntimeError("elevenlabs_response_not_pcm")
        request_id = response.get('id')
        if not data or len(data) % 2 or len(data) > 32 * 1024 * 1024:
            raise RuntimeError("elevenlabs_invalid_pcm_length")
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("xb") as stream:
            with wave.open(stream, "wb") as audio:
                audio.setnchannels(1)
                audio.setsampwidth(2)
                audio.setframerate(24000)
                audio.writeframes(data)
        with target.open("rb") as stream:
            wav_sha = hashlib.file_digest(stream, "sha256").hexdigest()
        receipt = {"schema_version": 1, "provider": "elevenlabs", "request_sha256": request_sha,
                   "request": payload, "voice_id": voice_id, "output_format": "pcm_24000",
                   "request_id": request_id, "wav_sha256": wav_sha,
                   "sample_rate": 24000, "duration_seconds": len(data) / 48000,
                   "acceptance": "generated_not_listening_approved",
                   "writer": "ElevenLabs TTS adapter", "consumers": ["reviewer", "timing", "finalize"],
                   "lifecycle": "This exact request and received WAV",
                   "invalidation": "Text, model, voice, speed, cache version, audio or receipt changes"}
        if job.complete_narration:
            receipt.update(synthesis_scope='complete_narration', alignment=alignment)
        with receipt_path.open("x", encoding="utf-8") as stream:
            json.dump(receipt, stream, ensure_ascii=False, indent=2)
        return str(target)


class RemoteSpeechTTSAdapter:
    """通过 HTTPS 或已有私有隧道取回 WAV，按请求指纹保存不可变回执。"""

    def synthesize(self, job: TTSJob) -> str:
        if job.complete_narration and len(job.script_text.strip()) > 600:
            raise RuntimeError('tts_complete_narration_unsupported:remote_speech:当前服务限制600字，不允许拆分整稿请求')
        base_url = os.environ.get("MANIMIND_SPEECH_BASE_URL", "http://127.0.0.1:17666").rstrip("/")
        url = urllib.parse.urlsplit(base_url)
        if (not url.hostname or url.username or url.password or url.query or url.fragment
                or not (url.scheme == "https" or (url.scheme == "http"
                    and url.hostname in {"127.0.0.1", "localhost", "::1"}))):
            raise ValueError("speech_requires_https_or_loopback_tunnel")
        token_path = os.environ.get("MANIMIND_SPEECH_TOKEN_FILE", "").strip()
        if not token_path:
            raise ValueError("missing_MANIMIND_SPEECH_TOKEN_FILE")
        token = Path(token_path).read_text(encoding="utf-8").strip()
        if len(token) < 32 or any(char.isspace() for char in token):
            raise ValueError("invalid_speech_token")
        voice = job.voice
        if voice in {"default", "neutral"}:
            voice = os.environ.get("MANIMIND_SPEECH_VOICE", "Uncle_Fu")
        language = ("Chinese" if job.language.lower().startswith("zh") else
                    "English" if job.language.lower().startswith("en") else "Auto")
        text = job.script_text.strip()
        if not text:
            raise ValueError("speech_text_empty")
        requests = []
        for piece in split_remote_text(text):
            requests.append({"model": os.environ.get("MANIMIND_SPEECH_MODEL", "qwen3-tts-1.7b-customvoice"),
                             "input": piece, "voice": voice, "language": language,
                             "instructions": job.instructions or os.environ.get("MANIMIND_SPEECH_INSTRUCTIONS", ""),
                             "response_format": "wav"})
        cache_version = os.environ.get("MANIMIND_SPEECH_CACHE_VERSION", "1")
        request_sha = hashlib.sha256(json.dumps({"endpoint": base_url, "cache_version": cache_version, "requests": requests,
                                                'generation_revision':job.generation_revision},
                                    sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
        target = Path(job.output_path).parent / "remote-speech" / f"{request_sha}.wav"
        receipt_path = target.with_suffix(".receipt.json")
        if target.exists() or receipt_path.exists():
            if not target.is_file() or not receipt_path.is_file():
                raise RuntimeError("speech_cache_incomplete")
            receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
            with target.open("rb") as handle:
                actual_sha = hashlib.file_digest(handle, "sha256").hexdigest()
            if (receipt.get("request_sha256") != request_sha or receipt.get("requests") != requests
                    or receipt.get("wav_sha256") != actual_sha):
                raise RuntimeError("speech_cache_changed")
            return str(target)
        timeout = float(os.environ.get("MANIMIND_SPEECH_TIMEOUT", "600"))
        if not 0 < timeout <= 3600:
            raise ValueError("invalid_speech_timeout")
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoSpeechRedirects())
        frames, server_receipts, audio_format = [], [], None
        for payload in requests:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            request = urllib.request.Request(base_url + "/v1/audio/speech", body,
                {"Content-Type": "application/json", "Authorization": "Bearer " + token})
            data, response = _audio_request(job, endpoint=base_url + '/v1/audio/speech', payload=payload,
                                            route='remote_speech', opener=opener, request=request, timeout=timeout)
            if response['content_type'] != 'audio/wav':
                raise RuntimeError('speech_response_not_wav')
            headers = {key.lower(): value for key, value in response['headers'].items()}
            if headers.get('x-audio-sha256') != hashlib.sha256(data).hexdigest():
                raise RuntimeError('speech_response_hash_mismatch')
            server_receipts.append({key: headers.get(key.lower())
                for key in ('X-Request-ID', 'X-Audio-SHA256', 'X-Synthesis-Seconds', 'X-Cache-Hit')})
            with wave.open(io.BytesIO(data)) as audio:
                current = (audio.getnchannels(), audio.getsampwidth(), audio.getframerate())
                if current[:2] != (1, 2) or audio.getnframes() <= 0:
                    raise RuntimeError("speech_requires_nonempty_mono_pcm16")
                if audio_format is not None and audio_format != current:
                    raise RuntimeError("speech_audio_format_changed")
                audio_format = current
                chunk = audio.readframes(audio.getnframes())
                if len(chunk) != audio.getnframes() * 2:
                    raise RuntimeError("speech_audio_truncated")
                frames.append(chunk)
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("xb") as stream:
            with wave.open(stream, "wb") as audio:
                audio.setnchannels(audio_format[0])
                audio.setsampwidth(audio_format[1])
                audio.setframerate(audio_format[2])
                for chunk in frames:
                    audio.writeframes(chunk)
        with target.open("rb") as handle:
            wav_sha = hashlib.file_digest(handle, "sha256").hexdigest()
        receipt = {"schema_version": 1, "request_sha256": request_sha, "requests": requests,
                   "cache_version": cache_version,
                   "wav_sha256": wav_sha, "sample_rate": audio_format[2],
                   "duration_seconds": sum(map(len, frames)) / (2 * audio_format[2]),
                   "server": server_receipts, "acceptance": "generated_not_listening_approved",
                   'chunks': [{'text': request['input'], 'sample_count': len(chunk)//2,
                               'sample_rate': audio_format[2], 'duration_seconds': len(chunk)/(2*audio_format[2])}
                              for request, chunk in zip(requests, frames)],
                   "writer": "remote speech adapter", "consumers": ["reviewer", "timing", "finalize"],
                   "lifecycle": "This exact request and received WAV",
                   "invalidation": "Text, voice, model, parameters, audio or receipt changes"}
        with receipt_path.open("x", encoding="utf-8") as stream:
            json.dump(receipt, stream, ensure_ascii=False, indent=2)
        return str(target)


class F5TTSAdapter:
    """项目内固定参考音频的 F5-TTS 适配器。"""

    def __init__(
        self,
        *,
        model: str = "F5TTS_v1_Base",
        python_exe: str | None = None,
        device: str = "cpu",
        remove_silence: bool = False,
        runner_path: str | None = None,
    ) -> None:
        self.model = model
        self.python_exe = python_exe or sys.executable
        self.device = device
        self.remove_silence = remove_silence
        self.runner_path = runner_path

    def _repo_root(self) -> Path:
        return Path(__file__).resolve().parents[2]

    def _voice_dir(self, project_id: str) -> Path:
        return self._repo_root() / "runtime" / "projects" / project_id / "voice"

    def _reference_audio(self, project_id: str) -> Path:
        configured = os.environ.get("MANIMIND_F5_REFERENCE_AUDIO", "").strip()
        if configured:
            return Path(configured)
        return self._voice_dir(project_id) / "selena_reference.m4a"

    def _reference_text(self, reference_audio: Path) -> str:
        configured = os.environ.get("MANIMIND_F5_REFERENCE_TEXT", "").strip()
        if configured:
            return configured
        configured_file = os.environ.get("MANIMIND_F5_REFERENCE_TEXT_FILE", "").strip()
        if configured_file:
            text_path = Path(configured_file)
        else:
            text_path = reference_audio.with_suffix(".txt")
        if text_path.exists():
            return text_path.read_text(encoding="utf-8").strip()
        return ""

    def _cache_root(self, project_id: str) -> Path:
        configured = os.environ.get("MANIMIND_F5_HF_CACHE_ROOT", "").strip()
        if configured:
            return Path(configured)
        return self._voice_dir(project_id) / "hf-cache"

    def _runner(self) -> Path:
        configured = self.runner_path or os.environ.get("MANIMIND_F5_RUNNER_PATH", "").strip()
        if configured:
            return Path(configured)
        return self._repo_root() / "scripts" / "f5_tts_generate.py"

    def _run_with_live_output(
        self,
        *,
        command: list[str],
        env: dict[str, str],
    ) -> tuple[int, str]:
        proc = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
        )
        lines: list[str] = []
        if proc.stdout is not None:
            for line in proc.stdout:
                text = line.rstrip("\r\n")
                if text:
                    print(f"[f5_tts] {text}", file=sys.stderr, flush=True)
                    lines.append(text)
                    if len(lines) > 500:
                        lines = lines[-500:]
        proc.wait()
        return proc.returncode, "\n".join(lines)

    def synthesize(self, job: TTSJob) -> str:
        target = Path(job.output_path)
        if target.suffix.lower() != ".wav":
            target = target.with_suffix(".wav")
        target.parent.mkdir(parents=True, exist_ok=True)

        if job.complete_narration:
            raise RuntimeError('tts_complete_narration_unsupported:f5_tts:当前适配器会拆批生成，不能用于整稿连续配音')
        reference_audio = self._reference_audio(job.project_id)
        if not reference_audio.exists():
            raise RuntimeError(f"f5_reference_audio_not_found:{reference_audio}")

        runner = self._runner()
        if not runner.exists():
            raise RuntimeError(f"f5_runner_not_found:{runner}")

        cache_root = self._cache_root(job.project_id)
        cache_root.mkdir(parents=True, exist_ok=True)
        gen_file = target.with_suffix(".txt")
        gen_file.write_text(job.script_text, encoding="utf-8")

        command = [
            self.python_exe,
            str(runner),
            "--model",
            self.model,
            "--ref-audio",
            str(reference_audio),
            "--gen-file",
            str(gen_file),
            "--output",
            str(target),
            "--hf-cache-root",
            str(cache_root),
            "--device",
            self.device,
        ]
        ref_min_seconds = os.environ.get("MANIMIND_F5_REF_MIN_SECONDS", "").strip()
        if ref_min_seconds:
            command.extend(["--ref-min-seconds", ref_min_seconds])
        max_total_seconds = os.environ.get("MANIMIND_F5_MAX_TOTAL_SECONDS", "").strip()
        if max_total_seconds:
            command.extend(["--max-total-seconds", max_total_seconds])
        reference_text = self._reference_text(reference_audio)
        if reference_text:
            command.extend(["--ref-text", reference_text])
        if self.remove_silence:
            command.append("--remove-silence")

        env = os.environ.copy()
        env.setdefault("HF_HOME", str(cache_root))
        env.setdefault("HUGGINGFACE_HUB_CACHE", str(cache_root / "hub"))
        env.setdefault("TRANSFORMERS_CACHE", str(cache_root / "transformers"))
        live_log = os.environ.get("MANIMIND_F5_LIVE_LOG", "1").strip().lower()
        if live_log in {"0", "false", "off", "no"}:
            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
            )
            return_code = result.returncode
            raw_output = result.stderr.strip() or result.stdout.strip() or ""
        else:
            return_code, raw_output = self._run_with_live_output(command=command, env=env)

        if return_code != 0:
            if len(raw_output) > 1600:
                raw_output = raw_output[-1600:]
            raise RuntimeError(
                "tts_f5_failed:"
                + (raw_output or "unknown")
            )
        if not target.exists():
            raise RuntimeError(f"tts_output_not_found:{target}")
        return str(target)


def build_tts_adapter(provider: str = "noop") -> TTSAdapter:
    """构建 TTS 适配器。"""
    normalized = provider.strip().lower()
    if normalized == "noop":
        return NoopTTSAdapter()
    if normalized in {"powershell", "powershell_sapi", "sapi"}:
        return PowerShellSapiTTSAdapter()
    if normalized == "command":
        template = os.environ.get("MANIMIND_TTS_COMMAND", "").strip()
        if not template:
            raise ValueError("missing_MANIMIND_TTS_COMMAND")
        return CommandTTSAdapter(template)
    if normalized == "remote_speech":
        return RemoteSpeechTTSAdapter()
    if normalized == "elevenlabs":
        return ElevenLabsTTSAdapter()
    if normalized == "pocket_tts":
        return PocketTTSAdapter()
    if normalized == 'vibevoice':
        return VibeVoiceTTSAdapter()
    if normalized in {"f5_tts", "f5-tts", "f5"}:
        return F5TTSAdapter(
            model=os.environ.get("MANIMIND_F5_MODEL", "F5TTS_v1_Base").strip()
            or "F5TTS_v1_Base",
            python_exe=os.environ.get("MANIMIND_F5_PYTHON_EXE", "").strip() or None,
            device=os.environ.get("MANIMIND_F5_DEVICE", "cpu").strip() or "cpu",
            remove_silence=os.environ.get("MANIMIND_F5_REMOVE_SILENCE", "").strip().lower()
            in {"1", "true", "yes", "on"},
            runner_path=os.environ.get("MANIMIND_F5_RUNNER_PATH", "").strip() or None,
        )
    raise ValueError(f"unsupported_tts_provider: {provider}")
