from production_fixtures import freeze_control
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
import sys
import wave

import numpy as np
import pytest

from production_fixtures import write_voice
from manimind import local_speech
from manimind.runtime_store import _write_json
from manimind.tts import TTSJob, build_tts_adapter
from test_execution_control import plan


@pytest.fixture
def local_runtime(tmp_path,monkeypatch):
    model = tmp_path/'model'; model.mkdir()
    weights = model/'weights.safetensors'; weights.write_bytes(b'offline model artifact fixture')
    _write_json(model/'manimind-model.json',{'repo':'fixture','revision':'fixed',
        'files':{weights.name:hashlib.sha256(weights.read_bytes()).hexdigest()}})
    python = tmp_path/'python.exe'; python.write_bytes(b'isolated executable fixture')
    reference = write_voice(tmp_path/'reference.wav','参考声音。')
    for key,value in {'MANIMIND_LOCAL_SPEECH_PYTHON':str(python),'MANIMIND_LOCAL_TTS_MODEL_DIR':str(model),
                      'MANIMIND_LOCAL_ASR_MODEL_DIR':str(model),'MANIMIND_LOCAL_SPEECH_REFERENCE_AUDIO':reference}.items():
        monkeypatch.setenv(key,value)
    monkeypatch.setattr('manimind.tts.subprocess.run',lambda *a,**kw:SimpleNamespace(
        stdout=json.dumps({'torch':'fixture','transformers':'fixture'}),returncode=0))
    return model


@pytest.mark.parametrize('failure',[False,True])
@pytest.mark.parametrize('text',[
    '第一部分完整讲解。\n第二部分包括公式英文读法。',
    'We use Transformer.\nLet x equal two.',
    '使用 GRU。\n令 x equals two。',
])
def test_adapter_runs_one_whole_take_and_never_retries_or_replaces_failed_audio(local_runtime,tmp_path,monkeypatch,failure,text):
    calls=[]
    def run(command,**kwargs):
        calls.append(command)
        assert Path(command[command.index('--text')+1]).read_text(encoding='utf-8') == text
        assert kwargs['env']['HF_HUB_OFFLINE']=='1'
        assert kwargs['env']['PYTHONPATH']==str(Path(local_speech.__file__).resolve().parents[1])
        write_voice(command[command.index('--output')+1],text,duration=3)
        return SimpleNamespace(returncode=1 if failure else 0,
            stdout='ValueError: VibeVoiceAcousticTokenizerModel requires attn_implementation=eager')
    monkeypatch.setattr('manimind.execution_control.run_logged_process',run)
    adapter=build_tts_adapter('vibevoice')
    job=TTSJob('demo',text,str(tmp_path/'whole.wav'),complete_narration=True)
    if failure:
        with pytest.raises(RuntimeError,match='generation_failed') as error:
            adapter.synthesize(job)
        assert 'VibeVoiceAcousticTokenizerModel' in error.value.audio_diagnostic['tool_failure']['message']
        candidate=Path(error.value.audio_diagnostic['audio_path'])
        before=candidate.read_bytes()
        with pytest.raises(RuntimeError,match='explicit_return'):
            adapter.synthesize(job)
        assert candidate.read_bytes()==before and not list(tmp_path.rglob('*.receipt.json'))
    else:
        output=Path(adapter.synthesize(job))
        before=output.read_bytes()
        assert adapter.synthesize(job)==str(output) and output.read_bytes()==before
        receipt=json.loads(output.with_suffix('.receipt.json').read_text(encoding='utf-8'))
        assert receipt['synthesis_scope']=='complete_narration' and 'alignment' not in receipt
        output.write_bytes(before+b'changed')
        with pytest.raises(ValueError,match='cache_changed'):
            adapter.synthesize(job)
    assert len(calls)==1


def test_changed_model_is_detected_before_any_generation(local_runtime,tmp_path,monkeypatch):
    (local_runtime/'weights.safetensors').write_bytes(b'changed')
    monkeypatch.setattr('manimind.execution_control.run_logged_process',lambda *a,**kw:pytest.fail('changed model cannot run'))
    with pytest.raises(ValueError,match='model_file_changed'):
        build_tts_adapter('vibevoice').synthesize(TTSJob('demo','整稿。',str(tmp_path/'out.wav'),complete_narration=True))


def test_unready_local_backend_stops_before_spoken_api(monkeypatch):
    from manimind.stages.audio import synthesize_and_build_timing
    monkeypatch.setenv('MANIMIND_TTS_PROVIDER','vibevoice')
    def unavailable(): raise RuntimeError('local_speech_setup_required')
    monkeypatch.setattr('manimind.tts.validate_local_speech',unavailable)
    monkeypatch.setattr('manimind.stages.audio.prepare_spoken_narration',lambda *a:pytest.fail('not ready; no API'))
    with pytest.raises(RuntimeError,match='local_speech_setup_required'):
        synthesize_and_build_timing(plan=object(),session_id='offline',cfg=object(),
            storyboard_outline=[{'segment_id':'one','narration':'整稿。'}],handoff_notes={})


def test_local_work_list_binds_asr_settings_without_paid_speech(plan,local_runtime,monkeypatch):
    from manimind.production_control import work_list
    monkeypatch.setenv('MANIMIND_TTS_PROVIDER','vibevoice')
    monkeypatch.setenv('MANIMIND_AUDIO_TRANSCRIPT_COMMAND','["offline-asr", "{audio}", "{output}"]')
    before=work_list(plan,'audio')
    task=next(row for row in before['allowed'] if row['task_id']=='audio.complete_narration')
    assert task['local_compute'] and task['max_sends']==0
    assert any(row['task_id']=='audio.spoken-reading' for row in before['allowed'])
    monkeypatch.setenv('MANIMIND_AUDIO_TRANSCRIPT_COMMAND','["changed-asr", "{audio}", "{output}"]')
    assert work_list(plan,'audio')['work_id']!=before['work_id']


@pytest.mark.parametrize('change',[None,'configuration','reference','model_receipt','source'])
@pytest.mark.parametrize('when',['before','during'])
def test_frozen_local_audio_work_checks_configuration_and_files(plan,local_runtime,monkeypatch,change,when):
    from manimind.execution_control import RequestBlocked, execute_request, ledger_summary, request_task
    from manimind.production_control import load_control, state_path, work_list
    monkeypatch.setenv('MANIMIND_TTS_PROVIDER','vibevoice')
    monkeypatch.setenv('MANIMIND_AUDIO_TRANSCRIPT_COMMAND','["offline-asr", "{audio}", "{output}"]')
    work=work_list(plan,'audio')
    task=next(row for row in work['allowed'] if row['task_id']=='audio.spoken-reading')
    task['route']={'name':'worker','model':'test','endpoint':'https://channel.test/v1/chat/completions'}
    state=load_control(plan);state.update(status='running',active_work=work)
    freeze_control(plan,state)
    calls=[]
    def mutate():
        if change=='configuration':
            monkeypatch.setenv('MANIMIND_AUDIO_TRANSCRIPT_COMMAND','["changed-asr", "{audio}", "{output}"]')
        elif change:
            path={'reference':local_runtime.parent/'reference.wav',
                  'model_receipt':local_runtime/'manimind-model.json',
                  'source':Path(plan.source_bundle.paper_path)}[change]
            path.write_bytes(path.read_bytes()+b'changed')
    def send():
        calls.append(1)
        if when=='during':mutate()
        return {'value':'offline response'}
    if when=='before':mutate()
    def run():
        with request_task(plan,'offline',task_id='audio.spoken-reading',stage='plan',profile='script',
                          target='audio',dependencies='approved full script',recipe='spoken-reading'):
            return execute_request(payload={'model':'test','prompt':'approved full script'},route='worker',
                endpoint='https://channel.test/v1/chat/completions',send=send)
    if change:
        error='work_inputs_changed' if when=='before' else 'inputs_changed_during_request'
        with pytest.raises(RequestBlocked,match=error):run()
    else:
        assert run()['value']=='offline response'
        assert run()['_control']['cache_hit']
    expected_sends=0 if change and when=='before' else 1
    assert len(calls)==expected_sends
    assert ledger_summary(Path(plan.runtime_layout.project_context_dir))['sends']==expected_sends


def test_local_compute_can_read_new_voice_jobs_alongside_old_pocket_repair_logs(plan):
    from manimind.execution_control import ledger_summary
    from manimind.runtime_store import _append_jsonl
    root=Path(plan.runtime_layout.project_context_dir)
    for row in [[], {'phase':'repair','provider':'pocket_tts','round':1}, {'phase':'failed'},
                {'phase':'completed','provider':'vibevoice','event_id':'whole','counts_known':True,
                 'elapsed_seconds':1,'worker_runs':1,'model_generations':1}]:
        _append_jsonl(root/'local-compute.jsonl',row)
    result=ledger_summary(root)['local_compute']
    assert result['provider']=='mixed' and result['model_generations_recorded']==1
    assert result['invalid_log_lines']==1 and result['unattributed_records']==1 and result['unknown_generation_jobs']==1


@pytest.mark.parametrize('eos',[True,False])
@pytest.mark.parametrize('input_tokens',[25,60000])
def test_worker_uses_actual_context_and_preserves_truncated_candidate(tmp_path,monkeypatch,eos,input_tokens):
    from contextlib import nullcontext
    text=tmp_path/'whole.txt'; text.write_text('完整稿件第一句。\n接着完整稿件第二句。',encoding='utf-8')
    calls=[]; conversations=[]
    signal=np.linspace(-.1,.1,16000)
    audio=SimpleNamespace(detach=lambda:SimpleNamespace(cpu=lambda:SimpleNamespace(
        float=lambda:SimpleNamespace(numpy=lambda:signal))))
    class Batch(dict):
        def to(self,*args): return self
    def generate(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(audio=[audio],sequences=np.array([[3,4,9 if eos else 4]]))
    model=SimpleNamespace(eval=lambda:SimpleNamespace(generate=generate,
        config=SimpleNamespace(text_config=SimpleNamespace(max_position_embeddings=65536)),
        generation_config=SimpleNamespace(eos_token_id=9)))
    processor=SimpleNamespace(feature_extractor=SimpleNamespace(sampling_rate=16000),
        apply_chat_template=lambda conversation,**kwargs:(conversations.append(conversation) or Batch(
            input_ids=SimpleNamespace(shape=(1,input_tokens)))))
    def save(path,values,rate,**kwargs):
        assert kwargs['subtype']=='PCM_16'
        with wave.open(str(path),'wb') as current:
            current.setnchannels(1);current.setsampwidth(2);current.setframerate(rate)
            current.writeframes(np.rint(values*32768).astype('<i2').tobytes())
    monkeypatch.setitem(sys.modules,'torch',SimpleNamespace(set_num_threads=lambda _:None,set_num_interop_threads=lambda _:None,
        float32='fp32',inference_mode=nullcontext))
    monkeypatch.setitem(sys.modules,'soundfile',SimpleNamespace(write=save))
    monkeypatch.setitem(sys.modules,'transformers',SimpleNamespace(set_seed=lambda _:None,
        AutoProcessor=SimpleNamespace(from_pretrained=lambda *a,**kw:processor),
        AutoModelForTextToWaveform=SimpleNamespace(from_pretrained=lambda *a,**kw:(
            pytest.fail('VibeVoice audio tokenizer requires eager attention') if kw.get('attn_implementation')!={'':'eager','text_config':'sdpa'} else model))))
    output=tmp_path/'complete.wav'
    if eos:
        local_speech.synthesize(tmp_path,tmp_path/'ref.wav',text,output,23)
    else:
        with pytest.raises(RuntimeError,match='generation_truncated'):
            local_speech.synthesize(tmp_path,tmp_path/'ref.wav',text,output,23)
    assert len(calls)==1 and calls[0]['max_new_tokens']==65536-input_tokens
    assert conversations[0][0]['content'][0]['text']==text.read_text(encoding='utf-8')
    assert output.is_file()  # truncated complete candidate is kept for diagnosis


@pytest.mark.parametrize('rate,channels',[(16000,1),(24000,1),(24000,2)])
@pytest.mark.parametrize('language,word_texts',[
    ('zh',['实际听到','的内容。']),('en',['Actual',' words.']),('zh',['实际听到',' English words.'])])
def test_local_asr_reads_wave_without_manuscript_or_tts_prompt(local_runtime,tmp_path,monkeypatch,rate,channels,language,word_texts):
    calls=[]
    def transcribe(path,**kwargs):
        calls.append((path,kwargs))
        words=[SimpleNamespace(word=word_texts[0],start=.1,end=.8),SimpleNamespace(word=word_texts[1],start=.8,end=1.2)]
        return iter([SimpleNamespace(words=words)]),SimpleNamespace(language=language)
    monkeypatch.setitem(sys.modules,'faster_whisper',SimpleNamespace(WhisperModel=lambda *a,**kw:SimpleNamespace(transcribe=transcribe)))
    audio=tmp_path/'voice.wav'
    signal=np.linspace(-.1,.1,rate,dtype=np.float32)
    import soundfile as sf
    sf.write(str(audio),signal if channels==1 else np.column_stack([signal,signal]),rate,subtype='PCM_16')
    before=audio.read_bytes()
    output=tmp_path/'asr.json'
    local_speech.transcribe(local_runtime,audio,output)
    result=json.loads(output.read_text(encoding='utf-8'))
    assert result['source']=='asr' and result['wav_sha256']==hashlib.sha256(audio.read_bytes()).hexdigest()
    assert [w['text'] for w in result['words']]==word_texts and result['language']==language
    decoded=calls[0][0]
    assert isinstance(decoded,np.ndarray) and decoded.dtype==np.float32 and decoded.shape==(16000,)
    assert np.isfinite(decoded).all() and np.max(np.abs(decoded))>0
    assert audio.read_bytes()==before
    assert calls[0][1]['word_timestamps'] and not calls[0][1]['condition_on_previous_text']
    assert calls[0][1]['language'] is None and calls[0][1]['multilingual']
    assert 'initial_prompt' not in calls[0][1] and 'prefix' not in calls[0][1]


def test_asr_failure_preserves_the_actual_decoder_error(tmp_path,monkeypatch):
    from manimind.audio_quality import check_complete_take
    from manimind.failure import failure_feedback
    audio=Path(write_voice(tmp_path/'voice.wav','测试。'))
    monkeypatch.setenv('MANIMIND_AUDIO_TRANSCRIPT_COMMAND','["offline-asr", "{audio}", "{output}"]')
    monkeypatch.setattr('manimind.execution_control.run_logged_process',lambda *a,**kw:SimpleNamespace(
        returncode=1,stdout="TypeError: open() got an unexpected keyword argument 'metadata_errors'"))
    with pytest.raises(RuntimeError,match='complete_audio_transcription_failed') as error:
        check_complete_take(audio,'测试。')
    feedback=failure_feedback(error.value)
    assert feedback['tool_results'][0]['returncode']=='1'
    assert 'metadata_errors' in feedback['tool_results'][0]['stdout']


def test_builtin_asr_process_does_not_inherit_console_dependencies(tmp_path,monkeypatch):
    from manimind.audio_quality import check_complete_take
    path=Path(write_voice(tmp_path/'voice.wav','实际内容。',duration=2))
    monkeypatch.setenv('PYTHONPATH','unrelated-console-packages')
    monkeypatch.setenv('MANIMIND_AUDIO_TRANSCRIPT_COMMAND',json.dumps(
        ['python','-m','manimind.local_speech','asr','--audio','{audio}','--output','{output}']))
    def run(command,**kwargs):
        assert kwargs['env']['PYTHONPATH']==str(Path(local_speech.__file__).resolve().parents[1])
        _write_json(Path(command[-1]),{'source':'asr','wav_sha256':hashlib.sha256(path.read_bytes()).hexdigest(),
            'words':[{'text':'实际内容。','start_seconds':.1,'end_seconds':1.2}]})
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr('manimind.execution_control.run_logged_process',run)
    monkeypatch.setattr('manimind.audio_quality.measure_loudness',lambda *a,**kw:{'integrated_lufs':-18,'true_peak_dbtp':-2})
    assert check_complete_take(path,'实际内容。')['transcript']['source']=='asr'


def test_invalid_asr_times_preserve_raw_recognition_after_temporary_output_is_removed(tmp_path, monkeypatch):
    from manimind.audio_quality import check_complete_take
    path = Path(write_voice(tmp_path/'voice.wav', '实际内容。', duration=2))
    raw = {'source': 'asr', 'wav_sha256': hashlib.sha256(path.read_bytes()).hexdigest(),
           'words': [{'text': '实际内容。', 'start_seconds': .1, 'end_seconds': 5}]}
    monkeypatch.setenv('MANIMIND_AUDIO_TRANSCRIPT_COMMAND', '["offline-asr", "{audio}", "{output}"]')
    outputs = []
    def run(command, **kwargs):
        outputs.append(Path(command[-1]))
        _write_json(outputs[-1], raw)
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr('manimind.execution_control.run_logged_process', run)
    with pytest.raises(ValueError, match='complete_audio_word_time_invalid') as caught:
        check_complete_take(path, '实际内容。')
    assert not outputs[0].exists()
    assert caught.value.raw_transcript == raw
    assert caught.value.audio_diagnostic['word_index'] == 0


@pytest.mark.parametrize('position', ['leading', 'middle', 'trailing'])
def test_asr_zero_duration_tokens_share_an_existing_measured_group_without_new_times(tmp_path, monkeypatch, position):
    from copy import deepcopy
    from manimind.audio_quality import check_complete_take
    path = Path(write_voice(tmp_path/'voice.wav', '实际内容。', duration=2))
    words = [{'text': '实际', 'start_seconds': .1, 'end_seconds': .8},
             {'text': '内容。', 'start_seconds': .8, 'end_seconds': 1.2}]
    point, offset = {'leading': (.1, 0), 'middle': (.8, 1), 'trailing': (1.2, 2)}[position]
    words[offset:offset] = [{'text': '-', 'start_seconds': point, 'end_seconds': point},
                            {'text': ' token', 'start_seconds': point, 'end_seconds': point}]
    raw = {'source': 'asr', 'wav_sha256': hashlib.sha256(path.read_bytes()).hexdigest(), 'words': words}
    before = deepcopy(raw)
    monkeypatch.setattr('manimind.audio_quality.measure_loudness', lambda *a, **k: {'integrated_lufs': -18, 'true_peak_dbtp': -2})
    result = check_complete_take(path, '实际内容。', transcript=raw)['transcript']
    assert raw == before
    assert result['raw_words'] == words
    assert ''.join(w['text'] for w in result['words']) == ''.join(w['text'] for w in words)
    assert [(w['start_seconds'], w['end_seconds']) for w in result['words']] == [(.1, .8), (.8, 1.2)]
    assert all(w['end_seconds'] > w['start_seconds'] for w in result['words'])


@pytest.mark.parametrize('words', [
    [{'text': '无定位', 'start_seconds': .4, 'end_seconds': .4}],
    [{'text': '前', 'start_seconds': .1, 'end_seconds': .3},
     {'text': '无定位', 'start_seconds': .5, 'end_seconds': .5},
     {'text': '后', 'start_seconds': .7, 'end_seconds': 1.2}],
])
def test_asr_cannot_invent_a_span_for_isolated_zero_duration_tokens(tmp_path, words):
    from manimind.audio_quality import check_complete_take
    path = Path(write_voice(tmp_path/'voice.wav', '实际内容。', duration=2))
    raw = {'source': 'asr', 'wav_sha256': hashlib.sha256(path.read_bytes()).hexdigest(), 'words': words}
    with pytest.raises(ValueError, match='complete_audio_word_time_invalid'):
        check_complete_take(path, '实际内容。', transcript=raw)


@pytest.mark.parametrize('failure',[None,'ambiguous','inside_word','bad_sha','bad_time'])
@pytest.mark.parametrize('first,second',[
    ('声音在这里形成完整结构。','随后我们继续观察变化。'),
    ('We observe the structure.','Then we change the distance.'),
    ('我们观察 structure。','Then we继续观察变化。'),
])
def test_asr_alignment_uses_only_unique_word_boundaries_and_keeps_pcm(tmp_path,failure,first,second):
    from manimind.audio_timeline import split_complete_audio
    path=Path(write_voice(tmp_path/'complete.wav',first+second,duration=4))
    before=path.read_bytes()
    transcript={'source':'asr','wav_sha256':hashlib.sha256(before).hexdigest(),'words':[
        {'text':first,'start_seconds':.1,'end_seconds':.7},
        {'text':second,'start_seconds':1.25,'end_seconds':3.9}]}
    if failure=='ambiguous':
        transcript['words']=[{'text':first,'start_seconds':.1,'end_seconds':.7},
            {'text':second+first,'start_seconds':1,'end_seconds':2},
            {'text':second,'start_seconds':2,'end_seconds':3.9}]
    elif failure=='inside_word':
        transcript['words']=[{'text':first+second,'start_seconds':.1,'end_seconds':3.9}]
    elif failure=='bad_sha': transcript['wav_sha256']='changed'
    elif failure=='bad_time': transcript['words'][1]['end_seconds']=float('nan')
    for word in transcript['words']:
        word['text']=word['text'].lower()
    outline=[{'segment_id':'one','narration':first},{'segment_id':'two','narration':second}]
    if failure:
        with pytest.raises(ValueError,match='complete_audio_asr_'):
            split_complete_audio(path,outline,transcript=transcript)
        assert path.read_bytes()==before and not (tmp_path/'aligned').exists()
        return
    result=split_complete_audio(path,outline,transcript=transcript)
    assert result['one']['duration_seconds']==1.25
    chunks=[]
    for value in result.values():
        audio=Path(value['audio_path'])
        with wave.open(str(audio),'rb') as current: chunks.append(current.readframes(current.getnframes()))
        assert json.loads(audio.with_suffix('.receipt.json').read_text(encoding='utf-8'))['alignment_source']=='asr_boundary'
    with wave.open(str(path),'rb') as current:
        assert b''.join(chunks)==current.readframes(current.getnframes())
    assert path.read_bytes()==before


@pytest.mark.parametrize('case',['resume','wrong_hash','wrong_revision'])
def test_model_download_resumes_and_requires_official_file_and_revision_hashes(tmp_path,monkeypatch,case):
    data=b'verifiable local model data fixture'
    sha=hashlib.sha256(data).hexdigest()
    item=SimpleNamespace(rfilename='model.safetensors',lfs=SimpleNamespace(sha256=sha),size=len(data))
    def info(repo,**kwargs):
        return SimpleNamespace(sha='changed' if case=='wrong_revision' else kwargs['revision'],siblings=[item])
    monkeypatch.setitem(sys.modules,'huggingface_hub',SimpleNamespace(HfApi=lambda **kw:SimpleNamespace(model_info=info)))
    folder=tmp_path/'tts';folder.mkdir()
    partial=folder/'model.safetensors.download';partial.write_bytes(data[:7])
    requests=[]
    class Response:
        url='https://public-cdn.example/model'
        def __init__(self,offset):
            self.offset=offset;self.status_code=206 if offset else 200
            self.headers={'Content-Range':f'bytes {offset}-{len(data)-1}/{len(data)}'}
        def __enter__(self): return self
        def __exit__(self,*args): pass
        def raise_for_status(self): pass
        def iter_content(self,**kw): yield b'wrong data' if case=='wrong_hash' else data[self.offset:]
    def get(url,**kwargs):
        offset=int(kwargs['headers']['Range'].split('=')[1].split('-')[0]) if kwargs['headers'] else 0
        requests.append(offset);return Response(offset)
    monkeypatch.setitem(sys.modules,'requests',SimpleNamespace(get=get))
    if case!='resume':
        with pytest.raises(ValueError,match='download_hash_mismatch' if case=='wrong_hash' else 'revision_changed'):
            local_speech.install(tmp_path)
        assert not (folder/'manimind-model.json').exists()
        return
    local_speech.install(tmp_path)
    assert requests==[7,0]
    assert (folder/'model.safetensors').read_bytes()==data and not partial.exists()
    assert local_speech.model_identity(folder)['revision']==local_speech.TTS_REVISION
    local_speech.install(tmp_path)
    assert requests==[7,0]  # complete, verified files are not purchased or downloaded again
