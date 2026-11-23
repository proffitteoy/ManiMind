"""TTS 适配层：本地、命令、F5 与远程声音服务。"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import io
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import urllib.parse
import urllib.request
import wave
from typing import Protocol


@dataclass(slots=True)
class TTSJob:
    project_id: str
    script_text: str
    output_path: str
    voice: str = "neutral"
    language: str = "zh-CN"


class TTSAdapter(Protocol):
    def synthesize(self, job: TTSJob) -> str:
        """执行 TTS 并返回产物路径。"""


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


class _NoSpeechRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class RemoteSpeechTTSAdapter:
    """通过 HTTPS 或已有私有隧道取回 WAV，按请求指纹保存不可变回执。"""

    def synthesize(self, job: TTSJob) -> str:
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
        while text:
            end = min(len(text), 600)
            if end < len(text):
                boundary = max(text.rfind(mark, 0, end) for mark in "。！？；\n.!?; ")
                if boundary > 300:
                    end = boundary + 1
            requests.append({"model": os.environ.get("MANIMIND_SPEECH_MODEL", "qwen3-tts-1.7b-customvoice"),
                             "input": text[:end], "voice": voice, "language": language,
                             "instructions": os.environ.get("MANIMIND_SPEECH_INSTRUCTIONS", ""),
                             "response_format": "wav"})
            text = text[end:]
        cache_version = os.environ.get("MANIMIND_SPEECH_CACHE_VERSION", "1")
        request_sha = hashlib.sha256(json.dumps({"endpoint": base_url, "cache_version": cache_version, "requests": requests},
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
            with opener.open(request, timeout=timeout) as response:
                if response.headers.get_content_type() != "audio/wav":
                    raise RuntimeError("speech_response_not_wav")
                data = response.read(32 * 1024 * 1024 + 1)
                if len(data) > 32 * 1024 * 1024:
                    raise RuntimeError("speech_response_too_large")
                sha = hashlib.sha256(data).hexdigest()
                if response.headers.get("X-Audio-SHA256") != sha:
                    raise RuntimeError("speech_response_hash_mismatch")
                server_receipts.append({key: response.headers.get(key)
                    for key in ("X-Request-ID", "X-Audio-SHA256", "X-Synthesis-Seconds", "X-Cache-Hit")})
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
