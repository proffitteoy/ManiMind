
from manimind.stages import audio as audio_stage
from production_fixtures import freeze_control
"""Offline acceptance of real Humanizer gates and production boundaries."""
import hashlib
import json
from pathlib import Path
import sys

import pytest

from manimind import humanizer
from manimind.ingest import load_source_documents, production_brief
from manimind.models import SourceBundle
from manimind.ingest import load_source_context, document_payloads
from manimind.execution_control import run_logged_process
from test_execution_control import plan
from production_fixtures import understanding_reply


def evidence(tmp_path):
    path=tmp_path/'paper.md'
    path.write_text('给定一个向量，定义投影。投影满足 $P^2=P$，所以重复投影不改变结果。',encoding='utf-8')
    docs=humanizer.source_documents(load_source_documents(SourceBundle(str(path))))
    reply=understanding_reply({}, {'humanizer_sources':docs})
    return humanizer.understanding(docs,reply['humanizer_annotations'])


def review(item,text):
    anchor=item['annotations']['nodes'][0]['anchor']
    return {'document_id':item['document']['document_id'],
        'candidate_sha256':hashlib.sha256(text.encode()).hexdigest(),
        'reconstruction_sha256':item['reconstruction']['reconstruction_sha256'],
        'checks':[{'id':name,'start':0,'end':len(text),'quote':text,'status':'pass',
            'reason':'deterministic source review fixture','evidence':[anchor]}
            for name in ('hypotheses','dependencies','mechanisms','attribution','scope')]}


def test_real_humanizer_measures_current_prose_and_rejects_stale_review(tmp_path):
    item=evidence(tmp_path)
    text='重复投影不改变结果，因为 $P^2=P$。'
    receipt=humanizer.audit(item,text,text,review(item,text))
    assert receipt['statistics']['status']=='measured'
    assert receipt['statistics']['quality_score'] is None
    task=humanizer.stage('editorial',item,baseline=text,candidate=text,audit=receipt)
    assert task['measured_feedback']['text_sha256']==hashlib.sha256(text.encode()).hexdigest()
    humanizer.require_receipt(receipt,item,text,text)
    with pytest.raises(ValueError,match='humanizer_review_binding_mismatch'):
        humanizer.audit(item,text,text+'新条件。',review(item,text))
    with pytest.raises(ValueError,match='protection_blocked'):
        changed=text.replace('P^2=P','P^2=0')
        humanizer.audit(item,text,changed,review(item,changed))


@pytest.mark.parametrize('recipe_name,role,stage,skill', [
    ('explorer_recipe','explorer','summarize','paper-research'),
    ('planner_recipe','planner','plan','narrative-planning'),
    ('continuous_script_recipe','coordinator','plan','mathematician-humanizer'),
    ('swiss_shot_plan_recipe','coordinator','dispatch','storyboard'),
    ('svg_worker_recipe','svg_worker','dispatch','svg-animation'),
    ('manim_generate_recipe','manim_worker','dispatch','manim'),
    ('reviewer_recipe','reviewer','review','production-review'),
])
def test_workflow_skill_reaches_the_actual_role_prompt(plan,recipe_name,role,stage,skill):
    from manimind import prompt_system
    from manimind.models import PipelineStage
    bundle=prompt_system.build_prompt_bundle(plan=plan,session_id='offline-skills',role_id=role,
        stage=PipelineStage(stage),recipe=getattr(prompt_system,recipe_name)(),payload={})
    guide=prompt_system.load_skill_prompt(skill)
    assert bundle.system_prompt.count(guide)==1
    if skill=='mathematician-humanizer':
        video=humanizer.RESOURCES/'references/video-narration.md'
        assert video.read_text(encoding='utf-8') in bundle.system_prompt
        assert prompt_system.load_skill_prompt('storyboard') not in bundle.system_prompt
    if skill=='production-review':
        assert prompt_system.load_skill_prompt('delivery') in bundle.system_prompt


@pytest.mark.parametrize('recipe_name,role',[
    ('planner_recipe','planner'),('continuous_script_recipe','coordinator'),
    ('humanizer_edit_recipe','coordinator'),('script_repair_recipe','coordinator'),
    ('script_audit_recipe','reviewer')])
def test_original_video_research_reaches_actual_writing_and_audit_requests(plan,recipe_name,role):
    from manimind import prompt_system
    from manimind.models import PipelineStage
    reference=humanizer.RESOURCES/'references/video-explanation-research.md'
    bundle=prompt_system.build_prompt_bundle(plan=plan,session_id='offline-video-research',role_id=role,
        stage=PipelineStage.PLAN,recipe=getattr(prompt_system,recipe_name)(),payload={})
    assert bundle.system_prompt.count(reference.read_text(encoding='utf-8'))==1


def test_changed_or_missing_video_research_invalidates_prompt_inputs(tmp_path,monkeypatch):
    from manimind import prompt_system
    from manimind.execution_control import digest
    root=tmp_path/'mathematician-humanizer/references';root.mkdir(parents=True)
    path=root/'video-explanation-research.md'
    path.write_text(prompt_system.video_writing_research(),encoding='utf-8')
    monkeypatch.setattr(prompt_system,'SKILL_DIR',tmp_path)
    before=digest(prompt_system.continuous_script_recipe().extra_rules)
    path.write_text(path.read_text(encoding='utf-8')+'\n新的来源核对记录。',encoding='utf-8')
    assert digest(prompt_system.continuous_script_recipe().extra_rules)!=before
    path.unlink()
    with pytest.raises(FileNotFoundError):prompt_system.planner_recipe()


def test_missing_workflow_skill_stops_prompt_assembly(plan,tmp_path,monkeypatch):
    from manimind import prompt_system
    from manimind.models import PipelineStage
    monkeypatch.setattr(prompt_system,'SKILL_DIR',tmp_path)
    with pytest.raises(FileNotFoundError):
        prompt_system.build_prompt_bundle(plan=plan,session_id='offline-skills',role_id='planner',
            stage=PipelineStage.PLAN,recipe=prompt_system.planner_recipe(),payload={})


def test_inline_production_recipes_load_their_stage_skill(plan):
    from manimind import prompt_system
    from manimind.models import PipelineStage
    from manimind.review_evidence import unit_review_recipe
    visual=prompt_system.PromptRecipe('audio-visual-plan','画面','分镜','保持音轨','JSON')
    for recipe,role,stage,skill in [(visual,'coordinator',PipelineStage.PLAN,'storyboard'),
            (unit_review_recipe(),'reviewer',PipelineStage.REVIEW,'production-review')]:
        bundle=prompt_system.build_prompt_bundle(plan=plan,session_id='offline-inline-skills',
            role_id=role,stage=stage,recipe=recipe,payload={})
        assert prompt_system.load_skill_prompt(skill) in bundle.system_prompt


def test_real_graph_rejects_fabricated_source_quote(tmp_path):
    item=evidence(tmp_path)
    annotations=json.loads(json.dumps(item['annotations']))
    annotations['nodes'][0]['anchor']['quote']='并未出现的结论'
    with pytest.raises(ValueError,match='quote_not_in_unchanged_source'):
        humanizer.understanding([item['document']],annotations)


def test_typed_materials_override_legacy_paths_and_focus_is_not_evidence(plan,tmp_path):
    raw=Path(plan.source_bundle.paper_path)
    focus=tmp_path/'重点.md';focus.write_text('重点解释构造为何有用。',encoding='utf-8')
    plan.source_bundle=SourceBundle(paper_path='does-not-exist.pdf',documents=[
        {'path':str(raw),'role':'raw_material'},{'path':str(focus),'role':'focus_points'}])
    docs=load_source_context(plan)['docs']
    assert [d.doc_role for d in docs]==['raw_material','focus_points']
    assert document_payloads(docs)[1]['doc_role']=='focus_points'
    papers=humanizer.source_documents(docs)
    assert len(papers)==1 and papers[0]['source']==str(raw)
    assert production_brief(docs)[0]['text']==focus.read_text(encoding='utf-8')


def test_full_narration_has_lossless_paragraph_spans_without_scene_quota():
    text='\n\n第一个完整论证。它还需要解释。\n\n第二个论证。\n\n第三个论证。'
    rows=humanizer.text_outline(text,{'central_question':'问题','throughline':'构造','ending_answer':'结果'},segment_ids=['old'])
    assert len(rows)==3
    assert ''.join(text[r['start_char']:r['end_char']] for r in rows)==text
    with pytest.raises(ValueError,match='segmentation'):
        humanizer.bind_text(text,[{**rows[0],'narration':'摘要'}])


def test_focus_coverage_requires_actual_narration_or_explicit_omission():
    brief=[{'path':'重点.md','text':'解释构造。'}]
    check={'path':'重点.md','start_char':0,'end_char':5,'source_quote':'解释构造。','status':'covered','narration_quote':'构造'}
    humanizer.focus_coverage(brief,[check],'这里解释构造。')
    with pytest.raises(ValueError,match='unsupported'):
        humanizer.focus_coverage(brief,[check],'无关正文。')
    humanizer.focus_coverage(brief,[{**check,'status':'omitted','reason':'原始资料不足，留待核对'}],'无关正文。')


def test_child_logs_are_streamed_and_credentials_redacted(tmp_path,monkeypatch,capsys):
    secret='private-test-token-123456789'
    monkeypatch.setenv('MANIMIND_TEST_API_KEY',secret)
    log=tmp_path/'process.log'
    result=run_logged_process([sys.executable,'-u','-c',
        'import os; print("[manimind] stage complete"); print("Bearer "+os.environ["MANIMIND_TEST_API_KEY"])'],log_path=log)
    assert result.returncode==0 and 'stage complete' in capsys.readouterr().out
    assert secret not in log.read_text(encoding='utf-8') and secret not in result.stdout


def test_complete_narration_calls_tts_once_then_slices_the_same_pcm(plan,tmp_path,monkeypatch):
    from manimind.stages.audio import synthesize_and_build_timing
    from production_fixtures import install_voice
    from manimind import tts
    import wave
    install_voice(monkeypatch)
    adapter=tts.build_tts_adapter('fixture')
    calls=[]
    def synthesize(job):
        calls.append(job)
        return adapter.synthesize(job)
    from types import SimpleNamespace
    monkeypatch.setattr(tts,'build_tts_adapter',lambda _:SimpleNamespace(synthesize=synthesize))
    monkeypatch.setenv('MANIMIND_TTS_PROVIDER','command')
    rows=[{'segment_id':'s1','narration':'第一个完整句子。'},{'segment_id':'s2','narration':'第二个完整句子。'}]
    result=synthesize_and_build_timing(plan=plan,session_id='offline',storyboard_outline=rows,handoff_notes={},cfg=None,only_segments=['s1'])
    assert len(calls)==1 and calls[0].complete_narration
    assert calls[0].script_text==''.join(row['narration'] for row in rows)
    assert result['synthesis_scope']=='complete_narration'
    with wave.open(result['complete_audio_path'],'rb') as audio:
        complete=audio.readframes(audio.getnframes())
    slices=[]
    for segment in result['segments'].values():
        with wave.open(segment['audio_path'],'rb') as audio:
            slices.append(audio.readframes(audio.getnframes()))
    assert b''.join(slices)==complete
    from manimind.post_produce import _join_locked_audio
    assert _join_locked_audio(plan,['s1','s2'],tmp_path/'unused.wav')==result['complete_audio_path']
    assert not (tmp_path/'unused.wav').exists()


def test_audio_reuse_rejects_changed_spoken_skill_rules(plan,monkeypatch):
    from manimind import prompt_system
    from manimind.stages.audio import synthesize_and_build_timing
    from manimind.production_quality import require_audio_timing
    from production_fixtures import install_voice
    install_voice(monkeypatch)
    monkeypatch.setenv('MANIMIND_TTS_PROVIDER','command')
    rows=[{'segment_id':'s1','narration':'第一个完整句子。'},
          {'segment_id':'s2','narration':'第二个完整句子。'}]
    timing=synthesize_and_build_timing(plan=plan,session_id='offline-policy',
        storyboard_outline=rows,handoff_notes={},cfg=None)
    path=Path(plan.runtime_layout.project_context_dir)/'timing_manifest.json'
    path.write_text(json.dumps(timing,ensure_ascii=False),encoding='utf-8')
    script={'script_outline':rows,'narrative_contract':{}}
    require_audio_timing(plan,script)
    instructions=prompt_system.spoken_reading_instructions()
    monkeypatch.setattr(prompt_system,'spoken_reading_instructions',
        lambda:(instructions[0]+'\n更新读法规则',instructions[1]))
    with pytest.raises(ValueError,match='spoken_narration_policy_changed'):
        require_audio_timing(plan,script)


def test_complete_take_quality_failure_does_not_regenerate_or_swap_sentences(plan,monkeypatch):
    from production_fixtures import install_voice
    from manimind import tts
    from manimind.stages.audio import synthesize_and_build_timing
    from types import SimpleNamespace
    install_voice(monkeypatch)
    adapter=tts.build_tts_adapter('fixture');calls=[]
    def synthesize(job):
        calls.append(job);return adapter.synthesize(job)
    monkeypatch.setattr(tts,'build_tts_adapter',lambda _:SimpleNamespace(synthesize=synthesize))
    monkeypatch.setattr('manimind.audio_quality.check_complete_take',lambda path,*_,**__: {
        'status':'block','issues':['asr_repetition_suspect'],'wav_sha256':hashlib.sha256(path.read_bytes()).hexdigest()})
    result=synthesize_and_build_timing(plan=plan,session_id='offline',storyboard_outline=[
        {'segment_id':'s1','narration':'第一句。第二句。'}],handoff_notes={},cfg=None)
    assert len(calls)==1 and Path(result['complete_audio_path']).is_file()
    assert result['audio_quality']['status']=='advisory'
    assert result['audio_quality']['issues']==['asr_repetition_suspect']
    assert (Path(plan.runtime_layout.project_context_dir)/'timing_manifest.json').is_file()


@pytest.mark.parametrize('mode',['pass','block','bad_span','changed_prose','span_rewrites_prose','copied_example_sha'])
def test_api_spoken_reading_part_audits_exact_replacements_and_reuses_passed_artifact(plan,monkeypatch,mode):
    from manimind.stages.audio import prepare_spoken_narration
    source='空间 R⁹，模型 Transformer，对应一个区间 (b,d)。'
    replacements=[]
    for written,spoken,kind in [('R⁹','nine dimensional real space','mathematics'),('Transformer','Transformer','english'),
                               ('(b,d)','from b to d, excluding both endpoints','mathematics')]:
        start=source.index(written)
        replacements.append({'start_char':start,'end_char':start+len(written),'written':written,'spoken':spoken,'kind':kind})
    converted=source.replace('R⁹','nine dimensional real space').replace('Transformer','Transformer').replace('(b,d)','from b to d, excluding both endpoints')
    calls=[]
    def generate(**kwargs):
        payload=json.loads(kwargs['prompt']);calls.append(kwargs['role_id'])
        prompt_name='spoken-reading.md' if kwargs['role_id']=='coordinator' else 'spoken-reading-audit.md'
        prompt_path=Path(__file__).resolve().parents[1]/'resources/prompts/shared'/prompt_name
        from manimind.prompt_system import load_skill_prompt
        readings=(Path(__file__).resolve().parents[1]/'resources/skills/speech-production/references/mathematical-readings.md').read_text(encoding='utf-8')
        assert kwargs['instructions']==load_skill_prompt('speech-production')+'\n\n'+readings+'\n\n'+prompt_path.read_text(encoding='utf-8')
        assert all(tag in kwargs['instructions'] for tag in ('<positive_examples>','<counterexamples>','<worked_example>','JSON'))
        assert payload['full_narration']==source
        assert payload['source_spans']==[{k:r[k] for k in ('start_char','end_char','written')} for r in replacements]
        assert '138faa3fbdcc7c5c876d782776d06a81bc92016bb11e84ca96a7e59a3a02b6b9' not in kwargs['prompt']
        if kwargs['role_id']=='coordinator':
            import copy
            response={'source_sha256':payload['source_sha256'],'replacements':copy.deepcopy(replacements),'full_spoken_text':converted}
            if mode=='bad_span':response['replacements'][0]['start_char']+=1
            if mode=='changed_prose':response['full_spoken_text']='改了正文。'+converted
            if mode=='copied_example_sha':response['source_sha256']='138faa3fbdcc7c5c876d782776d06a81bc92016bb11e84ca96a7e59a3a02b6b9'
            if mode=='span_rewrites_prose':
                response['replacements']=[{'start_char':0,'end_char':len(source),'written':source,'spoken':'改写普通中文。','kind':'mathematics'}]
                response['full_spoken_text']='改写普通中文。'
        else:
            response={'candidate_sha256':payload['candidate_sha256'],'status':'block' if mode=='block' else 'pass',
                'checks':[{'name':name,'status':'block' if mode=='block' else 'pass','evidence':'逐项核对原稿和转换结果'}
                          for name in ('mathematics','english','coverage','repetition')]}
        return kwargs['validate'](response),{'route':'offline_stub'}
    monkeypatch.setattr('manimind.stages.audio.generate_json_for_role',generate)
    rows=[{'segment_id':'s1','narration':source}]
    if mode!='pass':
        with pytest.raises(ValueError,match='spoken_reading_'):
            prepare_spoken_narration(plan,'offline',rows,object())
        assert calls==(['coordinator','reviewer']*4 if mode=='block' else ['coordinator'])
        return
    result=prepare_spoken_narration(plan,'offline',rows,object())
    assert calls==['coordinator','reviewer'] and result[0]['spoken_text']==converted
    assert rows[0]['narration']==source
    assert prepare_spoken_narration(plan,'offline',rows,object())==result
    assert calls==['coordinator','reviewer']
    # Production must send this API result, rather than reapplying a dictionary
    # or passing unconverted mathematical notation to the voice provider.
    from production_fixtures import install_voice
    from manimind import tts
    from types import SimpleNamespace
    install_voice(monkeypatch)
    monkeypatch.setattr(audio_stage,'prepare_spoken_narration',prepare_spoken_narration)
    adapter=tts.build_tts_adapter('fixture');sent=[]
    def synthesize(job):
        sent.append(job);return adapter.synthesize(job)
    monkeypatch.setattr(tts,'build_tts_adapter',lambda *_:SimpleNamespace(synthesize=synthesize))
    monkeypatch.setenv('MANIMIND_TTS_PROVIDER','command')
    audio_stage.synthesize_and_build_timing(plan=plan,session_id='offline',storyboard_outline=rows,handoff_notes={},cfg=object())
    assert [job.script_text for job in sent]==[converted] and calls==['coordinator','reviewer']
    assert sent[0].language=='auto'
    path=Path(plan.runtime_layout.project_context_dir)/'spoken-narration.json'
    cached=json.loads(path.read_text(encoding='utf-8'));cached['audit']['checks'][0]['status']='block'
    path.write_text(json.dumps(cached),encoding='utf-8')
    with pytest.raises(ValueError,match='audit_invalid'):
        prepare_spoken_narration(plan,'offline',rows,object())


@pytest.mark.parametrize('resume',[False,True])
def test_spoken_audit_drives_targeted_repair_and_reaudits_current_candidate(plan,monkeypatch,resume):
    from manimind.stages.audio import prepare_spoken_narration
    from manimind.execution_control import request_task
    source='模型 KNN。'
    rows=[{'segment_id':'s1','narration':source}]
    if resume:
        from manimind.runtime_store import _write_json
        _write_json(Path(plan.runtime_layout.project_context_dir)/'execution-policy.json',{'max_repair_rounds':1})
    calls=[];scopes=[]
    blocked_evidence='KNN候选K N N N多出一个N，应保留K-N-N三个字母。'
    def tracked_scope(*args,**kwargs):
        scopes.append(kwargs)
        return request_task(*args,**kwargs)
    monkeypatch.setattr('manimind.execution_control.request_task',tracked_scope)
    def generate(**kwargs):
        payload=json.loads(kwargs['prompt']);calls.append(kwargs['role_id'])
        assert payload['full_narration']==source
        if kwargs['role_id']=='coordinator':
            if len(calls)>1:
                previous=payload['previous_candidate']
                audit=payload['audit_feedback']
                assert previous['replacements'][0]['spoken']=='K N N N'
                assert audit['candidate_sha256']==hashlib.sha256(json.dumps(previous,ensure_ascii=False,
                    sort_keys=True,separators=(',',':')).encode()).hexdigest()
                assert any(c['evidence']==blocked_evidence for c in audit['checks'])
                assert '定向修复' in kwargs['instructions']
            spoken='K N N' if len(calls)>=(5 if resume else 3) else 'K N N N'
            value={'source_sha256':payload['source_sha256'],'replacements':[{
                'start_char':3,'end_char':6,'written':'KNN','spoken':spoken,'kind':'english'}],
                'full_spoken_text':'模型 '+spoken+'。'}
        else:
            assert 'previous_candidate' not in payload and 'audit_feedback' not in payload
            passed=payload['candidate']['replacements'][0]['spoken']=='K N N'
            value={'candidate_sha256':payload['candidate_sha256'],'status':'pass' if passed else 'block',
                'checks':[{'name':name,'status':'block' if not passed and name=='english' else 'pass',
                    'evidence':blocked_evidence if not passed and name=='english' else '逐项核对本次候选。'}
                    for name in ('mathematics','english','coverage','repetition')]}
        return kwargs['validate'](value),{'request':{'attempt_id':len(calls)}}
    monkeypatch.setattr('manimind.stages.audio.generate_json_for_role',generate)
    path=Path(plan.runtime_layout.project_context_dir)/'spoken-narration.json'
    if resume:
        with pytest.raises(ValueError,match='spoken_reading_audit_blocked'):
            prepare_spoken_narration(plan,'first',rows,object())
        assert calls==['coordinator','reviewer']*2
        from manimind.production_assets import spoken_record
        failed=spoken_record(plan,include_pending=True)
        assert not path.exists()  # Rejected candidate belongs to this session.
        assert failed['status']==failed['audit']['status']=='block'
    result=prepare_spoken_narration(plan,'resumed',rows,object())
    assert result[0]['spoken_text']=='模型 K N N。' and rows[0]['narration']==source
    assert calls==['coordinator','reviewer']*(3 if resume else 2)
    repaired=json.loads(path.read_text(encoding='utf-8'))
    assert repaired['status']==repaired['audit']['status']=='pass'
    assert repaired['audit']['candidate_sha256']==repaired['candidate_sha256']
    repairs=[s for s in scopes if s['recipe']=='spoken-reading:repair']
    assert len(repairs)==(2 if resume else 1)
    if resume:
        assert repairs[0]['dependencies']!=repairs[1]['dependencies']
    before=list(calls)
    assert prepare_spoken_narration(plan,'cached',rows,object())==result
    assert calls==before


@pytest.mark.parametrize('resume',[False,True])
def test_spoken_repair_continues_through_real_ledger_when_first_repair_is_unchanged(plan,monkeypatch,resume):
    from manimind.stages.audio import prepare_spoken_narration
    from manimind.execution_control import ledger_summary
    from manimind.production_control import load_control, state_path, work_list
    from manimind.runtime_store import _write_json
    from test_execution_control import config, Response
    cfg=config();calls=[]
    if resume:
        _write_json(Path(plan.runtime_layout.project_context_dir)/'execution-policy.json',{'max_repair_rounds':1})
    monkeypatch.setattr('manimind.llm_client.load_llm_runtime_config',lambda **_:cfg)
    monkeypatch.setenv('MANIMIND_TTS_PROVIDER','command')
    work=work_list(plan,'audio')
    assert all(row['planned_operations']==(2 if resume else 4) for row in work['allowed'] if row['profile']!='tts')
    state=load_control(plan);state.update(status='running',action='audio',active_work=work)
    freeze_control(plan,state)
    def send(req,timeout):
        body=json.loads(req.data);payload=json.loads(body['messages'][1]['content'])
        if 'candidate' in payload:
            calls.append('audit')
            passed=payload['candidate']['replacements'][0]['spoken']=='K N N'
            value={'candidate_sha256':payload['candidate_sha256'],'status':'pass' if passed else 'block',
                'checks':[{'name':name,'status':'block' if name=='english' and not passed else 'pass',
                           'evidence':'核对KNN三个字母的读法。'}
                          for name in ('mathematics','english','coverage','repetition')]}
        else:
            calls.append('repair' if 'previous_candidate' in payload else 'initial')
            spoken='K N N' if calls.count('repair')==2 else 'K N N N'
            value={'source_sha256':payload['source_sha256'],'replacements':[{
                'start_char':3,'end_char':6,'written':'KNN','spoken':spoken,'kind':'english'}],
                'full_spoken_text':'模型 '+spoken+'。'}
        return Response({'choices':[{'message':{'content':json.dumps(value,ensure_ascii=False)}}],
                         'usage':{'prompt_tokens':10,'completion_tokens':4}})
    monkeypatch.setattr('manimind.llm_client._open_model_http',send)
    rows=[{'segment_id':'s1','narration':'模型 KNN。'}]
    if resume:
        with pytest.raises(ValueError,match='spoken_reading_audit_blocked'):
            prepare_spoken_narration(plan,'first',rows,cfg)
        assert calls==['initial','audit','repair']
    result=prepare_spoken_narration(plan,'resumed',rows,cfg)
    assert result[0]['spoken_text']=='模型 K N N。'
    assert calls==['initial','audit','repair','repair','audit']
    assert prepare_spoken_narration(plan,'cached',rows,cfg)==result
    summary=ledger_summary(Path(plan.runtime_layout.project_context_dir))
    assert summary['sends']==5 and summary['unresolved_sends']==0


def test_spoken_reading_receives_computed_spans_for_repeats_unicode_and_spaced_formulas(plan,monkeypatch):
    from manimind.stages.audio import prepare_spoken_narration
    rows=[{'segment_id':'s1','narration':'观察😀，空间 R⁹，满足 N≥(d−1)τ。\n'},
          {'segment_id':'s2','narration':'再看 R⁹，使用 STFT–CNN-16，取 𝑥(t + τ)。'}]
    source=''.join(row['narration'] for row in rows)
    readings={'R⁹':'nine dimensional real space','N≥(d−1)τ':'N is greater than or equal to the product of the quantity d minus one and tau',
              'STFT–CNN-16':'S T F T, C N N sixteen','𝑥(t + τ)':'x evaluated at t plus tau'}
    expected=[];cursor=0
    for written in ('R⁹','N≥(d−1)τ','R⁹','STFT–CNN-16','𝑥(t + τ)'):
        start=source.index(written,cursor);cursor=start+len(written)
        expected.append({'start_char':start,'end_char':cursor,'written':written})
    calls=[]
    def generate(**kwargs):
        payload=json.loads(kwargs['prompt']);calls.append(kwargs['role_id'])
        assert payload['source_spans']==expected
        assert payload['paragraph_boundaries']==[len(rows[0]['narration'])]
        assert all(source[s['start_char']:s['end_char']]==s['written'] for s in expected)
        if kwargs['role_id']=='coordinator':
            replacements=[{**s,'spoken':readings[s['written']],
                'kind':'english' if s['written']=='STFT–CNN-16' else 'mathematics'} for s in payload['source_spans']]
            parts=[];cursor=0
            for replacement in replacements:
                parts.extend([source[cursor:replacement['start_char']],replacement['spoken']])
                cursor=replacement['end_char']
            parts.append(source[cursor:])
            value={'source_sha256':payload['source_sha256'],'replacements':replacements,'full_spoken_text':''.join(parts)}
        else:
            value={'candidate_sha256':payload['candidate_sha256'],'status':'pass','checks':[
                {'name':name,'status':'pass','evidence':'按给定逐字区间核对读法和完整原稿'}
                for name in ('mathematics','english','coverage','repetition')]}
        return kwargs['validate'](value),{'route':'offline_stub'}
    monkeypatch.setattr('manimind.stages.audio.generate_json_for_role',generate)
    result=prepare_spoken_narration(plan,'offline',rows,object())
    spoken=''.join(row['spoken_text'] for row in result)
    assert calls==['coordinator','reviewer'] and spoken.count('nine dimensional real space')==2
    assert '观察😀，空间 ' in spoken and '\n再看 ' in spoken
    assert ''.join(row['narration'] for row in result)==source


def test_spoken_prompt_worked_examples_have_real_offsets_and_hashes():
    import re
    from manimind.execution_control import digest
    root=Path(__file__).resolve().parents[1]/'resources/prompts/shared'
    examples=[]
    for name in ('spoken-reading.md','spoken-reading-audit.md'):
        text=(root/name).read_text(encoding='utf-8')
        example=re.search(r'<worked_example>(.*?)</worked_example>',text,re.S)[1]
        source=json.loads(re.search(r'<input_json>(.*?)</input_json>',example,re.S)[1])
        result=json.loads(re.search(r'<output_json>(.*?)</output_json>',example,re.S)[1])
        assert source['source_sha256']==hashlib.sha256(source['full_narration'].encode()).hexdigest()
        examples.append((source,result))
    source,candidate=examples[0]
    cursor=0;parts=[]
    for item in candidate['replacements']:
        start,end=item['start_char'],item['end_char']
        assert source['full_narration'][start:end]==item['written']
        parts.extend([source['full_narration'][cursor:start],item['spoken']]);cursor=end
    parts.append(source['full_narration'][cursor:])
    assert ''.join(parts)==candidate['full_spoken_text']
    review_input,review_output=examples[1]
    assert review_input['candidate']==candidate
    assert review_input['candidate_sha256']==review_output['candidate_sha256']==digest(candidate)
    assert {check['name'] for check in review_output['checks']}=={'mathematics','english','coverage','repetition'}
    assert all(check['status']=='pass' for check in review_output['checks'])


@pytest.mark.parametrize('written,spoken,accepted',[
    ('𝑥','x',True),('b₁','b sub one',True),('𝑥','𝑥',False),('b₁','b sub ₁',False)])
def test_api_reading_uses_unicode_codepoints_and_rejects_residual_math_glyphs(plan,monkeypatch,written,spoken,accepted):
    from manimind.stages.audio import prepare_spoken_narration
    source='取 '+written+'。';calls=[]
    def generate(**kwargs):
        payload=json.loads(kwargs['prompt']);calls.append(kwargs['role_id'])
        if kwargs['role_id']=='coordinator':
            value={'source_sha256':payload['source_sha256'],'replacements':[{
                'start_char':2,'end_char':2+len(written),'written':written,'spoken':spoken,'kind':'mathematics'}],
                'full_spoken_text':'取 '+spoken+'。'}
        else:
            value={'candidate_sha256':payload['candidate_sha256'],'status':'pass','checks':[
                {'name':name,'status':'pass','evidence':'当前单一符号保留原身份，中文前后文不变'}
                for name in ('mathematics','english','coverage','repetition')]}
        return kwargs['validate'](value),{'route':'offline_stub'}
    monkeypatch.setattr('manimind.stages.audio.generate_json_for_role',generate)
    rows=[{'segment_id':'s1','narration':source}]
    if accepted:
        assert prepare_spoken_narration(plan,'offline',rows,object())[0]['spoken_text']=='取 '+spoken+'。'
        assert calls==['coordinator','reviewer']
    else:
        with pytest.raises(ValueError,match='unconverted_notation'):
            prepare_spoken_narration(plan,'offline',rows,object())
        assert calls==['coordinator']


def test_pending_full_manuscript_matches_current_audit_without_legacy_scene_body(plan,tmp_path):
    from manimind.simple_console import _pending_script
    from manimind.runtime_store import _write_json
    from manimind.production_quality import script_content,fingerprint
    text='这是完整待审正文。\n\n后段承接前段结果。'
    narrative={'central_question':'问题','throughline':'推理','ending_answer':'结论'}
    rows=humanizer.text_outline(text,narrative,segment_ids=[s.id for s in plan.segments])
    folder=Path(plan.runtime_layout.session_context_root)/'new'/ 'script-preparation'
    _write_json(folder/'draft.json',{'recipe':'humanizer-editorial','writing_version':3,
        'response':{'full_narration':text,'narrative_contract':narrative,'script_outline':[]}})
    _write_json(folder/'audit.json',{'recipe':'script-preflight','response':{
        'candidate_sha256':fingerprint(script_content(rows,narrative)),'summary':'待核条件'}})
    draft,audit=_pending_script(plan,{'session_id':'new'})
    assert draft['full_narration']==text and audit['summary']=='待核条件'


def test_legacy_resume_previews_reaudit_and_keeps_original_decisions_on_disk(plan):
    from manimind.production_control import load_control,state_path
    from manimind.runtime_store import _write_json
    from manimind.artifact_store import output_path_for_key
    original={'version':1,'status':'blocked','action':'audio',
        'approvals':[{'checkpoint':'script','binding':'historical'}]}
    _write_json(state_path(plan),original)
    _write_json(output_path_for_key(plan,'old',f'{plan.project_id}.narration.script'),
        {'project_id':plan.project_id,'planner_brief':{},'script_outline':[]})
    before=state_path(plan).read_bytes()
    preview=load_control(plan)
    assert preview['action']=='facts' and preview['approvals']==[]
    assert preview['legacy_approvals']==original['approvals']
    assert preview['script_draft'] and state_path(plan).read_bytes()==before


@pytest.mark.parametrize('source,converted',[
    ('We use Transformer and GRU in 2026.','We use Transformer and GRU in 2026.'),
    ('我们使用 Transformer，with GRU in 2026。','我们使用 Transformer，with GRU in 2026。'),
    ('Let x = (a+b)/c.','Let x equals the sum of a and b divided by c.'),
    (r'Consider $\frac{a+b}{c}$.','Consider the sum of a and b divided by c.'),
    ('We evaluate sin t.','We evaluate sine of t.'),
])
def test_bilingual_reading_preserves_prose_and_uses_english_math(plan,monkeypatch,source,converted):
    from manimind.stages.audio import prepare_spoken_narration
    calls=[]
    def generate(**kwargs):
        payload=json.loads(kwargs['prompt']);calls.append(kwargs['role_id'])
        assert payload['full_narration']==source
        if kwargs['role_id']=='coordinator':
            # English text may share a computed span with an expression. The
            # converter preserves the prose within that exact span as well.
            spans=payload['source_spans']
            if source.isascii():
                assert spans==[{'start_char':0,'end_char':len(source),'written':source}]
            replacements=[] if source==converted else [{**spans[0],'spoken':converted,'kind':'mathematics'}]
            value={'source_sha256':payload['source_sha256'],'replacements':replacements,'full_spoken_text':converted}
        else:
            value={'candidate_sha256':payload['candidate_sha256'],'status':'pass','checks':[
                {'name':name,'status':'pass','evidence':'保留本次中英文正文，公式按英文结构读法核对。'}
                for name in ('mathematics','english','coverage','repetition')]}
        return kwargs['validate'](value),{'route':'offline_stub'}
    monkeypatch.setattr('manimind.stages.audio.generate_json_for_role',generate)
    rows=[{'segment_id':'s1','narration':source}]
    result=prepare_spoken_narration(plan,'offline',rows,object())
    assert result[0]['spoken_text']==converted and result[0]['narration']==source
    assert prepare_spoken_narration(plan,'cached',rows,object())==result
    assert calls==['coordinator','reviewer']


@pytest.mark.parametrize('spoken',['九维实数空间','b sub ₁','x = two'])
def test_bilingual_reading_rejects_chinese_math_and_residual_notation(plan,monkeypatch,spoken):
    from manimind.stages.audio import prepare_spoken_narration
    def generate(**kwargs):
        assert kwargs['role_id']=='coordinator'
        payload=json.loads(kwargs['prompt'])
        return kwargs['validate']({'source_sha256':payload['source_sha256'],
            'replacements':[{'start_char':2,'end_char':4,'written':'R⁹','spoken':spoken,'kind':'mathematics'}],
            'full_spoken_text':'在 '+spoken+'。'}),{}
    monkeypatch.setattr('manimind.stages.audio.generate_json_for_role',generate)
    with pytest.raises(ValueError,match='spoken_reading_(english_required|unconverted_notation)'):
        prepare_spoken_narration(plan,'offline',[{'segment_id':'s1','narration':'在 R⁹。'}],object())
