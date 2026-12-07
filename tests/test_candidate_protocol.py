"""Production candidate tools, settled context cycles and immutable draft references."""
from dataclasses import replace
import hashlib
import json
from pathlib import Path

import pytest
from langchain_core.messages import HumanMessage

from test_agent_harness import worker, plan, sha, install, call
from test_execution_control import config
from test_worker_frames import renderer, install_wire, images_in, PNG_SHA
from manimind import agent_harness as harness
from manimind.candidate_protocol import prepare_edit
from manimind.execution_control import current_task, request_task, digest, RequestBlocked
from manimind.llm_client import LLMRuntimeConfig


def run(worker, *, images=False, wire='chat_completions', check=None, initial=None, protocol=True):
    route = replace(config().worker,wire_api=wire,supports_images=images)
    with request_task(worker['plan'],'candidate-test',task_id='render.s2.manim',stage='dispatch',profile='manim',
                      target='s2',dependencies='candidate-input',recipe='render'):
        work=current_task().get('work') or {'work_id':'candidate-protocol-fixture'}
        work.update(candidate_protocol=1 if protocol else 0,
                    visual_checkpoint={'enabled':True,'require_frame_reads':True})
        current_task()['work']=work
        return harness.run_worker_agent(cfg=LLMRuntimeConfig(route,route,route),role_id='manim_worker',
            instructions='Only the declared mathematical construction.',prompt='Preserve x=2*y and its source.',
            validate=renderer(worker),validation=lambda:dict(worker['checked']),artifacts=worker['artifacts'],
            repairable=(ValueError,),source_check=check,initial_source=initial)


def evaluate(text='good',base='',input_ref='current'):
    return ('evaluate_candidate',{'base_revision':base,'input_ref':input_ref,'spec_or_patch':{'source':text}})


@pytest.mark.parametrize('wire',['chat_completions','responses'])
def test_evaluation_and_finish_use_two_real_model_requests_with_current_images(worker,monkeypatch,wire):
    calls=[evaluate(),('finish_candidate',{'candidate_revision':sha('good'),'observation_refs':['frame:'+PNG_SHA]})]
    captured=install_wire(monkeypatch,wire,calls)
    text,meta=run(worker,images=True,wire=wire)
    assert text=='good' and worker['renders']==['good'] and len(captured)==2
    tools=captured[0]['tools']
    names={tool['name'] if wire=='responses' else tool['function']['name'] for tool in tools}
    assert names=={'evaluate_candidate','inspect_detail','finish_candidate'}
    assert len(images_in(captured[1],wire))==1
    rows=captured[1]['input' if wire=='responses' else 'messages']
    assert not any(row.get('role') in {'tool','assistant'} or row.get('type')=='function_call_output' for row in rows)
    folder=Path(meta['agent_work_dir'])
    assert len(list((folder/'provider-cycles').glob('*.json')))==1
    state=json.loads((folder/'shot-state.json').read_text(encoding='utf-8'))
    assert state['initial_task']=='Preserve x=2*y and its source.'
    assert state['candidate_revision']==sha('good') and not state['unresolved']
    transcript=json.loads(next((folder/'provider-cycles').glob('*.json')).read_text(encoding='utf-8'))
    assert [m['type'] for m in transcript['messages']][-2:]==['ai','tool']
    inspection=json.loads((folder/'visual-checkpoint.json').read_text(encoding='utf-8'))
    assert inspection['inspection_mode']=='sent_current_frames'
    assert inspection['model_attempt_id'] is not None


def test_failed_static_draft_keeps_active_source_and_accepts_explicit_draft_patch(worker,monkeypatch):
    old='old'
    draft_ref='draft:'+digest({'input':{'source':'bad'},'source':'bad'})
    model=install(monkeypatch,[call(*evaluate('bad',sha(old))),
        call('evaluate_candidate',{'base_revision':sha(old),'input_ref':draft_ref,
             'spec_or_patch':{'patch':{'old':'bad','new':'good'}}}),
        call('finish_candidate',{'candidate_revision':sha('good'),'observation_refs':[]})])
    def check(text):
        if text=='bad': raise ValueError('bad_static_source')
    text,meta=run(worker,check=check,initial=old)
    assert text=='good' and worker['renders']==['good'] and len(model.seen)==3
    after_failure=model.seen[1][-1].content[0]['text']
    assert sha(old) in after_failure and draft_ref in after_failure
    folder=Path(meta['agent_work_dir'])
    failed=json.loads((folder/'drafts'/(draft_ref[6:]+'.json')).read_text(encoding='utf-8'))
    assert failed['source']=='bad'


def test_wrong_base_is_rejected_before_draft_or_render(worker,monkeypatch):
    model=install(monkeypatch,[call(*evaluate('unwanted','wrong')),
        call(*evaluate()),call('finish_candidate',{'candidate_revision':sha('good'),'observation_refs':[]})])
    text,meta=run(worker)
    folder=Path(meta['agent_work_dir'])
    assert text=='good' and worker['renders']==['good'] and len(list((folder/'drafts').glob('*.json')))==1
    assert 'candidate_base_revision_changed' in str(model.seen[1])


def test_finish_rejects_refs_that_are_not_the_current_sent_frames(worker,monkeypatch):
    calls=[evaluate(),('finish_candidate',{'candidate_revision':sha('good'),'observation_refs':['frame:'+'0'*64]}),
           ('finish_candidate',{'candidate_revision':sha('good'),'observation_refs':['frame:'+PNG_SHA]})]
    captured=install_wire(monkeypatch,'chat_completions',calls)
    text,meta=run(worker,images=True)
    assert text=='good' and len(captured)==3
    assert 'candidate_observation_refs_not_sent_for_current_revision' in json.dumps(captured[2])
    events=[json.loads(line) for line in (Path(meta['agent_work_dir'])/'events.jsonl').read_text(encoding='utf-8').splitlines()]
    assert sum(e['kind']=='candidate_submitted' for e in events)==1


def test_context_images_are_bound_to_the_actual_bytes_before_send(worker,monkeypatch):
    from manimind.llm_client import ControlledChatModel, LLMRequestError
    route=replace(config().worker,supports_images=True)
    model=ControlledChatModel(cfg=LLMRuntimeConfig(route,route,route),role_id='manim_worker')
    message=HumanMessage(content=[{'type':'image_url','image_url':{'url':'data:image/png;base64,YQ=='}}],
        additional_kwargs={'candidate_image_evidence':[{'frames':[{'frame_sha256':'wrong'}]}]})
    with request_task(worker['plan'],'bad-image',task_id='render.s2.manim',stage='dispatch',profile='manim',
                      target='s2',dependencies='candidate-input',recipe='render'):
        with pytest.raises(LLMRequestError,match='candidate_cycle_image_evidence_mismatch'):
            model.invoke([message])


@pytest.mark.parametrize('protocol,expected_calls',[(False,5),(True,2)])
def test_same_candidate_and_frame_checks_need_five_legacy_or_two_high_level_calls(worker,monkeypatch,protocol,expected_calls):
    calls=([evaluate(),('finish_candidate',{'candidate_revision':sha('good'),'observation_refs':['frame:'+PNG_SHA]})]
           if protocol else [('write_source',{'content':'good'}),('render_candidate',{'source_sha256':sha('good')}),
            ('read_frame',{'source_sha256':sha('good'),'frame_index':0}),
            ('inspect_candidate',{'source_sha256':sha('good')}),('submit_candidate',{'source_sha256':sha('good')})])
    captured=install_wire(monkeypatch,'chat_completions',calls)
    text,meta=run(worker,images=True,protocol=protocol)
    assert text=='good' and len(captured)==expected_calls and worker['renders']==['good']
    saved=json.loads((Path(meta['agent_work_dir'])/'submission.json').read_text(encoding='utf-8'))
    assert saved['source_sha256']==sha('good')
    assert saved['checked']['quality']['video_sha256']==hashlib.sha256(b'video:good').hexdigest()


def test_settled_cycle_archives_reasoning_but_never_sends_an_orphan_tool_output(worker,monkeypatch):
    captured=install_wire(monkeypatch,'chat_completions',[evaluate(),
        ('finish_candidate',{'candidate_revision':sha('good'),'observation_refs':['frame:'+PNG_SHA]})])
    import manimind.llm_client as client
    original=client._open_model_http
    def send(*args,**kwargs):
        response=original(*args,**kwargs)
        response.payload['choices'][0]['message']['reasoning_content']='retained provider reasoning'
        return response
    monkeypatch.setattr(client,'_open_model_http',send)
    _,meta=run(worker,images=True)
    archive=next((Path(meta['agent_work_dir'])/'provider-cycles').glob('*.json')).read_text(encoding='utf-8')
    assert 'retained provider reasoning' in archive
    assert 'retained provider reasoning' not in json.dumps(captured[1])
    assert all(row.get('role')!='tool' for row in captured[1]['messages'])


def test_html_patch_changes_only_the_chosen_content_input():
    previous={'input':{'html':{'markup':'<b>old</b>','css':'','cue_code':''}},'source':'not the patch target'}
    shot={'composition':'card','start_seconds':0,'end_seconds':5}
    result=prepare_edit({'patch':{'old':'old','new':'new','field':'markup'}},previous,role='html_worker',shot=shot)
    slots=json.loads(result['source'])
    assert '<b>new</b>' in slots['markup'] and 'id="head"' in slots['markup'] and 'id="chart"' in slots['markup']
    assert previous['input']['html']['markup']=='<b>old</b>'
    with pytest.raises(ValueError,match='patch_fields_unsupported'):
        prepare_edit({'patch':{'old':'old','new':'new','offset':0}},previous,role='html_worker',shot=shot)


@pytest.mark.parametrize('markup',['<div id=head>content</div>','<div ID="chart">content</div>',
                                    '<div id="he&#97;d">content</div>','<div id=head />'])
def test_content_cannot_replace_host_owned_shell_ids(markup):
    from manimind.swiss_production import content_slots
    with pytest.raises(ValueError,match='shell_is_host_owned'):
        content_slots({'html':{'markup':markup}},{'composition':'card'})


@pytest.mark.parametrize('value',[[],{'patch':[]},{'html':[]},{'html':{'markup':'a','css':0}},
                                {'math':{'objects':[[]]}},{'math':{'objects':[],'actions':{}}},
                                {'math':{'objects':[],'actions':[[]]}}])
def test_malformed_nested_candidate_input_returns_actionable_validation(value):
    with pytest.raises(ValueError,match='candidate_.*invalid'):
        prepare_edit(value,None,role='html_worker',shot={'composition':'card'})


def test_compact_initial_payload_keeps_math_conditions_and_omits_fixed_asset_source(plan):
    from manimind.prompt_system import build_prompt_bundle, manim_generate_recipe
    from manimind.models import PipelineStage
    plan.production_context={'active_work':{'candidate_protocol':1}}
    payload={'segment':{'id':'s2','narration':'Keep the boundary condition.'},
             'storyboard_entry':{'math_spec':{'invariants':['x=2*y']}},
             'required_math_conditions':['D is compact','Dirichlet boundary'],
             'visual_references':{'template':'unrelated-fixed-asset'*3000}}
    bundle=build_prompt_bundle(plan=plan,session_id='compact',role_id='manim_worker',stage=PipelineStage.DISPATCH,
                               recipe=manim_generate_recipe(),payload=payload)
    assert 'unrelated-fixed-asset' not in bundle.user_prompt
    assert 'Dirichlet boundary' in bundle.user_prompt and 'x=2*y' in bundle.user_prompt
    assert 'from manim import *' in bundle.system_prompt
    assert len(bundle.user_prompt.encode()) < len(json.dumps(payload).encode())/10


def test_host_math_objects_and_actions_preserve_declared_text_and_reject_unsupported_kind():
    from manimind.swiss_production import content_slots, compose_shot
    from production_fixtures import shot_plan_reply
    from test_swiss_production import entry
    shot=shot_plan_reply([entry(10)])['swiss_shots'][0]
    value={'math':{'objects':[{'id':'equation','kind':'formula','text':'Δf = λf','x':120,'y':120},
        {'id':'p','kind':'point','x':120,'y':240},{'id':'edge','kind':'edge','x':120,'y':240,'x2':500,'y2':240},
        {'id':'table','kind':'table','x':100,'y':400,'rows':[['i','λ'],['1','0']]}],
        'actions':[{'kind':'move','target':'p','at':1,'duration':2,'x':500,'y':240},
                   {'kind':'reveal','target':'edge','at':1,'duration':2}]}}
    slots=content_slots(value,shot)
    page=compose_shot(slots,shot)
    assert 'Δf = λf' in page and 'strokeDashoffset=1-p' in slots['cue_code']
    assert 'd:2000' in slots['cue_code'] and 'id="chart" class="cardFrame"' in slots['markup']
    with pytest.raises(ValueError,match='unsupported'):
        content_slots({'math':{'objects':[{'id':'unsupported','kind':'surface'}]}},shot)
    with pytest.raises(ValueError,match='unicode_or_local_code_extension'):
        content_slots({'math':{'objects':[{'id':'tex','kind':'formula','text':r'\frac{a}{b}'}]}},shot)


@pytest.mark.parametrize('legacy',[False,True])
def test_new_frozen_work_selects_real_html_worker_protocol_and_preserves_explicit_legacy(tmp_path,monkeypatch,legacy):
    from test_worker_adapters import _plan, _task, _shared_context, _install_text_stub
    from test_production_control import write
    from test_execution_control import Response
    from production_fixtures import freeze_control, swiss_slots
    from manimind import production_control as control
    from manimind.worker_adapters import HtmlWorkerAdapter
    project=_plan(tmp_path)
    paper=tmp_path/'paper.md'
    paper.write_text('verified mathematical source',encoding='utf-8')
    project.source_bundle.paper_path=str(paper)
    task=_task('render.seg-1.html','html_worker')
    project.execution_tasks=[task]
    shared=_shared_context()
    write(project,'storyboard.master',{'swiss_shots':shared['swiss_shots']})
    policy=Path(project.runtime_layout.project_context_dir)/'execution-policy.json'
    if legacy:
        policy.write_text(json.dumps({'candidate_protocol':'legacy'}),encoding='utf-8')
    _install_text_stub(monkeypatch)
    monkeypatch.setattr('manimind.llm_client.load_llm_runtime_config',lambda **kwargs:config())
    work=control.work_list(project,'batch',[project.segments[0].id])
    assert work['candidate_protocol']==(0 if legacy else 1)
    state=control.load_control(project)
    state.update(status='running',action='batch',session_id='frozen-candidate',active_work=work)
    control.prepare_agent_work_refs(project,state)
    freeze_control(project,state)
    requests=[]
    def send(request,timeout):
        body=json.loads(request.data)
        requests.append(body)
        names={tool['function']['name'] for tool in body['tools']}
        if legacy:
            assert 'write_source' in names and 'evaluate_candidate' not in names
            results=[json.loads(row['content']) for row in body['messages'] if row['role']=='tool']
            revision=results[-1]['source_sha256'] if results else ''
            name,args=[('write_source',{'content':json.dumps(swiss_slots())}),
                ('render_candidate',{'source_sha256':revision}),
                ('read_frame',{'source_sha256':revision,'frame_index':0}),
                ('inspect_candidate',{'source_sha256':revision}),
                ('submit_candidate',{'source_sha256':revision})][len(requests)-1]
        else:
            assert names=={'evaluate_candidate','inspect_detail','finish_candidate'}
            if len(requests)==1:
                assert 'ShotState 初始任务' in json.dumps(body,ensure_ascii=False)
                name,args='evaluate_candidate',{'base_revision':'','input_ref':'current',
                    'spec_or_patch':{'html':{'markup':'<svg viewBox="0 0 100 100"><circle cx="50" cy="50" r="10"/></svg>'}}}
            else:
                message=next(row['content'] for row in body['messages'] if row['role']=='user')
                snapshot=json.loads(message[0]['text'].split('\n',1)[1])
                assert images_in(body,'chat_completions')
                name,args='finish_candidate',{'candidate_revision':snapshot['candidate_revision'],
                    'observation_refs':snapshot['evaluation']['observation_refs']}
        reply={'role':'assistant','content':'','tool_calls':[{'id':'call-'+str(len(requests)),'type':'function',
               'function':{'name':name,'arguments':json.dumps(args)}}]}
        return Response({'choices':[{'message':reply}],'usage':{'prompt_tokens':10,'completion_tokens':4}})
    monkeypatch.setattr('manimind.llm_client._open_model_http',send)
    result=HtmlWorkerAdapter().render(plan=project,segment=project.segments[0],task=task,
        session_id='frozen-candidate',shared_context=shared)
    assert len(requests)==(5 if legacy else 2)
    assert result.artifact_files and all(Path(path).is_file() for path in result.artifact_files)
    assert result.metadata['swiss_production']['shots'][0]['compilation']['version']==2


@pytest.mark.parametrize('condition',['valid','unauthorized','tampered','conflict'])
def test_submitted_generation_restores_only_exact_authorized_artifacts_without_model_or_render(worker,monkeypatch,condition):
    from test_agent_work_references import work_state
    from manimind import production_control as control
    project=worker['plan']
    state=work_state(project,'candidate-test')
    state['active_work'].update(candidate_protocol=1,visual_checkpoint={'enabled':True,'require_frame_reads':True})
    previous=Path(project.runtime_layout.output_dir).resolve()
    state['shot_execution']={'output_dir':str(previous),'generation':1}
    control.prepare_agent_work_refs(project,state)
    project.production_context=state
    install(monkeypatch,[call(*evaluate()),call('finish_candidate',{'candidate_revision':sha('good'),'observation_refs':[]})])
    _,meta=run(worker)
    submitted=Path(meta['agent_work_dir'])/'submission.json'
    saved=json.loads(submitted.read_text(encoding='utf-8'))
    next_output=previous.parent/'next-generation'
    project.runtime_layout=replace(project.runtime_layout,output_dir=str(next_output))
    readonly=dict(saved['bindings'])
    if condition=='unauthorized':
        readonly.pop(str(worker['media'].resolve()))
    elif condition=='tampered':
        worker['media'].write_bytes(b'changed old artifact')
    for key in ('source','media','report','frame'):
        worker[key]=next_output/worker[key].relative_to(previous)
    worker['artifacts']=lambda:[str(worker[key]) for key in ('source','media','report','frame')]
    if condition=='conflict':
        worker['media'].parent.mkdir(parents=True,exist_ok=True)
        worker['media'].write_bytes(b'another candidate')
    state['shot_execution']={'output_dir':str(next_output),'generation':2,
        'previous_output_dir':str(previous),'read_only_artifacts':readonly}
    model=install(monkeypatch,[])
    if condition=='valid':
        text,reused=run(worker)
        assert text=='good' and reused['request']['cache_hit'] and reused['request']['new_sends']==0
        assert worker['media'].read_bytes()==b'video:good'
        assert reused['worker_validation']['quality']['report_path'].startswith(str(previous))
    else:
        reason={'unauthorized':'not_authorized_for_generation','tampered':'submitted_candidate_evidence_changed',
                'conflict':'candidate_restore_conflict'}[condition]
        with pytest.raises(RequestBlocked,match=reason):
            run(worker)
    assert submitted.is_file() and model.cursor==0 and worker['renders']==['good']


def _candidate_child(root, window, phase):
    import os
    from test_execution_control import plan as plan_fixture
    from test_agent_harness import ScriptedModel
    from manimind.runtime_store import _write_json
    project=plan_fixture.__wrapped__(root,pytest.MonkeyPatch())
    folder=Path(project.runtime_layout.output_dir)/'manim/s2'
    folder.mkdir(parents=True,exist_ok=True)
    source,media,report,frame=[folder/name for name in ('scene.py','scene.mp4','scene.visual-quality.json','frame.png')]
    worker={'plan':project,'source':source,'media':media,'report':report,'frame':frame,'checked':{},'renders':[],
            'artifacts':lambda:[str(source),str(media),str(report),str(frame)]}
    effect=root/'candidate-effects.json'
    original_renderer=renderer
    def counting_renderer(worker):
        render=original_renderer(worker)
        def perform(text):
            _write_json(effect,{'count':json.loads(effect.read_text())['count']+1 if effect.is_file() else 1})
            render(text)
            if phase=='crash' and window=='started': os._exit(71)
        return perform
    globals()['renderer']=counting_renderer
    def write_then_exit(path,value):
        _write_json(path,value)
        if phase=='crash' and window=='validated' and Path(path).name=='validation.json':
            os._exit(73)
        if (phase=='crash' and window=='completed' and Path(path).parent.name=='tools'
                and value.get('status')=='completed' and value.get('call',{}).get('name')=='evaluate_candidate'):
            os._exit(72)
    harness._write_json=write_then_exit
    model=ScriptedModel(replies=[call(*evaluate())] if phase=='crash' else
        [call('finish_candidate',{'candidate_revision':sha('good'),'observation_refs':[]})])
    harness.ControlledChatModel=lambda **kwargs:model
    try:
        text,meta=run(worker)
    except (RequestBlocked,harness.CandidateRejected) as exc:
        value={'status':'blocked','reason':str(exc),'model_calls':model.cursor}
    else:
        value={'status':'submitted','source':text,'model_calls':model.cursor}
    _write_json(root/'candidate-restart.json',value)


@pytest.mark.parametrize('window,exit_code',[('started',71),('validated',73),('completed',72)])
def test_candidate_evaluation_crash_windows_do_not_repeat_known_or_unknown_render(tmp_path,window,exit_code):
    import os
    import subprocess
    import sys
    env={**os.environ,'PYTHONPATH':os.pathsep.join([str(Path(__file__).resolve().parent),
                                                   str(Path(__file__).resolve().parents[1]/'src')])}
    def process(phase):
        return subprocess.run([sys.executable,str(Path(__file__).resolve()),str(tmp_path),window,phase],
                              env=env,capture_output=True,text=True,encoding='utf-8',timeout=90)
    first=process('crash')
    assert first.returncode==exit_code,first.stdout+first.stderr
    second=process('restart')
    assert second.returncode==0,second.stdout+second.stderr
    result=json.loads((tmp_path/'candidate-restart.json').read_text(encoding='utf-8'))
    assert json.loads((tmp_path/'candidate-effects.json').read_text())['count']==1
    if window=='started':
        assert result['status']=='blocked' and 'tool_result_unknown:evaluate_candidate' in result['reason']
        assert result['model_calls']==0
    else:
        assert result=={'status':'submitted','source':'good','model_calls':1}


def _candidate_generation_child(root, case, phase, wire):
    import os
    from test_execution_control import plan as plan_fixture
    from test_agent_work_references import work_state
    from manimind import production_control as control
    from manimind.runtime_store import _write_json
    patch=pytest.MonkeyPatch()
    project=plan_fixture.__wrapped__(root,patch)
    output=Path(project.runtime_layout.output_dir)
    generation=1 if phase=='crash' else 2 if phase=='crash_again' or case!='repeat' else 3
    project.runtime_layout=replace(project.runtime_layout,output_dir=str(output/f'generation-{generation}'))
    folder=Path(project.runtime_layout.output_dir)/'manim/s2'
    folder.mkdir(parents=True,exist_ok=True)
    worker={'plan':project,'checked':{},'renders':[]}
    for key,name in zip(('source','media','report','frame'),('scene.py','scene.mp4','qa.json','frame.png')):
        worker[key]=folder/name
    worker['artifacts']=lambda:[str(worker[key]) for key in ('source','media','report','frame')]
    state=work_state(project,'candidate-test')
    state['active_work'].update(candidate_protocol=1,visual_checkpoint={'enabled':True,'require_frame_reads':True})
    route=replace(config().worker,wire_api=wire,supports_images=True)
    state['active_work']['allowed'][0]['route']={'name':route.route_name,'model':route.model,'endpoint':route.endpoint}
    lease={'output_dir':project.runtime_layout.output_dir,'generation':generation}
    if generation>1:
        validation_path=next(Path(project.runtime_layout.session_context_root).glob('candidate-test/agent-work/*/*/validation.json'),None)
        saved=json.loads(validation_path.read_text(encoding='utf-8')) if validation_path else {}
        readonly=dict(saved.get('bindings',{}))
        if case=='unauthorized':
            readonly.pop(str((output/'generation-1/manim/s2/scene.mp4').resolve()))
        if case=='tampered':
            (output/'generation-1/manim/s2/scene.mp4').write_bytes(b'tampered prior media')
        if case=='source_changed':
            (validation_path.parent/'candidate.txt').write_text('another source',encoding='utf-8')
        lease.update(previous_output_dir=str(output/f'generation-{generation-1}'),
                     previous_output_dirs=[str(output/f'generation-{n}') for n in range(generation-1,0,-1)],
                     read_only_artifacts=readonly)
    state['shot_execution']=lease
    control.prepare_agent_work_refs(project,state)
    project.production_context=state
    effect=root/'generation-effects.json'
    original_renderer=renderer
    def counting_renderer(worker):
        render=original_renderer(worker)
        def perform(text):
            _write_json(effect,{'count':json.loads(effect.read_text())['count']+1 if effect.is_file() else 1})
            render(text)
            if phase=='crash' and case=='unknown':
                os._exit(71)
        return perform
    globals()['renderer']=counting_renderer
    def write_then_exit(path,value):
        _write_json(path,value)
        if phase=='crash' and Path(path).name=='validation.json':
            os._exit(73)
        if (phase=='crash_again' and Path(path).parent.name=='tools' and value.get('status')=='completed'
                and value.get('call',{}).get('name')=='evaluate_candidate'):
            os._exit(72)
    harness._write_json=write_then_exit
    calls=[evaluate()] if phase=='crash' else [
        ('finish_candidate',{'candidate_revision':sha('good'),'observation_refs':['frame:'+PNG_SHA]})]
    captured=install_wire(patch,wire,calls)
    try:
        text,meta=run(worker,images=True,wire=wire)
    except (RequestBlocked,harness.CandidateRejected) as exc:
        result={'status':'blocked','reason':str(exc),'model_calls':len(captured)}
    else:
        quality=meta['worker_validation']['quality']
        result={'status':'submitted','source':text,'model_calls':len(captured),
                'image_count':len(images_in(captured[-1],wire)),'report_path':quality['report_path'],
                'report_sha256':hashlib.sha256(Path(quality['report_path']).read_bytes()).hexdigest(),
                'restored':{key:worker[key].is_file() for key in ('source','media','report','frame')}}
    _write_json(root/'generation-restart.json',result)


@pytest.mark.parametrize('wire',['chat_completions','responses'])
@pytest.mark.parametrize('case',['valid','repeat','unknown','unauthorized','tampered','source_changed'])
def test_verified_candidate_survives_generation_crashes_with_exact_original_images_and_no_repeated_render(tmp_path,wire,case):
    import os
    import subprocess
    import sys
    env={**os.environ,'PYTHONPATH':os.pathsep.join([str(Path(__file__).resolve().parent),
                                                   str(Path(__file__).resolve().parents[1]/'src')])}
    def process(phase):
        return subprocess.run([sys.executable,str(Path(__file__).resolve()),str(tmp_path),'generation',case,phase,wire],
                              env=env,capture_output=True,text=True,encoding='utf-8',timeout=90)
    first=process('crash')
    assert first.returncode==(71 if case=='unknown' else 73),first.stdout+first.stderr
    if case=='repeat':
        second=process('crash_again')
        assert second.returncode==72,second.stdout+second.stderr
    resumed=process('restart')
    assert resumed.returncode==0,resumed.stdout+resumed.stderr
    result=json.loads((tmp_path/'generation-restart.json').read_text(encoding='utf-8'))
    assert json.loads((tmp_path/'generation-effects.json').read_text())['count']==1
    if case in {'valid','repeat'}:
        assert result['status']=='submitted' and result['source']=='good'
        assert result['model_calls']==1 and result['image_count']==1 and all(result['restored'].values())
        assert 'generation-1' in result['report_path']
        assert result['report_sha256']==hashlib.sha256((tmp_path/'outputs/control-test/generation-1/manim/s2/qa.json').read_bytes()).hexdigest()
    else:
        expected={'unknown':'tool_result_unknown:evaluate_candidate','unauthorized':'not_authorized_for_generation',
                  'tampered':'candidate_media_or_quality_changed','source_changed':'candidate_source_changed_or_missing'}[case]
        assert result['status']=='blocked' and expected in result['reason'] and result['model_calls']==0,result


if __name__=='__main__':
    import sys
    if sys.argv[2]=='generation':
        _candidate_generation_child(Path(sys.argv[1]),sys.argv[3],sys.argv[4],sys.argv[5])
    else:
        _candidate_child(Path(sys.argv[1]),sys.argv[2],sys.argv[3])
