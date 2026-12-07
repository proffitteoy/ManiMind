"""Isolated, offline VibeVoice whole-take synthesis and independent Whisper ASR."""
from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import os
import time
import wave
from pathlib import Path
from urllib.parse import quote

from .runtime_store import _write_json
from .execution_control import progress_event, progress_operation
from .performance import speech_threads as cpu_threads, text_attention

TTS_REPO = 'vibevoice/VibeVoice-1.5B-hf'
TTS_REVISION = 'd4cd82eb4371bf3e3d088e1ea7fa4eefb60449bf'
ASR_REPO = 'dropbox-dash/faster-whisper-large-v3-turbo'
ASR_REVISION = '0a363e9161cbc7ed1431c9597a8ceaf0c4f78fcf'
PACKAGES = ('torch', 'transformers', 'diffusers', 'accelerate', 'soundfile', 'librosa', 'faster-whisper')


class _GenerationProgress:
    """Count actual generation steps without treating the context limit as a total."""

    def __init__(self):
        self.prompt = True
        self.tokens = 0
        self.started = self.last = time.monotonic()

    def put(self, value):
        if self.prompt:
            self.prompt = False
            return
        self.tokens += value.numel()
        if time.monotonic() - self.last >= 5:
            self.report()

    def report(self):
        self.last = time.monotonic()
        elapsed = self.last - self.started
        progress_event('task', 'audio.synthesis', '整稿配音',
            detail=f'已生成 {self.tokens} 令牌 · {self.tokens / max(elapsed, .001):.1f} 令牌/秒',
            tokens=self.tokens, elapsed_seconds=elapsed)

    def end(self):
        self.report()


def model_identity(folder: Path) -> dict:
    """Verify downloaded artifacts against the install receipt without loading weights."""
    receipt = json.loads((folder/'manimind-model.json').read_text(encoding='utf-8'))
    files = receipt.get('files', {})
    if not files:
        raise ValueError('local_speech_model_manifest_empty')
    for name, expected in files.items():
        path = (folder/name).resolve()
        if not path.is_relative_to(folder.resolve()) or not path.is_file():
            raise ValueError('local_speech_model_file_missing:'+name)
        with path.open('rb') as stream:
            actual = hashlib.file_digest(stream, 'sha256').hexdigest()
        if actual != expected:
            raise ValueError('local_speech_model_file_changed:'+name)
    return receipt


def install(cache: Path) -> None:
    """Download pinned data artifacts only. This never calls a model."""
    from huggingface_hub import HfApi
    import requests
    for kind, repo, revision in [('tts', TTS_REPO, TTS_REVISION), ('asr', ASR_REPO, ASR_REVISION)]:
        folder = cache/kind
        folder.mkdir(parents=True,exist_ok=True)
        info = HfApi(token=False).model_info(repo,revision=revision,files_metadata=True)
        if info.sha != revision:
            raise ValueError('local_speech_download_revision_changed')
        for item in info.siblings:
            name = item.rfilename
            if Path(name).suffix not in {'.json','.safetensors','.bin','.txt','.tiktoken','.jinja'}:
                continue
            path = (folder/name).resolve()
            if not path.is_relative_to(folder.resolve()):
                raise ValueError('local_speech_download_path_invalid')
            path.parent.mkdir(parents=True,exist_ok=True)
            def matches(candidate):
                if not candidate.is_file(): return False
                if item.lfs:
                    with candidate.open('rb') as stream:
                        return hashlib.file_digest(stream,'sha256').hexdigest()==item.lfs.sha256
                data=candidate.read_bytes()
                return hashlib.sha1(b'blob '+str(len(data)).encode()+b'\0'+data).hexdigest()==item.blob_id
            if matches(path): continue
            pending=path.with_suffix(path.suffix+'.download')
            if matches(pending):
                pending.replace(path); continue
            offset=pending.stat().st_size if pending.exists() else 0
            if item.size is not None and offset>=item.size:
                pending.unlink(); offset=0
            url='https://huggingface.co/'+repo+'/resolve/'+revision+'/'+quote(name,safe='/')
            print('Downloading '+kind+'/'+name+' from byte '+str(offset),flush=True)
            with requests.get(url,headers={'Range':f'bytes={offset}-'} if offset else {},
                              stream=True,timeout=(20,60)) as response:
                response.raise_for_status()
                if not response.url.startswith('https://'):
                    raise ValueError('local_speech_download_requires_https')
                if response.status_code==206:
                    if not response.headers.get('Content-Range','').startswith(f'bytes {offset}-'):
                        raise ValueError('local_speech_download_range_mismatch')
                else:
                    offset=0
                with pending.open('ab' if offset else 'wb') as stream:
                    mark=offset//(100*1024**2)
                    for chunk in response.iter_content(chunk_size=1024**2):
                        stream.write(chunk); offset+=len(chunk)
                        if offset//(100*1024**2)>mark:
                            mark=offset//(100*1024**2); print(f'{name}: {offset//1024**2} MiB',flush=True)
            if not matches(pending):
                pending.unlink()
                raise ValueError('local_speech_download_hash_mismatch:'+name)
            pending.replace(path)
        files = {}
        for path in sorted(folder.iterdir()):
            if path.is_file() and path.name != 'manimind-model.json' and not path.name.endswith('.download'):
                with path.open('rb') as stream:
                    files[path.name] = hashlib.file_digest(stream, 'sha256').hexdigest()
        if not files or not any(name.endswith(('.safetensors','.bin')) for name in files):
            raise ValueError('local_speech_download_incomplete:'+kind)
        _write_json(folder/'manimind-model.json', {'repo':repo, 'revision':revision, 'files':files,
            'writer':'local speech setup', 'consumers':['offline preflight','local speech adapter'],
            'lifecycle':'pinned local model installation', 'invalidation':'any artifact hash or revision changes'})
        print(kind+' model artifacts ready (no inference)', flush=True)


def check(tts: Path, asr: Path) -> dict:
    # Import class definitions and native dependencies, never from_pretrained.
    from transformers import AutoProcessor, AutoModelForTextToWaveform, VibeVoiceForConditionalGeneration  # noqa: F401 -- dependency probe
    from faster_whisper import WhisperModel  # noqa: F401 -- dependency probe
    import diffusers  # noqa: F401 -- dependency probe
    return {'tts':model_identity(tts), 'asr':model_identity(asr),
            'packages':{name:importlib.metadata.version(name) for name in PACKAGES},
            'inference_executed':False, 'device':'cpu', 'synthesis_scope':'complete_narration',
            'tts_threads':cpu_threads('TTS'), 'asr_threads':cpu_threads('ASR'),
            'text_attention':text_attention()}


def synthesize(model_dir: Path, reference: Path, text_path: Path, output: Path, seed: int,
               *, stream_dir: Path | None = None) -> None:
    import torch
    import soundfile as sf
    from transformers import AutoProcessor, AutoModelForTextToWaveform, set_seed
    threads = cpu_threads('TTS')
    attention = text_attention()
    torch.set_num_threads(threads)
    torch.set_num_interop_threads(1)
    set_seed(seed)
    text = text_path.read_text(encoding='utf-8')
    if not text.strip():
        raise ValueError('local_speech_text_empty')
    progress_event('task', 'audio.synthesis', '整稿配音', state='started',
                   detail=f'加载本地模型 · CPU {threads} 线程 · 文本注意力 {attention}')
    with progress_operation('audio.tts.load','加载语音模型'):
        processor = AutoProcessor.from_pretrained(str(model_dir), local_files_only=True, trust_remote_code=False)
        model = AutoModelForTextToWaveform.from_pretrained(str(model_dir), local_files_only=True,
            trust_remote_code=False, use_safetensors=True, dtype=torch.float32,
            attn_implementation={'': 'eager', 'text_config': attention}).eval()
    conversation = [{'role':'0','content':[{'type':'text','text':text},
                                           {'type':'audio','url':str(reference.resolve())}]}]
    with progress_operation('audio.tts.prepare','准备整稿语音输入'):
        inputs = processor.apply_chat_template(conversation, return_dict=True, tokenize=True,
                                              add_generation_prompt=True).to('cpu', torch.float32)
    limit = model.config.text_config.max_position_embeddings-inputs['input_ids'].shape[-1]
    if limit<=0:
        raise ValueError('local_speech_context_limit_exceeded')
    progress_event('task', 'audio.synthesis', '整稿配音', detail='整稿连续生成；结束时间取决于实际输出长度')
    from contextlib import nullcontext
    from .streaming_audio import capture, finish_capture
    with progress_operation('audio.tts.inference','整稿语音推理'), (capture(model, stream_dir, processor.feature_extractor.sampling_rate) if stream_dir else nullcontext()), torch.inference_mode():
        result = model.generate(**inputs, max_new_tokens=limit, return_dict_in_generate=True,
                                monitor_progress=False, streamer=_GenerationProgress())
    if len(result.audio) != 1 or result.audio[0] is None:
        raise ValueError('local_speech_complete_audio_missing')
    signal = result.audio[0].detach().cpu().float().numpy().squeeze()
    if signal.ndim != 1 or not len(signal):
        raise ValueError('local_speech_complete_audio_invalid')
    # One PCM16 serialization; no gain, trimming, stretching or candidate mixing.
    with progress_operation('audio.tts.write','保存整稿录音'):
        sf.write(str(output), signal, processor.feature_extractor.sampling_rate, subtype='PCM_16')
    eos = model.generation_config.eos_token_id
    complete = result.sequences[0,-1].item() in (eos if isinstance(eos,list) else [eos])
    if stream_dir:
        try:
            finish_capture(stream_dir, output, complete)
        except (OSError, ValueError, KeyError, wave.Error) as exc:
            # Prefix capture is speculative. Never lose a valid continuous take.
            progress_event('task', 'audio.prefix', '提前画面已暂缓', detail=str(exc)[:300])
    if not complete:
        raise RuntimeError('local_speech_generation_truncated:complete_candidate_saved:'+str(output))
    progress_event('task', 'audio.synthesis', '整稿配音', state='completed',
                   detail=f'录音 {len(signal) / processor.feature_extractor.sampling_rate:.1f} 秒')


def transcribe(model_dir: Path, audio: Path, output: Path, *, loaded_model=None, model_receipt=None) -> None:
    from faster_whisper import WhisperModel
    import soundfile as sf
    import librosa
    # Pass decoded samples through Whisper's supported ndarray input. Its file
    # decoder depends on PyAV keyword arguments that differ across releases.
    with progress_operation('audio.asr.decode','解码与重采样录音'):
        signal, rate = sf.read(str(audio), dtype='float32', always_2d=True)
        signal = signal.mean(axis=1)
        if rate != 16000:
            signal = librosa.resample(signal, orig_sr=rate, target_sr=16000)
    # Standalone full-take ASR starts after TTS; the optional window worker
    # supplies its already loaded model and a shared resource reservation.
    threads = cpu_threads('ASR')
    duration = len(signal) / 16000
    progress_event('task', 'audio.asr', '语音转写', state='started',
                   detail=f'CPU {threads} 线程 · 独立识别实际录音', completed=0, total=duration, unit='秒')
    with progress_operation('audio.asr.load','准备转写模型',reused=loaded_model is not None):
        model = loaded_model or WhisperModel(str(model_dir), device='cpu', compute_type='int8',
                                             cpu_threads=threads, local_files_only=True)
    words = []
    with progress_operation('audio.asr.inference','识别实际录音'):
        segments, info = model.transcribe(signal, language=None, multilingual=True, word_timestamps=True,
            beam_size=5, condition_on_previous_text=False, vad_filter=False)
        for segment in segments:
            words.extend({'text':word.word, 'start_seconds':word.start, 'end_seconds':word.end}
                         for word in (segment.words or []))
            progress_event('task', 'audio.asr', '语音转写',
                           completed=min(duration, words[-1]['end_seconds'] if words else 0), total=duration, unit='秒')
    with progress_operation('audio.asr.write','保存独立转写证据'):
        _write_json(output, {'source':'asr', 'wav_sha256':hashlib.sha256(audio.read_bytes()).hexdigest(),
            'words':words, 'language':info.language, 'model':model_receipt or model_identity(model_dir),
            'note':'Independent waveform recognition; no manuscript prompt or TTS timestamps.'})
    progress_event('task', 'audio.asr', '语音转写', state='completed',
                   completed=duration, total=duration, unit='秒')


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    setup = sub.add_parser('install'); setup.add_argument('--cache', type=Path, required=True)
    verify = sub.add_parser('check')
    verify.add_argument('--tts', type=Path, required=True); verify.add_argument('--asr', type=Path, required=True)
    tts = sub.add_parser('tts')
    for name in ('model','reference','text','output'):
        tts.add_argument('--'+name, type=Path, required=True)
    tts.add_argument('--seed', type=int, required=True)
    tts.add_argument('--stream-dir', type=Path)
    prepare = sub.add_parser('prepare')
    prepare.add_argument('--model', type=Path, required=True)
    prepare.add_argument('--output', type=Path, required=True)
    prepare.add_argument('--refresh', action='store_true')
    asr = sub.add_parser('asr')
    for name in ('model','audio','output'):
        asr.add_argument('--'+name, type=Path, required=True)
    streaming_asr = sub.add_parser('asr-stream')
    streaming_asr.add_argument('--model', type=Path, required=True)
    streaming_asr.add_argument('--stream-dir', type=Path, required=True)
    args = parser.parse_args()
    if args.command == 'install':
        install(args.cache.resolve()); return
    if args.command == 'prepare':
        from .performance import prepare_performance, render_allocation
        profile = prepare_performance(args.model, args.output, refresh=args.refresh)
        allocation=render_allocation(profile['hardware']['cpu_count'])
        progress_event('message','environment.performance','环境性能准备完成',
            detail=f"配音 {profile['tts_threads']} 线程 · ASR {profile['asr_threads']} 线程 · 文本注意力 {profile['text_attention']} · 渲染初始上限 {allocation['workers']}，按实测更新")
        return
    os.environ.update(HF_HUB_OFFLINE='1', TRANSFORMERS_OFFLINE='1', HF_HUB_DISABLE_IMPLICIT_TOKEN='1')
    if args.command == 'check':
        result = check(args.tts.resolve(),args.asr.resolve())
        print(json.dumps({**result, 'tts':{k:v for k,v in result['tts'].items() if k!='files'},
                          'asr':{k:v for k,v in result['asr'].items() if k!='files'}}, ensure_ascii=False))
    elif args.command == 'tts':
        synthesize(args.model,args.reference,args.text,args.output,args.seed,stream_dir=args.stream_dir)
    elif args.command == 'asr-stream':
        from .streaming_audio import transcribe_stream
        transcribe_stream(args.model,args.stream_dir)
    else:
        transcribe(args.model,args.audio,args.output)


if __name__ == '__main__':
    main()
