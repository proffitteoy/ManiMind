"""TTS 适配层测试。"""

from pathlib import Path
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import threading
import urllib.error
import wave

import pytest

from manimind.tts import TTSJob, build_tts_adapter


def test_noop_tts_writes_placeholder(tmp_path: Path) -> None:
    adapter = build_tts_adapter("noop")
    output = adapter.synthesize(
        TTSJob(
            project_id="demo",
            script_text="hello tts",
            output_path=str(tmp_path / "voice.txt"),
            voice="neutral",
            language="zh-CN",
        )
    )
    path = Path(output)
    assert path.exists()
    assert "hello tts" in path.read_text(encoding="utf-8")


@pytest.fixture
def speech_endpoint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(16000)
        audio.writeframes(b"\0\0" * 160)
    data = buffer.getvalue()
    state = {"requests": [], "mode": "ok"}
    token = "local-test-private-token-0000000000000000"

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            assert self.headers.get("Authorization") == "Bearer " + token
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            state["requests"].append(payload)
            if state["mode"] == "redirect":
                self.send_response(302)
                self.send_header("Location", "/redirected")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json" if state["mode"] == "json" else "audio/wav")
            self.send_header("X-Audio-SHA256", "bad" if state["mode"] == "hash" else hashlib.sha256(data).hexdigest())
            self.send_header("X-Request-ID", "fake-model-receipt")
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    token_path = tmp_path / "private-token.txt"
    token_path.write_text(token, encoding="utf-8")
    monkeypatch.setenv("MANIMIND_SPEECH_BASE_URL", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setenv("MANIMIND_SPEECH_TOKEN_FILE", str(token_path))
    yield state
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


def test_remote_speech_downloads_chunks_and_reuses_verified_cache(speech_endpoint, tmp_path: Path) -> None:
    job = TTSJob(project_id="demo", script_text="这是完整的一句话。" * 90, output_path=str(tmp_path / "voice.wav"))
    adapter = build_tts_adapter("remote_speech")
    output = Path(adapter.synthesize(job))
    requests = speech_endpoint["requests"]
    assert len(requests) >= 2
    assert all(0 < len(request["input"]) <= 600 for request in requests)
    assert "".join(request["input"] for request in requests) == job.script_text
    with wave.open(str(output)) as audio:
        assert audio.getnframes() == 160 * len(requests)
    count = len(requests)
    assert adapter.synthesize(job) == str(output)
    assert len(requests) == count
    receipt = json.loads(output.with_suffix(".receipt.json").read_text(encoding="utf-8"))
    assert receipt["acceptance"] == "generated_not_listening_approved"
    assert "Authorization" not in json.dumps(receipt)
    output.write_bytes(output.read_bytes() + b"changed")
    with pytest.raises(RuntimeError, match="speech_cache_changed"):
        adapter.synthesize(job)


@pytest.mark.parametrize("mode,error", [("json", "speech_response_not_wav"), ("hash", "speech_response_hash_mismatch")])
def test_remote_speech_refuses_invalid_response(speech_endpoint, tmp_path: Path, mode: str, error: str) -> None:
    speech_endpoint["mode"] = mode
    with pytest.raises(RuntimeError, match=error):
        build_tts_adapter("remote_speech").synthesize(TTSJob("demo", "hello", str(tmp_path / "voice.wav")))
    assert not list(tmp_path.rglob("*.wav"))


def test_remote_speech_does_not_follow_redirects(speech_endpoint, tmp_path: Path) -> None:
    speech_endpoint["mode"] = "redirect"
    with pytest.raises(urllib.error.HTTPError):
        build_tts_adapter("remote_speech").synthesize(TTSJob("demo", "hello", str(tmp_path / "voice.wav")))
    assert len(speech_endpoint["requests"]) == 1


def test_remote_speech_rejects_unprotected_http(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MANIMIND_SPEECH_BASE_URL", "http://192.0.2.1:8766")
    with pytest.raises(ValueError, match="speech_requires_https_or_loopback_tunnel"):
        build_tts_adapter("remote_speech").synthesize(TTSJob("demo", "hello", str(tmp_path / "voice.wav")))


def test_remote_speech_cache_version_regenerates_without_overwriting(
    speech_endpoint, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = build_tts_adapter("remote_speech")
    job = TTSJob("demo", "hello", str(tmp_path / "voice.wav"))
    first = adapter.synthesize(job)
    monkeypatch.setenv("MANIMIND_SPEECH_CACHE_VERSION", "new-weights")
    second = adapter.synthesize(job)
    assert first != second and Path(first).is_file() and Path(second).is_file()
    assert len(speech_endpoint["requests"]) == 2
