"""远程声音服务协议测试：使用假模型，不加载权重或 GPU。"""

import hashlib
import io
import wave

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi.testclient import TestClient

from manimind.speech_service import MODEL, SpeechEngine, create_app


def test_speech_service_authentication_and_reproducible_cache(tmp_path) -> None:
    stream = io.BytesIO()
    with wave.open(stream, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(16000)
        audio.writeframes(b"\0\0" * 160)
    data = stream.getvalue()

    class Backend:
        manifest = {"model": "fake", "weights": "test-only"}
        calls = 0

        def generate(self, _payload):
            self.calls += 1
            return data

    backend = Backend()
    token = "local-test-private-token-0000000000000000"
    client = TestClient(create_app(SpeechEngine(backend, tmp_path), token))
    assert client.get("/health").status_code == 401
    headers = {"Authorization": "Bearer " + token}
    payload = {"input": "hello", "model": MODEL, "voice": "Uncle_Fu", "language": "English"}
    response = client.post("/v1/audio/speech", json=payload, headers=headers)
    assert response.status_code == 200
    assert response.content == data
    assert response.headers["X-Audio-SHA256"] == hashlib.sha256(data).hexdigest()
    again = client.post("/v1/audio/speech", json=payload, headers=headers)
    assert again.headers["X-Cache-Hit"] == "1" and backend.calls == 1
    assert client.get("/health", headers=headers).status_code == 200
