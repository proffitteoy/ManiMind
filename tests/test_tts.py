"""TTS 适配层测试。"""

from pathlib import Path
from email.message import Message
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
            if state["mode"] == "quota":
                self.send_response(429)
                self.send_header("Retry-After", "0")
                self.end_headers()
                self.wfile.write(b'{"error":{"code":"insufficient_quota"}}')
                return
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


def test_remote_speech_does_not_retry_exhausted_quota(speech_endpoint, tmp_path):
    speech_endpoint["mode"] = "quota"
    with pytest.raises(urllib.error.HTTPError) as error:
        build_tts_adapter("remote_speech").synthesize(TTSJob("demo", "hello", str(tmp_path / "voice.wav")))
    assert len(speech_endpoint["requests"]) == 1
    assert error.value.metadata["provider_error_kind"] == "quota"
    assert error.value.metadata["retry_after_seconds"] == 0
    assert error.value.rejected and not error.value.retryable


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


@pytest.fixture
def elevenlabs_response(monkeypatch: pytest.MonkeyPatch):
    from production_fixtures import install_prosody
    install_prosody(monkeypatch)
    monkeypatch.setenv('MANIMIND_AUDIO_TRANSCRIPT_COMMAND','["offline-fixture", "{audio}", "{output}"]')
    def prepare(plan, session_id, rows, cfg=None):
        from manimind.artifact_store import write_json
        result = [{**row, 'spoken_text': row['narration']} for row in rows]
        write_json(Path(plan.runtime_layout.project_context_dir) / 'spoken-narration.json',
                   {'status': 'pass', 'candidate': {'full_spoken_text': ''.join(row['spoken_text'] for row in result)}})
        return result
    monkeypatch.setattr('manimind.stages.audio.prepare_spoken_narration', prepare)
    state = {"requests": [], "data": b"\0\0" * 240, "content_type": "audio/pcm"}
    monkeypatch.setenv("ELEVENLABS_API_KEY", "test-elevenlabs-key")
    monkeypatch.setenv("ELEVENLABS_VOICE_ID", "testNarrator")

    class Response(io.BytesIO):
        def __init__(self):
            super().__init__(state["data"])
            self.headers = Message()
            self.headers["Content-Type"] = state["content_type"]
            self.headers["request-id"] = "test-request-id"

    class Opener:
        def open(self, request, timeout):
            assert request.get_header("Xi-api-key") == "test-elevenlabs-key"
            assert request.full_url == state.get('url', "https://api.elevenlabs.io/v1/text-to-speech/testNarrator?output_format=pcm_24000")
            assert 0 < timeout <= 3600
            state["requests"].append(json.loads(request.data))
            return Response()

    monkeypatch.setattr("manimind.tts.urllib.request.build_opener", lambda *_args: Opener())
    return state


def test_elevenlabs_pcm_becomes_wav_and_cache_avoids_repeat_billing(elevenlabs_response, tmp_path: Path) -> None:
    from manimind.executor import _get_audio_duration

    job = TTSJob("demo", "从拓扑角度理解语音。", str(tmp_path / "voice.wav"))
    adapter = build_tts_adapter("elevenlabs")
    output = Path(adapter.synthesize(job))
    with wave.open(str(output)) as audio:
        assert (audio.getnchannels(), audio.getsampwidth(), audio.getframerate()) == (1, 2, 24000)
        assert audio.getnframes() == 240
    assert _get_audio_duration(output) == pytest.approx(0.01)
    assert adapter.synthesize(job) == str(output)
    assert len(elevenlabs_response["requests"]) == 1
    assert elevenlabs_response["requests"][0]["text"] == job.script_text
    receipt_text = output.with_suffix(".receipt.json").read_text(encoding="utf-8")
    receipt = json.loads(receipt_text)
    assert receipt["request_id"] == "test-request-id"
    assert receipt["acceptance"] == "generated_not_listening_approved"
    assert "test-elevenlabs-key" not in receipt_text
    output.write_bytes(output.read_bytes() + b"changed")
    with pytest.raises(RuntimeError, match="elevenlabs_cache_changed"):
        adapter.synthesize(job)
    assert len(elevenlabs_response["requests"]) == 1


@pytest.mark.parametrize("content_type,data,error", [
    ("application/json", b'{"error":"quota"}', "elevenlabs_response_not_pcm"),
    ("audio/pcm", b"", "elevenlabs_invalid_pcm_length"),
    ("audio/pcm", b"odd", "elevenlabs_invalid_pcm_length"),
])
def test_elevenlabs_rejects_non_audio_or_truncated_pcm(elevenlabs_response, tmp_path, content_type, data, error):
    elevenlabs_response.update(content_type=content_type, data=data)
    with pytest.raises(RuntimeError, match=error):
        build_tts_adapter("elevenlabs").synthesize(TTSJob("demo", "hello", str(tmp_path / "voice.wav")))
    assert not list(tmp_path.rglob("*.wav"))


def test_elevenlabs_failure_blocks_pre_visual_timing(elevenlabs_response, monkeypatch, tmp_path):
    from types import SimpleNamespace
    from manimind.stages.audio import synthesize_and_build_timing

    monkeypatch.setenv("MANIMIND_TTS_PROVIDER", "elevenlabs")
    monkeypatch.delenv("ELEVENLABS_API_KEY")
    plan = SimpleNamespace(project_id="demo", runtime_layout=SimpleNamespace(
        output_dir=str(tmp_path / "outputs"), project_context_dir=str(tmp_path / "context")))
    with pytest.raises(RuntimeError, match="remote_tts_failed"):
        synthesize_and_build_timing(plan=plan, session_id="test",
            storyboard_outline=[{"segment_id": "seg-1", "narration_text": "hello"}],
            handoff_notes={}, cfg=None)
    assert not (tmp_path / "context" / "timing_manifest.json").exists()


@pytest.fixture
def pocket_runtime(tmp_path, monkeypatch):
    from types import SimpleNamespace

    python = tmp_path / "python.exe"
    python.write_bytes(b"test interpreter")
    model = tmp_path / "model"
    model.mkdir()
    for name in ("demo.py", "tn.py", "config.yaml", "tokenizer.model", "model_int8.pt"):
        (model / name).write_bytes(b"reviewed test bundle")
    reference = tmp_path / "reference.wav"
    from production_fixtures import write_voice
    write_voice(reference, "声音有结构。")
    monkeypatch.setenv("MANIMIND_POCKET_PYTHON", str(python))
    monkeypatch.setenv("MANIMIND_POCKET_MODEL_DIR", str(model))
    monkeypatch.setenv("MANIMIND_POCKET_REFERENCE_AUDIO", str(reference))
    state = {"generations": 0, "mode": "ok", "reference": reference}

    def run(command, **kwargs):
        if 'importlib.metadata' in command[2]:
            return SimpleNamespace(stdout=json.dumps({"pocket-tts": "3.0.2", "torch": "test", "wetext": "test"}))
        state["generations"] += 1
        assert kwargs["env"]["HF_HUB_OFFLINE"] == "1"
        assert kwargs["env"]["TORCH_FORCE_WEIGHTS_ONLY_LOAD"] == "1"
        assert Path(command[-2]).read_text(encoding="utf-8") == "声音有结构。"
        if state["mode"] == "failed":
            return SimpleNamespace(returncode=1, stdout="", stderr="local inference failed")
        with wave.open(command[-1], "wb") as audio:
            audio.setnchannels(1)
            audio.setsampwidth(2)
            audio.setframerate(24000)
            audio.writeframes(b"\0\0" * 240)
        if state['mode']!='silent':
            write_voice(command[-1],"声音有结构。")
        chunks=[{'text':'声音有结构。','duration_seconds':1.25}]
        return SimpleNamespace(returncode=0, stdout="MANIMIND_CHUNKS="+json.dumps(chunks)+
            '\nMANIMIND_LOCAL_USAGE='+json.dumps({'model_generations':1,'chunk_cache_hits':0,'elapsed_seconds':.1}), stderr="")

    monkeypatch.setattr("manimind.tts.subprocess.run", run)
    monkeypatch.setattr("manimind.execution_control.run_logged_process", run)
    return state


def test_pocket_tts_reuses_cache_and_invalidates_changed_reference(pocket_runtime, tmp_path):
    job = TTSJob("demo", "声音有结构。", str(tmp_path / "audio" / "voice.wav"))
    adapter = build_tts_adapter("pocket_tts")
    first = Path(adapter.synthesize(job))
    assert adapter.synthesize(job) == str(first)
    assert pocket_runtime["generations"] == 1
    receipt = json.loads(first.with_suffix(".receipt.json").read_text(encoding="utf-8"))
    assert receipt["duration_seconds"] == pytest.approx(1.25)
    assert receipt["acceptance"] == "generated_not_listening_approved"
    events=[json.loads(line) for line in (tmp_path/'audio/local-compute.jsonl').read_text(encoding='utf-8').splitlines()]
    assert [e['phase'] for e in events]==['started','completed','cache_hit']
    assert events[1]['model_generations']==1 and events[1]['counts_known']
    assert events[1]['elapsed_seconds']>=0 and events[2]['model_generations']==0
    assert not list(tmp_path.rglob('request-ledger.sqlite3'))
    from production_fixtures import write_voice
    write_voice(pocket_runtime["reference"],"声音有结构。",pitch=230)
    second = Path(adapter.synthesize(job))
    assert second != first and first.is_file() and second.is_file()
    assert pocket_runtime["generations"] == 2
    second.write_bytes(second.read_bytes() + b"changed")
    with pytest.raises(RuntimeError, match="pocket_tts_cache_changed"):
        adapter.synthesize(job)
    assert pocket_runtime["generations"] == 2


@pytest.mark.parametrize("mode,error", [("silent", "pocket_tts_audio_silent"), ("failed", "pocket_tts_generation_failed")])
def test_pocket_tts_failure_cannot_become_timing(pocket_runtime, monkeypatch, tmp_path, mode, error):
    from types import SimpleNamespace
    from manimind.stages.audio import synthesize_and_build_timing

    pocket_runtime["mode"] = mode
    with pytest.raises(RuntimeError, match=error):
        build_tts_adapter("pocket_tts").synthesize(TTSJob("demo", "声音有结构。", str(tmp_path / "failed" / "voice.wav")))
    monkeypatch.setenv("MANIMIND_TTS_PROVIDER", "pocket_tts")
    plan = SimpleNamespace(project_id="demo", runtime_layout=SimpleNamespace(
        output_dir=str(tmp_path / "outputs"), project_context_dir=str(tmp_path / "context")))
    with pytest.raises(RuntimeError, match="pocket_tts_failed"):
        synthesize_and_build_timing(plan=plan, session_id="test",
            storyboard_outline=[{"segment_id": "seg-1", "narration_text": "声音有结构。"}], handoff_notes={}, cfg=None)
    assert not (tmp_path / "context" / "timing_manifest.json").exists()
    assert not list(tmp_path.rglob("*.pending.wav"))


def test_pocket_pronunciation_frontend_keeps_written_script_and_word_boundaries():
    from manimind.tts import pocket_spoken_text
    original='1966 年，Mark Kac 问。TDE 与 matrix 的 d。'
    spoken=pocket_spoken_text(original,{'Mark Kac':'马克·卡茨','TDE':'提迪伊','d':'迪'})
    assert original=='1966 年，Mark Kac 问。TDE 与 matrix 的 d。'
    assert '一九六六年，马克卡茨问' in spoken
    assert '提迪伊' in spoken and 'matrix' in spoken and '迪。' in spoken
    compound = pocket_spoken_text('MP——STFT–CNN-16', {'MP':'最大持续', 'STFT':'艾丝提艾弗提', 'CNN-16':'西恩恩十六'})
    assert compound == '最大持续，艾丝提艾弗提，西恩恩十六'


def test_pocket_groups_short_clauses_without_splitting_words():
    from types import SimpleNamespace
    from manimind.pocket_worker import _generation_pieces

    clauses = ['给定一个点云和距离阈值，', '里普斯复形先连边，再填三角形；',
               '距离阈值越大，复形越满。', '长寿命本身不等于统计显著性。']
    demo = SimpleNamespace(_split_for_generation=lambda model, text, **kw: [text],
                           _tok_len=lambda model, text: len(text))
    grouped = _generation_pieces(demo, None, ''.join(clauses))
    assert ''.join(grouped) == ''.join(clauses)
    assert all(16 <= len(piece) <= 32 for piece in grouped)


def test_pocket_pronounces_observed_math_and_names_before_number_normalization():
    from manimind.tts import pocket_spoken_text

    pronunciations = json.loads((Path(__file__).resolve().parents[1] /
        'configs/speech-pronunciation.json').read_text(encoding='utf-8'))
    original = 'Kac、Klein 瓶、R⁹、Betti-2、第一 Betti 数、H1、Tree、SVM、KNN、sin t、cos t。'
    spoken = pocket_spoken_text(original, pronunciations)
    assert spoken == '卡茨、克莱因瓶、九维实数空间、贝蒂二、第一贝蒂数、一维同调、决策树、支持向量机、近邻分类器、正弦提、余弦提。'
    assert original.startswith('Kac、Klein 瓶、R⁹、Betti-2')
    assert pocket_spoken_text('Betti-2、-2、Kac Kacian', pronunciations) == '贝蒂二、-2、卡茨 Kacian'


@pytest.mark.parametrize('brackets', [('(', ')'), ('（', '）'), ('[', ']')])
def test_pocket_keeps_parameter_commas_inside_one_generation_piece(brackets):
    from types import SimpleNamespace
    from manimind.pocket_worker import _generation_pieces

    left, right = brackets
    expression = f'艾克斯{left}三百，三十{right}'
    text = f'支持三圆候选模型：一个主圆加两个次级圆；{expression}只剩主圆；后面继续解释参数的选择。'
    demo = SimpleNamespace(_split_for_generation=lambda model, text, **kw: [text],
                           _tok_len=lambda model, text: len(text))
    pieces = _generation_pieces(demo, None, text)
    assert ''.join(pieces) == text
    assert all(len(piece) <= 32 for piece in pieces)
    assert any(expression in piece for piece in pieces)


def test_repeatedly_failed_group_changes_its_clause_boundaries(monkeypatch):
    from types import SimpleNamespace
    from manimind.pocket_worker import _generation_pieces
    demo=SimpleNamespace(_split_for_generation=lambda model,text,**kw:[text],
                         _tok_len=lambda model,text:len(text))
    text='先建立一个具体的几何对象，再改变它的尺度并观察连边，最后比较洞出现与消失的过程。'
    initial=_generation_pieces(demo,None,text)
    monkeypatch.setenv('MANIMIND_POCKET_FAILED_GROUPS',json.dumps([initial[0]],ensure_ascii=False))
    repaired=_generation_pieces(demo,None,text)
    assert initial[0] not in repaired and repaired!=initial
    assert ''.join(repaired)==text and all(len(piece)<=32 for piece in repaired)


def test_pocket_repartitions_only_quality_failures_with_a_bound(pocket_runtime, monkeypatch, tmp_path):
    from types import SimpleNamespace
    from manimind import tts
    original_run = tts.subprocess.run
    budgets = []

    def run(command, **kwargs):
        if 'importlib.metadata' in command[2]:
            return original_run(command, **kwargs)
        budgets.append(kwargs['env']['MANIMIND_POCKET_CHUNK_TOKENS'])
        if len(budgets) == 1:
            return SimpleNamespace(returncode=1, stdout='', stderr='pocket_chunk_quality_failed:1')
        return original_run(command, **kwargs)

    monkeypatch.setattr(tts.subprocess, 'run', run)
    monkeypatch.setattr('manimind.execution_control.run_logged_process',run)
    target = Path(build_tts_adapter('pocket_tts').synthesize(TTSJob('demo', '声音有结构。', str(tmp_path/'voice.wav'))))
    assert budgets == ['32', '40']
    receipt = json.loads(target.with_suffix('.receipt.json').read_text(encoding='utf-8'))
    assert receipt['chosen_chunk_tokens'] == 40
    assert not list(tmp_path.rglob('*.pending.wav'))


def test_pocket_repair_continues_past_two_failed_budgets_until_user_stops(pocket_runtime, monkeypatch, tmp_path):
    from types import SimpleNamespace
    from manimind import tts
    original_run = tts.subprocess.run
    budgets = []

    def run(command, **kwargs):
        if 'importlib.metadata' in command[2]:
            return original_run(command, **kwargs)
        budgets.append(kwargs['env']['MANIMIND_POCKET_CHUNK_TOKENS'])
        if len(budgets)==3:
            raise KeyboardInterrupt
        return SimpleNamespace(returncode=1, stdout='', stderr='pocket_chunk_quality_failed:1')

    monkeypatch.setattr(tts.subprocess, 'run', run)
    monkeypatch.setattr('manimind.execution_control.run_logged_process',run)
    with pytest.raises(KeyboardInterrupt):
        build_tts_adapter('pocket_tts').synthesize(TTSJob('demo', '声音有结构。', str(tmp_path/'voice.wav')))
    assert budgets == ['32', '40', '32']
    assert not list(tmp_path.rglob('*.receipt.json'))


def test_pocket_failure_tracks_text_when_repartition_moves_the_failed_chunk():
    from manimind.tts import pocket_failure_details
    log='\n'.join([
        json.dumps({'chunk':1,'text':'完整的目标句。','seed':1729,'quality':{'status':'block','issues':['adjacent_pitch_drift']}}),
        'pocket_chunk_quality_failed:1',
        json.dumps({'chunk':2,'text':'完整的目标句。','failure':'pocket_chunk_quality_failed'}),
        'pocket_chunk_quality_failed:2'])
    diagnostic=pocket_failure_details(log)
    assert diagnostic['text']=='完整的目标句。' and diagnostic['chunk_index']==2


@pytest.mark.parametrize('skip_seed', [None, 1729, 'all'])
def test_pocket_clauses_share_decoding_baseline_and_preserve_reference_state(tmp_path,monkeypatch,skip_seed,capsys):
    import sys
    from types import SimpleNamespace
    import numpy as np
    from manimind import pocket_worker
    from production_fixtures import write_voice
    seeds,calls=[],[]
    rate=16000
    samples=np.sin(2*np.pi*220*np.arange(20000)/rate)
    tensor=SimpleNamespace(detach=lambda:tensor,cpu=lambda:tensor,
                           numpy=lambda:samples*(.15 if len(calls)==1 else .05))
    state={'voice':'fixed-reference'}
    def generate(current,text,**kwargs):
        calls.append((current,text,kwargs));return tensor
    model=SimpleNamespace(sample_rate=rate,get_state_for_audio_prompt=lambda _:state,generate_audio=generate)
    demo=SimpleNamespace(load=lambda:model,normalize_tn=lambda s:s,normalize_punct_width=None,
        _trim_prompt=lambda path:path,_trim_edge_silence=lambda signal,sr,**_:signal,_longest_interior_silence=lambda *_:0)
    def write(path,signal,sr,**kwargs):
        with wave.open(str(path),'wb') as stream:
            stream.setnchannels(1);stream.setsampwidth(2);stream.setframerate(sr)
            stream.writeframes(np.rint(np.asarray(signal)*32768).clip(-32768,32767).astype('<i2').tobytes())
    def read(path,**kwargs):
        with wave.open(str(path),'rb') as stream:
            return np.frombuffer(stream.readframes(stream.getnframes()),dtype='<i2').astype(float)/32768,stream.getframerate()
    monkeypatch.setitem(sys.modules,'torch',SimpleNamespace(manual_seed=seeds.append))
    monkeypatch.setitem(sys.modules,'soundfile',SimpleNamespace(write=write,read=read))
    monkeypatch.setitem(sys.modules,'demo',demo)
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setenv('MANIMIND_POCKET_CHUNK_CACHE_DIR',str(tmp_path/'chunks'))
    monkeypatch.setenv('MANIMIND_POCKET_CHUNK_CACHE_KEY','offline-test')
    monkeypatch.setenv('MANIMIND_POCKET_GENERATION_REVISION','0')
    pieces=['声音有结构。','几何有结构。']
    monkeypatch.setenv('MANIMIND_POCKET_SKIP_TAKES',json.dumps(
        [{'text':piece,'seed':seed} for piece in pieces
         for seed in (range(1729,1735) if skip_seed=='all' else [skip_seed])] if skip_seed else []))
    monkeypatch.setattr(pocket_worker,'_generation_pieces',lambda *_:pieces)
    reference=write_voice(tmp_path/'reference.wav','声音有结构。',duration=1.25)
    text=tmp_path/'script.txt';text.write_text(''.join(pieces),encoding='utf-8')
    if skip_seed=='all':
        with pytest.raises(RuntimeError,match='pocket_chunk_quality_failed:0'):
            pocket_worker.synthesize(str(tmp_path),reference,str(text),str(tmp_path/'voice.wav'))
        assert not calls and not (tmp_path/'voice.wav').exists()
        assert '"model_generations": 0' in capsys.readouterr().out
        return
    pocket_worker.synthesize(str(tmp_path),reference,str(text),str(tmp_path/'voice.wav'))
    assert seeds==([1730,1730] if skip_seed else [1729,1729])
    assert all(current is state and kwargs=={'copy_state':True} for current,_,kwargs in calls)
    assert state=={'voice':'fixed-reference'}
    from manimind.audio_quality import inspect_wav
    chunks=[json.loads((tmp_path/'chunks'/f'{hashlib.sha256(("offline-test"+piece).encode()).hexdigest()}.json').read_text(encoding='utf-8'))
            for piece in pieces]
    report=inspect_wav(tmp_path/'voice.wav',''.join(pieces),chunks=chunks)
    assert report['status']=='pass' and report['adjacent_checks'][0]['loudness_db']<.1
    for piece in pieces:
        path=tmp_path/'chunks'/f'{hashlib.sha256(("offline-test"+piece).encode()).hexdigest()}.wav'
        with wave.open(str(path),'rb') as stream:
            values=np.frombuffer(stream.readframes(stream.getnframes()),dtype='<i2')
        assert len(values)>=20000+round(.45*rate)
        assert not values[20000:].any()
    before={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in (tmp_path/'chunks').iterdir()}
    pocket_worker.synthesize(str(tmp_path),reference,str(text),str(tmp_path/'resumed.wav'))
    assert len(calls)==2 and (tmp_path/'resumed.wav').read_bytes()==(tmp_path/'voice.wav').read_bytes()
    assert before=={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in (tmp_path/'chunks').iterdir()}
    assert '"model_generations": 0, "chunk_cache_hits": 2' in capsys.readouterr().out


def test_pocket_repair_uses_new_seed_window_and_preserves_failure_evidence(pocket_runtime,monkeypatch,tmp_path):
    from types import SimpleNamespace
    from manimind import tts
    original=tts.subprocess.run
    seen=[]
    rows=[{'chunk':0,'text':'声音有结构。','seed':seed,
           'quality':{'status':'block','issues':['adjacent_pitch_drift']}} for seed in range(1729,1735)]
    def run(command,**kwargs):
        if 'importlib.metadata' in command[2]:
            return original(command,**kwargs)
        seen.append(int(kwargs['env']['MANIMIND_POCKET_SEED_OFFSET']))
        assert seen==([0] if len(seen)==1 else [0,6])
        assert json.loads(kwargs['env']['MANIMIND_POCKET_FAILED_GROUPS'])==([] if len(seen)==1 else ['声音有结构。'])
        usage={'model_generations':6 if len(seen)==1 else 0,'chunk_cache_hits':0}
        return SimpleNamespace(returncode=1,stderr='local_audio_stop_requested' if len(seen)==2 else 'pocket_chunk_quality_failed:0',stdout=
            '\n'.join(json.dumps(row) for row in rows if len(seen)==1)+'\nMANIMIND_LOCAL_USAGE='+json.dumps(usage))
    monkeypatch.setattr(tts.subprocess,'run',run)
    monkeypatch.setattr('manimind.execution_control.run_logged_process',run)
    with pytest.raises(RuntimeError,match='adjacent_pitch_drift') as failure:
        build_tts_adapter('pocket_tts').synthesize(TTSJob('demo','声音有结构。',str(tmp_path/'voice.wav')))
    assert len(seen)==2
    diagnostic=failure.value.audio_diagnostic
    assert diagnostic['text']=='声音有结构。' and diagnostic['distinct_takes']==6
    assert Path(diagnostic['log_path']).is_file()
    events=[json.loads(line) for line in (tmp_path/'local-compute.jsonl').read_text(encoding='utf-8').splitlines()]
    assert events[-1]['model_generations']==6 and events[-1]['counts_known']
    assert not list(tmp_path.rglob('*.receipt.json'))


def test_pocket_keeps_unmergeable_short_clause_within_token_limit():
    from types import SimpleNamespace
    from manimind.pocket_worker import _generation_pieces

    clauses = ['长'*29+'。', '完整专名维一。', '后'*29+'。']
    demo = SimpleNamespace(_split_for_generation=lambda model, text, **kw: [text],
                           _tok_len=lambda model, text: len(text))
    assert _generation_pieces(demo, None, ''.join(clauses)) == clauses


@pytest.mark.parametrize('provider,text', [('pocket_tts','完整讲稿。'), ('f5_tts','完整讲稿。'), ('remote_speech','完整讲稿。'*130)])
def test_complete_narration_never_falls_back_to_independent_chunks(monkeypatch,tmp_path,provider,text):
    monkeypatch.setattr('manimind.tts.subprocess.run',lambda *_,**__:pytest.fail('unsupported backend must not start a model'))
    with pytest.raises(RuntimeError,match='tts_complete_narration_unsupported'):
        build_tts_adapter(provider).synthesize(TTSJob('demo',text,str(tmp_path/'whole.wav'),complete_narration=True))
    assert not list(tmp_path.rglob('*.wav'))


def test_elevenlabs_complete_manuscript_uses_one_request_and_keeps_real_alignment(elevenlabs_response,tmp_path):
    import base64
    text='第一句。第二句。'
    alignment={'characters':list(text),'character_start_times_seconds':[i*.001 for i in range(len(text))],
               'character_end_times_seconds':[(i+1)*.001 for i in range(len(text))]}
    elevenlabs_response.update(content_type='application/json',
        url='https://api.elevenlabs.io/v1/text-to-speech/testNarrator/with-timestamps?output_format=pcm_24000',
        data=json.dumps({'audio_base64':base64.b64encode(b'\0\0'*240).decode(),'alignment':alignment}).encode())
    job=TTSJob('demo',text,str(tmp_path/'whole.wav'),complete_narration=True)
    adapter=build_tts_adapter('elevenlabs')
    path=Path(adapter.synthesize(job))
    assert adapter.synthesize(job)==str(path) and len(elevenlabs_response['requests'])==1
    assert elevenlabs_response['requests'][0]['text']==text
    receipt=json.loads(path.with_suffix('.receipt.json').read_text(encoding='utf-8'))
    assert receipt['alignment']==alignment and receipt['synthesis_scope']=='complete_narration'


def test_formula_readings_are_atomic_and_unknown_formulas_require_a_reading():
    from manimind.tts import pocket_spoken_text,require_spoken_reading
    readings=json.loads((Path(__file__).resolve().parents[1]/'configs/speech-pronunciation.json').read_text(encoding='utf-8'))
    spoken=pocket_spoken_text('最大持续度 MP；N ≥ (d−1)τ；x(t+(d−1)τ)。',readings)
    assert '最大持续度最大持续' not in spoken and spoken.count('大于等于')==1
    assert not any(symbol in spoken for symbol in '≥−+')
    require_spoken_reading(spoken)
    assert pocket_spoken_text('d=d',{'d':'d等于d','=':'等于'})=='d等于d等于d等于d'
    with pytest.raises(ValueError,match='formula_reading_required'):
        require_spoken_reading('未知公式 x^7。')
