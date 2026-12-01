"""Offline contracts for speculative work; fixtures never claim real speech."""
from copy import deepcopy
from pathlib import Path
import sys
import threading
from types import SimpleNamespace
import wave

import numpy as np
import pytest

from manimind import streaming_audio as stream
from manimind.artifact_store import write_json, read_project_output, write_project_output, output_path_for_key
from manimind.performance import RenderScheduler
from test_execution_control import plan
from test_performance import host
from test_local_speech import local_runtime
from production_fixtures import math_spec, visual_elements


def recording(folder, pcm=None, *, count=1000, rate=100, binding=None, status='complete'):
    folder.mkdir(parents=True,exist_ok=True)
    write_json(folder/'binding.json',{'take_id':folder.name,**(binding or {})})
    pcm = pcm if pcm is not None else np.arange(count,dtype='<i2').tobytes()
    count = len(pcm)//2
    chunks = folder/'chunks';chunks.mkdir(exist_ok=True)
    part = chunks/'000.pcm';part.write_bytes(pcm)
    value = {'version':1,'take_id':folder.name,'binding_sha256':stream.sha(folder/'binding.json'),
        'sample_width':2,'channels':1,'sample_rate':rate,'sample_count':count,'status':status,
        'chunks':[{'name':part.name,'start_sample':0,'end_sample':count,'sha256':stream.sha(part)}]}
    master = folder/'master.wav'
    with wave.open(str(master),'wb') as audio:
        audio.setparams((1,2,rate,0,'NONE','not compressed'));audio.writeframes(pcm)
    value['complete_audio_sha256']=stream.sha(master)
    write_json(folder/'prefix.json',value)
    return master


def asr_status(folder,words,first=0,last=None):
    value = stream.prefix(folder)
    audio = stream.snapshot(folder,first,last or value['sample_count'])
    path = folder/'asr'/(stream.digest([audio,words])+'.json')
    write_json(path,{'source':'asr','wav_sha256':audio['wav_sha256'],'inputs':{'snapshot':audio},
        'words':[{'text':w['text'],'start_seconds':(w['start_sample']-first)/value['sample_rate'],
                  'end_seconds':(w['end_sample']-first)/value['sample_rate']} for w in words]})
    return {'status':'running','take_id':value['take_id'],'binding_sha256':value['binding_sha256'],
            'windows':[{'path':str(path.resolve()),'sha256':stream.sha(path)}]}


class Tensor:
    def __init__(self,data):self.data=data
    def detach(self):return self
    def cpu(self):return self
    def float(self):return self
    def numpy(self):return self.data


class Decoder:
    def __init__(self):self.hook=None
    def register_forward_hook(self,hook):
        self.hook=hook
        return SimpleNamespace(remove=lambda:setattr(self,'hook',None))


@pytest.mark.parametrize('interrupt',[False,True])
def test_capture_matches_once_serialized_pcm_and_removes_hook(tmp_path,interrupt):
    import soundfile as sf
    folder=tmp_path/'take';write_json(folder/'binding.json',{'take_id':'take'})
    decoder=Decoder();model=SimpleNamespace(model=SimpleNamespace(audio_tower=SimpleNamespace(decoder=decoder)))
    values=np.linspace(-1.1,1.1,80,dtype=np.float32)
    try:
        with stream.capture(model,folder,10):
            for block in np.split(values,4):
                output=SimpleNamespace(audio=[Tensor(block)])
                assert decoder.hook(None,(),output) is None
            if interrupt:raise RuntimeError('generation interrupted')
    except RuntimeError:
        assert interrupt
    assert decoder.hook is None
    value=stream.prefix(folder)
    if interrupt:
        assert value['status']=='failed'
    else:
        master=tmp_path/'complete.wav';sf.write(master,values,10,subtype='PCM_16')
        assert stream.finish_capture(folder,master,True)['status']=='complete'
        snapshot=stream.snapshot(folder,10,50)
        stream.validate_snapshot(folder,snapshot)
        with wave.open(str(master),'rb') as audio:
            audio.setpos(10)
            assert stream.pcm_range(folder,value,10,50)==audio.readframes(40)


@pytest.mark.parametrize('failure',['nan','queue_full','disk'])
def test_failed_observer_keeps_generation_and_rejects_prefix(tmp_path,monkeypatch,failure):
    folder=tmp_path/'take';write_json(folder/'binding.json',{'take_id':'take'})
    decoder=Decoder();model=SimpleNamespace(model=SimpleNamespace(audio_tower=SimpleNamespace(decoder=decoder)))
    if failure=='queue_full':
        class FullQueue(stream.Queue):
            def put_nowait(self,value):raise stream.Full
        monkeypatch.setattr(stream,'Queue',FullQueue)
    if failure=='disk':
        original=Path.open
        def opened(path,*args,**kwargs):
            if path.suffix=='.pcm':raise OSError('simulated PCM write failure')
            return original(path,*args,**kwargs)
        monkeypatch.setattr(Path,'open',opened)
    with stream.capture(model,folder,10):
        values=np.array([float('nan')]) if failure=='nan' else np.zeros(40,dtype=np.float32)
        output=SimpleNamespace(audio=[Tensor(values)])
        assert decoder.hook(None,(),output) is None
    assert decoder.hook is None and stream.prefix(folder)['status']=='failed'
    with pytest.raises(ValueError,match='capture_failed'):
        stream.snapshot(folder,0,1)


@pytest.mark.parametrize('change',['chunk','binding','snapshot','path','range','rate'])
def test_immutable_snapshot_rejects_changes(tmp_path,change):
    folder=tmp_path/'take';recording(folder)
    ref=stream.snapshot(folder,0,300)
    if change=='chunk':(folder/'chunks/000.pcm').write_bytes(b'changed')
    if change=='binding':write_json(folder/'binding.json',{'take_id':'other'})
    if change=='snapshot':Path(ref['path']).write_bytes(b'changed')
    if change=='path':ref['path']=str(folder/'master.wav')
    if change=='range':ref['end_sample']=301
    if change=='rate':ref['sample_rate']=50
    with pytest.raises((ValueError,OSError)):
        stream.validate_snapshot(folder,ref)


def test_release_uses_actual_word_boundaries_and_never_guesses_tail():
    rows=[{'segment_id':'a','narration':'Hello,世界。'},{'segment_id':'b','narration':'Next words。'}]
    words=[{'text':'Hello','start_sample':10,'end_sample':80},
           {'text':'世界','start_sample':100,'end_sample':150},
           {'text':'Next','start_sample':200,'end_sample':250},
           {'text':' words','start_sample':300,'end_sample':350}]
    assert stream.paragraph_ranges(rows,words,100,400)==[
        {'segment_id':'a','start_sample':0,'end_sample':200}]
    assert len(stream.paragraph_ranges(rows,words,100,400,complete=True))==2
    assert stream.paragraph_ranges(rows,[{**words[0],'text':'Wrong'},*words[1:]],100,400)==[]
    assert stream.paragraph_ranges(rows,[words[0],{**words[1],'text':'世界Next'},words[3]],100,400)==[]


@pytest.mark.parametrize('crossing',[False,True])
def test_overlapping_windows_reuse_one_asr_and_preserve_absolute_measurements(tmp_path,monkeypatch,crossing):
    options={'asr_threads':1,'window_seconds':4,'overlap_seconds':1,'step_seconds':1}
    folder=tmp_path/'take';recording(folder,binding={'settings':options})
    models=[];calls=[]
    def model(*a,**kw):
        value=object();models.append(value);return value
    monkeypatch.setitem(sys.modules,'faster_whisper',SimpleNamespace(WhisperModel=model))
    monkeypatch.setattr('manimind.local_speech.model_identity',lambda _: {'revision':'fixture'})
    def recognize(model_dir,audio,output,**kwargs):
        calls.append(kwargs['loaded_model'])
        with wave.open(str(audio),'rb') as wav:duration=wav.getnframes()/wav.getframerate()
        words=[{'text':'word','start_seconds':i,'end_seconds':i+.5} for i in range(int(duration))]
        if crossing and len(calls)==1:
            words[-1]['start_seconds']=2.8
        write_json(output,{'source':'asr','wav_sha256':stream.sha(audio),'words':words})
    monkeypatch.setattr('manimind.local_speech.transcribe',recognize)
    stream.transcribe_stream(tmp_path,folder)
    status=stream.read_json(folder/'asr.json')
    words=stream.measured_words(folder,status)
    assert status['status']=='complete' and len(models)==1 and len(calls)>=3
    assert all(value is models[0] for value in calls)
    if crossing:
        second=stream.read_json(Path(status['windows'][1]['path']))['inputs']['snapshot']
        assert second['start_sample']==280
    else:
        assert [w['start_sample'] for w in words]==list(range(0,1000,100))
    report=Path(status['windows'][0]['path']);report.write_text('{}',encoding='utf-8')
    with pytest.raises(ValueError,match='report_changed'):stream.measured_words(folder,status)


def test_shared_compute_budget_waits_and_returns_all_reservations(host):
    scheduler=RenderScheduler(2)
    with scheduler.reserve('tts',6,memory_bytes=1024**3):
        with scheduler.reserve('asr',1,memory_bytes=1024**3):
            with scheduler.slot('manim','early') as threads:
                assert threads==1
    assert not scheduler.active and not scheduler.reserved
    cancelled=threading.Event();cancelled.set()
    with pytest.raises(Exception,match='reservation_cancelled'):
        with scheduler.reserve('asr',1,cancel=cancelled):pytest.fail('cancelled')
    assert not scheduler.reserved


def test_monitor_makes_visuals_while_one_take_is_still_running(plan,host,monkeypatch):
    from manimind.tts import TTSJob
    root=Path(plan.runtime_layout.project_context_dir)
    rows=[{'segment_id':'s1','narration':'First paragraph.'},{'segment_id':'s2','narration':'Next paragraph.'}]
    write_project_output(plan,'narration.script',{'script_outline':rows})
    write_json(root/'spoken-narration.json',{})
    first_seen=threading.Event();rendered=threading.Event();running=threading.Event()
    words=[{'text':'First paragraph','start_sample':0,'end_sample':100},
           {'text':'Next paragraph','start_sample':200,'end_sample':300}]
    def measured(folder,status):
        if len(status['windows'])==1:first_seen.set()
        return words
    monkeypatch.setattr(stream,'measured_words',measured)
    def process(command,**kwargs):
        folder=Path(command[-1]);value=stream.prefix(folder)
        status={'windows':[1],'take_id':folder.name,'binding_sha256':value['binding_sha256'],'status':'running'}
        write_json(folder/'asr.json',status)
        assert first_seen.wait(5)
        write_json(folder/'asr.json',{**status,'windows':[1,2]})
        assert rendered.wait(5)
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr('manimind.execution_control.run_logged_process',process)
    monkeypatch.setenv('MANIMIND_LOCAL_SPEECH_PYTHON','offline')
    monkeypatch.setenv('MANIMIND_LOCAL_ASR_MODEL_DIR','offline')
    monkeypatch.setenv('MANIMIND_STREAM_TTS_MEMORY_MB','1')
    monkeypatch.setenv('MANIMIND_STREAM_ASR_MEMORY_MB','1')
    def candidate(plan,session,folder,row,measured,status,scheduler):
        assert running.is_set() and set(scheduler.reserved)=={'tts','asr'}
        with scheduler.slot('manim','early') as threads:assert threads==1
        path=folder/'candidates/first/result.json'
        record={'context':{'context_dir':str(path.parent/'context')}}
        write_json(path,record);rendered.set();return record
    monkeypatch.setattr(stream,'make_candidate',candidate)
    calls=[]
    def synthesize(job):
        calls.append(1);folder=Path(job.stream_context['folder'])
        with job.stream_context['scheduler'].reserve('tts',6):
            running.set();master=recording(folder,status='running')
            job.stream_context['reference']={'path':str(folder),'binding_sha256':stream.sha(folder/'binding.json')}
            assert rendered.wait(5)
            running.clear()
        return str(master)
    job=TTSJob(plan.project_id,'all paragraphs',str(root/'audio.wav'),complete_narration=True)
    result,reference=stream.run_streamed_take(plan,'overlap',job,SimpleNamespace(synthesize=synthesize),rows)
    assert result.is_file() and len(calls)==1
    assert len(stream.read_json(Path(reference['candidates']['path']))['results'])==1
    assert not job.stream_context['scheduler'].reserved and not job.stream_context['scheduler'].active


@pytest.fixture
def candidate_take(plan,host,monkeypatch,request):
    from test_executor_review_flow import _install_executor_stubs
    from manimind.production_control import advance,decide,load_control,work_list
    from manimind import role_executor
    from manimind.stages import audio, dispatch
    _install_executor_stubs(monkeypatch)
    advance(plan,'original','fixture.json')
    decide(plan,'original',decision='approve')
    advance(plan,'original','fixture.json')
    root=Path(plan.runtime_layout.project_context_dir)
    script=read_project_output(plan,'narration.script')
    reading=stream.read_json(root/'spoken-narration.json')
    rows=audio._spoken_outline(script['script_outline'],''.join(r['narration'] for r in script['script_outline']),reading['candidate'])
    timing=stream.read_json(root/'timing_manifest.json')
    with wave.open(timing['complete_audio_path'],'rb') as audio:
        pcm,rate=audio.readframes(audio.getnframes()),audio.getframerate()
    folder=Path(plan.runtime_layout.session_context_root)/'original/audio-stream/fixture'
    script_path=output_path_for_key(plan,'original',plan.project_id+'.narration.script')
    master=recording(folder,pcm,rate=rate,binding={
        'script_sha256':stream.sha(script_path),'spoken_sha256':stream.sha(root/'spoken-narration.json')})
    chars=''.join(r['spoken_text'] for r in rows)
    step=len(pcm)//2//len(chars)
    words=[{'text':c,'start_sample':i*step,'end_sample':(i+1)*step} for i,c in enumerate(chars) if c.strip()]
    status=asr_status(folder,words)
    reference={'path':str(folder.resolve()),'binding_sha256':stream.sha(folder/'binding.json')}
    timing['stream_recording']=reference
    # Real gates receive a saved independent report fixture of the same PCM.
    report=root.parent.parent/'sessions/original/final-asr.json'
    write_json(report,{'wav_sha256':timing['complete_audio_sha256'],'transcript':{
        'source':'asr','wav_sha256':timing['complete_audio_sha256'],
        'words':[{'text':w['text'],'start_seconds':w['start_sample']/rate,'end_seconds':w['end_sample']/rate} for w in words]}})
    timing['audio_quality']['complete_take_review'].update(report_path=str(report),report_sha256=stream.sha(report))
    write_json(root/'timing_manifest.json',timing)
    monkeypatch.setenv('MANIMIND_STREAM_AUDIO','1');monkeypatch.setenv('MANIMIND_TTS_PROVIDER','vibevoice')
    state=load_control(plan)
    state.update(status='running',action='audio',active_work=work_list(plan,'audio'))
    # Recover a pre-retirement frozen take; new audio work no longer grants this.
    state['active_work']['stream_candidates'] = {'enabled': True}
    plan.production_context=state
    def planner(**kwargs):
        if kwargs['recipe'].name=='swiss-shot-plan':
            from production_fixtures import shot_plan_reply
            value=shot_plan_reply(kwargs['payload']['entries']);kwargs['validate'](value)
            return value,{'model':'offline'}
        payload=kwargs['payload'];scope=payload.get('candidate_scope')
        if scope:
            shot={'shot_id':scope['shot_prefix']+'one','text_spans':[{'start_char':0,'end_char':len(payload['full_text'])}],
                'start_sample':0,'end_sample':payload['measured_sample_markers'][-1],
                'renderer':getattr(request,'param','manim'),'title':'measured candidate','reason':'fixture','formula_refs':[],
                'worker_instructions':{'math_spec':math_spec(),'visual_elements':visual_elements(payload['full_text'])},
                'visual_beats':[{'action':'show object','start_fraction':0,'end_fraction':1}]}
            shots=[shot]
        else:
            shots=deepcopy(payload['locked_shots'])
            first=shots[-1]['end_sample'];start=shots[-1]['text_spans'][-1]['end_char']
            shots.append({'shot_id':'remaining','text_spans':[{'start_char':start,'end_char':len(payload['full_text'])}],
                'start_sample':first,'end_sample':payload['measured_sample_markers'][-1],
                'renderer':'manim','title':'remaining','reason':'fixture','formula_refs':[],
                'worker_instructions':{'math_spec':math_spec(),'visual_elements':visual_elements(payload['full_text'][start:])},
                'visual_beats':[{'action':'show remaining','start_fraction':0,'end_fraction':1}]})
        reply={'shots':shots,'storyboard_master':{},'handoff_notes':{}}
        kwargs['validate'](reply)
        return reply,{'model':'offline'}
    from manimind.execution_control import controlled_role
    from manimind.worker_adapters import _controlled_worker
    monkeypatch.setattr(role_executor,'call_json_role',controlled_role(planner))
    monkeypatch.setattr(dispatch,'render_with_worker',_controlled_worker(dispatch.render_with_worker))
    return plan,folder,rows,status,reference


def completed_candidate(take):
    plan,folder,rows,status,reference=take
    value=stream.prefix(folder)
    measured=stream.paragraph_ranges(rows,stream.measured_words(folder,status),value['sample_rate'],value['sample_count'])[0]
    scheduler=RenderScheduler(1)
    record=stream.make_candidate(plan,'original',folder,rows[0],measured,status,scheduler)
    result=Path(record['context']['context_dir']).parent/'result.json'
    index=folder/'candidates.json'
    write_json(index,{'results':[{'path':str(result),'sha256':stream.sha(result)}]})
    root=Path(plan.runtime_layout.project_context_dir)
    timing=stream.read_json(root/'timing_manifest.json')
    timing['stream_recording']={**reference,'candidates':{'path':str(index),'sha256':stream.sha(index)}}
    write_json(root/'timing_manifest.json',timing)
    return record


@pytest.mark.parametrize('candidate_take',['manim','html'],indirect=True)
def test_candidate_isolated_gates_and_formal_adoption_reuses_media(candidate_take,monkeypatch):
    from manimind.production_control import commit_storyboard,work_list
    from manimind.production_quality import require_audio_timing,require_preproduction
    from manimind.models import TaskStatus
    from manimind import role_executor
    from manimind.stages import dispatch, storyboard
    plan,folder,rows,status,reference=candidate_take
    parent_root=Path(plan.runtime_layout.project_context_dir)
    formal_before=(parent_root/'production-state.sqlite3').read_bytes()
    record=completed_candidate(candidate_take)
    assert (parent_root/'production-state.sqlite3').read_bytes()==formal_before
    assert not list((folder/'candidates').rglob('production-state.sqlite3'))
    assert record['context']['parent_project_dir']==str(parent_root.resolve())
    assert stream.ready_candidates(plan)
    # Reopening an already completed candidate preserves frozen ASR and bytes.
    measured={k:record['snapshot'][k] for k in ('start_sample','end_sample')}
    measured['segment_id']=rows[0]['segment_id']
    repeated=stream.make_candidate(plan,'original',folder,rows[0],measured,{**status,'status':'stopped'},RenderScheduler(1))
    assert repeated==record
    # Prefix scope cannot satisfy the formal recording/manuscript gates.
    scoped=deepcopy(plan)
    from dataclasses import replace
    scoped.runtime_layout=replace(plan.runtime_layout,project_context_dir=record['context']['context_dir'])
    scoped.production_context={'stream_candidate':record['context']}
    with pytest.raises(ValueError,match='complete_narration_required'):
        require_audio_timing(scoped,read_project_output(scoped,'narration.script'))
    with pytest.raises(ValueError):require_preproduction(read_project_output(scoped,'narration.script'),scoped)
    frozen=Path(record['context']['asr_status']['path'])
    frozen_before=frozen.read_bytes()
    state=plan.production_context
    state.update(action='storyboard',active_work=work_list(plan,'storyboard'))
    write_project_output(plan,'review.evidence',{'render_evidence':[{'task_id':'render.obsolete.manim'}]})
    previous=read_project_output(plan,'storyboard.master')
    ready=stream.ready_candidates
    candidate_checks=[]
    def checked(current):
        candidate_checks.append(current.project_id)
        return ready(current)
    monkeypatch.setattr(stream,'ready_candidates',checked)
    master=storyboard.build_storyboard(plan=plan,session_id='formal',cfg=object(),
        script=read_project_output(plan,'narration.script'),previous=previous,
        call_role=role_executor.call_json_role)
    assert len(candidate_checks)<=3
    monkeypatch.setattr(stream,'ready_candidates',ready)
    commit_storyboard(plan,'formal',master,previous,'offline')
    # Match the Graph's post-commit completion; audio no longer owns this task.
    from manimind.task_board import complete_task
    complete_task(plan, 'formal', 'plan.storyboard', 'coordinator')
    board=read_project_output(plan,'storyboard.master')
    assert board['stream_adoptions'] and len(board['shots'])==2
    adopted=board['shots'][0]['shot_id']
    renderer=board['shots'][0]['renderer']
    assert next(t for t in plan.execution_tasks if t.id==f'render.{adopted}.{renderer}').status==TaskStatus.COMPLETED
    assert read_project_output(plan,'review.evidence')['render_evidence'][0]['metadata']['stream_candidate']
    assert frozen.read_bytes()==frozen_before
    # Remaining dispatch cannot touch the adopted render task.
    pending=[s.id for s in plan.segments if s.id!=adopted]
    state.update(action='batch',targets=pending,active_work=work_list(plan,'batch',pending))
    from manimind.production_control import prepare_agent_work_refs
    prepare_agent_work_refs(plan,state)
    render=dispatch.render_with_worker
    def only_remaining(**kwargs):
        assert kwargs['segment'].id!=adopted
        return render(**kwargs)
    monkeypatch.setattr(dispatch,'render_with_worker',only_remaining)
    result=dispatch.run_dispatch_stage(plan=plan,session_id='formal',segment_ids=pending,
                                       call_role=role_executor.call_json_role)
    assert {r['segment_id'] for r in result['render_evidence']}=={adopted,'remaining'}


def test_formal_storyboard_revalidates_audio_after_model_wait(candidate_take,monkeypatch):
    from manimind import role_executor
    from manimind.production_control import work_list
    from manimind.stages.storyboard import build_storyboard
    plan,folder,*_=candidate_take
    completed_candidate(candidate_take)
    plan.production_context.update(action='storyboard',active_work=work_list(plan,'storyboard'))
    root=Path(plan.runtime_layout.project_context_dir)
    master=Path(stream.read_json(root/'timing_manifest.json')['complete_audio_path'])
    def changed_after_planning(**kwargs):
        result=role_executor.call_json_role(**kwargs)
        master.write_bytes(master.read_bytes()+b'changed after planning')
        return result
    with pytest.raises(ValueError,match='(audio|waveform|recording)'):
        build_storyboard(plan=plan,session_id='changed-after-planning',cfg=object(),
            script=read_project_output(plan,'narration.script'),
            previous=read_project_output(plan,'storyboard.master'),call_role=changed_after_planning)


@pytest.mark.parametrize('change',['master','media','script','asr','source','scope'])
def test_formal_adoption_discards_changed_candidate(candidate_take,change):
    plan,folder,*_=candidate_take
    record=completed_candidate(candidate_take)
    assert len(stream.ready_candidates(plan))==1
    if change=='master':
        timing=stream.read_json(Path(plan.runtime_layout.project_context_dir)/'timing_manifest.json')
        path=Path(timing['complete_audio_path']);path.write_bytes(path.read_bytes()+b'changed')
    elif change=='media':
        name=next(iter(record['files']));Path(name).write_bytes(b'changed')
    elif change=='script':write_project_output(plan,'narration.script',{'changed':True})
    elif change=='asr':Path(record['context']['asr_status']['path']).write_text('{}',encoding='utf-8')
    elif change=='source':Path(plan.source_bundle.paper_path).write_text('changed',encoding='utf-8')
    else:
        value=stream.read_json(folder/'prefix.json');value['status']='sealed';write_json(folder/'prefix.json',value)
    assert stream.ready_candidates(plan)==[]


def test_candidate_requests_share_parent_ledger_and_stop(candidate_take):
    from dataclasses import replace
    from manimind.execution_control import request_task,execute_request,ledger_summary,RequestBlocked
    from manimind.production_control import work_list
    plan,*_=candidate_take
    record=completed_candidate(candidate_take)
    candidate=deepcopy(plan)
    candidate.runtime_layout=replace(plan.runtime_layout,project_context_dir=record['context']['context_dir'])
    candidate.production_context={'stream_candidate':record['context'],'revisions':{}}
    candidate.production_context['active_work']=work_list(candidate,'storyboard')
    allowance=candidate.production_context['active_work']['allowed'][0]
    route=allowance['route'];calls=[]
    def request():
        with request_task(candidate,'offline',task_id='plan.storyboard',stage='plan',profile='script',
                          recipe='audio-visual-plan',dependencies=record['snapshot']):
            return execute_request(payload={'model':route['model'],'prompt':'measured paragraph'},
                route=route['name'],endpoint=route['endpoint'],send=lambda:(calls.append(1) or {'value':'ok'}))
    assert request()['value']=='ok'
    assert request()['_control']['cache_hit'] and calls==[1]
    parent=Path(plan.runtime_layout.project_context_dir)
    assert ledger_summary(parent)['sends']==1
    assert not (Path(candidate.runtime_layout.project_context_dir)/'request-ledger.sqlite3').exists()
    write_json(parent/'execution-policy.json',{'budget':{'amount':0,'currency':'USD'}})
    with pytest.raises(RequestBlocked,match='budget_requires_price'):
        with request_task(candidate,'offline',task_id='plan.storyboard',stage='plan',profile='script',
                          recipe='audio-visual-plan',dependencies='another candidate operation'):
            execute_request(payload={'model':route['model'],'prompt':'another measured paragraph'},
                route=route['name'],endpoint=route['endpoint'],send=lambda:pytest.fail('parent budget must block sending'))
    (parent/'stop-requested').touch()
    with pytest.raises(RequestBlocked,match='execution_stop_requested'):request()


def test_completed_take_receipt_restores_stream_after_missing_timing(plan,host,local_runtime,monkeypatch):
    from manimind.tts import TTSJob,build_tts_adapter
    root=Path(plan.runtime_layout.project_context_dir)
    rows=[{'segment_id':'s1','narration':'Whole take.'}]
    write_project_output(plan,'narration.script',{'script_outline':rows})
    write_json(root/'spoken-narration.json',{})
    for key in ('TTS','ASR'):monkeypatch.setenv('MANIMIND_'+key+'_CPU_THREADS','1')
    for key in ('TTS','ASR'):monkeypatch.setenv('MANIMIND_STREAM_'+key+'_MEMORY_MB','1')
    calls=[]
    def process(command,**kwargs):
        calls.append(command)
        assert command[command.index('--text')+1].endswith('.input.txt')
        folder=Path(command[command.index('--stream-dir')+1])
        binding=stream.read_json(folder/'binding.json')
        master=recording(folder,binding=binding)
        Path(command[command.index('--output')+1]).write_bytes(master.read_bytes())
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr('manimind.execution_control.run_logged_process',process)
    job=TTSJob(plan.project_id,'Whole take.',str(root/'output.wav'),complete_narration=True)
    adapter=build_tts_adapter('vibevoice')
    first,ref=stream.run_streamed_take(plan,'one',job,adapter,rows)
    assert first.is_file() and len(calls)==1
    assert not (root/'timing_manifest.json').exists()
    second,restored=stream.run_streamed_take(plan,'resumed',job,adapter,rows)
    assert second==first and restored==ref and len(calls)==1


def test_asr_wait_is_cancelled_when_single_core_take_fails(plan,host,monkeypatch):
    from contextlib import contextmanager
    from manimind.tts import TTSJob
    host['cpu_count']=1
    root=Path(plan.runtime_layout.project_context_dir)
    rows=[{'segment_id':'s1','narration':'whole'}]
    write_project_output(plan,'narration.script',{'script_outline':rows})
    write_json(root/'spoken-narration.json',{})
    requested=threading.Event()
    class ObservedScheduler(RenderScheduler):
        @contextmanager
        def reserve(self,kind,*args,**kwargs):
            if kind=='asr':requested.set()
            with super().reserve(kind,*args,**kwargs) as value:yield value
    monkeypatch.setattr('manimind.performance.RenderScheduler',ObservedScheduler)
    monkeypatch.setenv('MANIMIND_STREAM_ASR_MEMORY_MB','1')
    def process(command,**kwargs):
        stop=kwargs['stop_path']
        assert threading.Event().wait(.01) is False
        for _ in range(500):
            if stop.exists():return SimpleNamespace(returncode=1)
            threading.Event().wait(.01)
        pytest.fail('ASR process must be stopped by owning node')
    monkeypatch.setattr('manimind.execution_control.run_logged_process',process)
    monkeypatch.setenv('MANIMIND_LOCAL_SPEECH_PYTHON','offline')
    monkeypatch.setenv('MANIMIND_LOCAL_ASR_MODEL_DIR','offline')
    def fail(job):
        with job.stream_context['scheduler'].reserve('tts',1):
            recording(Path(job.stream_context['folder']),status='running')
            assert requested.wait(5)
            raise RuntimeError('take failed')
    job=TTSJob(plan.project_id,'Whole take.',str(root/'output.wav'),complete_narration=True)
    with pytest.raises(RuntimeError,match='take failed'):
        stream.run_streamed_take(plan,'cancel',job,SimpleNamespace(synthesize=fail),rows)
    assert not job.stream_context['scheduler'].reserved
    assert not any(t.name in {'prefix-asr','prefix-visuals'} for t in threading.enumerate())


def test_stream_audio_freezes_speech_settings_while_render_profile_changes(plan,host,local_runtime,monkeypatch):
    from manimind.production_control import work_list,load_control
    from manimind.execution_control import request_task,RequestBlocked
    from manimind import performance
    monkeypatch.setenv('MANIMIND_TTS_PROVIDER','vibevoice');monkeypatch.setenv('MANIMIND_STREAM_AUDIO','1')
    work=work_list(plan,'audio')
    assert str(performance.profile_path()) not in work['bindings']
    state=load_control(plan);state.update(status='running',active_work=work);plan.production_context=state
    scheduler=RenderScheduler(1)
    scheduler.observe(SimpleNamespace(returncode=0,metrics={'peak_memory_bytes':1024}),kind='html',frames=20)
    with request_task(plan,'offline',task_id='audio.complete_narration',stage='plan',profile='tts',
                      target='audio',dependencies='whole take'):pass
    monkeypatch.setenv('MANIMIND_STREAM_WINDOW_SECONDS','30')
    with pytest.raises(RequestBlocked,match='work_inputs_changed'):
        with request_task(plan,'offline',task_id='audio.complete_narration',stage='plan',profile='tts',
                          target='audio',dependencies='whole take'):pytest.fail('changed settings')
