"""Deterministic external model/renderer fixtures for orchestration tests."""
import hashlib
import json
import math
from pathlib import Path
from types import SimpleNamespace
import wave

from manimind.production_quality import fingerprint, text_units

NARRATIVE={"central_question":"如何得到结论", "throughline":"从给定对象经过构造得到结论", "ending_answer":"该构造在给定条件下得到结论"}


def layout_report(duration=6):
    frames=round(duration*30)
    return {'source_duration_seconds':duration,'fps':30,
            'layout_scope':{'policy_version':1,'scope':'every_exported_frame','frames_scanned':frames,
                'instrumentation_kind':'html_svg','instrumentation_sha256':hashlib.sha256(
                    (Path(__file__).resolve().parents[1]/'scripts/html_to_video.js').read_bytes()).hexdigest()},
            'layout_samples':[{'time_seconds':0,'end_seconds':(frames-1)/30,'frames_scanned':frames,
                               'text_overlap_warnings':[],'text_visibility_warnings':[]}]}


def math_spec():
    return {'version':1,'objects':[{'id':'line','definition':'(t,2*t)',
        'source':'constructed example, not experimental data','domain':'0<=t<=1','units':'dimensionless'}],
        'parameters':[{'name':'t','value':'0','domain':'[0,1]','units':'dimensionless'}],
        'display_map':{'mapping':'(x,y) -> origin+scale*(x,y)', 'metric':'equal_units',
                       'justification':'one shared scale preserves Euclidean distance ratios'},
        'invariants':['y=2*x'],'continuity':'first shot; no previous parameterization',
        'checks':[{'id':'midpoint','object_id':'line','expression':'2*0.5','expected':1,'tolerance':0}],
        'approximation':{'method':'exact','error_bound':0,'justification':'affine construction; binary-exact test inputs'}}


def visual_elements(narration):
    return [{'id':'main-object','locator':'main_object','represents':'declared construction',
        'source':'math_spec.objects.line','narration_quote':narration,
        'action':'show the same construction from initial to final state',
        'conclusion':'the declared relation is preserved','math_object_id':'line'}]


def final_review_reply(reply, payload=None):
    reply['overall_quality']='pass'
    reply['script_quality']={key:True for key in ['has_hooks','has_motivation_before_formulas',
        'has_bridges','sounds_like_speech','no_consecutive_high_density']}
    reply['return_recommendation_if_needed']={'should_return':False}
    reply['swiss_shot_checks']=[{'shot_id':s['shot_id'], **{name:{'status':'ok','evidence':'external reviewer fixture for '+s['shot_id']}
        for name in ('system','flatness','hierarchy','chart_match')}} for e in (payload or {}).get('render_evidence', [])
        for s in e.get('metadata', {}).get('swiss_production', {}).get('shots', [])]
    return reply


def shot_plan_reply(entries):
    shots=[]
    for entry in entries:
        count=max(1,math.ceil(entry['duration_seconds']/45))
        for i in range(count):
            shots.append({'segment_id':entry['segment_id'], 'shot_id':entry['segment_id']+f'-{i+1}',
                'title':'对象的变化', 'start_seconds':entry['duration_seconds']*i/count,
                'end_seconds':entry['duration_seconds']*(i+1)/count, 'chart_type':'builtin:geometry',
                'page_class':'A','composition':'card','selection_reason':'通过几何对象展示构造', 'source':'测试示意',
                'narration_quote':entry['narration'],'visual_action':'移动焦点并保持对象'})
    return {'swiss_shots':shots, 'script_outline':[], 'storyboard_master':{}, 'handoff_notes':{}}


def swiss_slots():
    return {'css':'#shot-content #head{position:absolute;left:88px;top:88px} #shot-content #chart{position:absolute;left:88px;top:270px;width:1744px;height:720px}',
            'markup':'<div id="head"><div class="eyebrow">构造 · 示意</div><div class="h1">同一对象的变化</div></div><div id="chart" class="cardFrame"><div class="cardInner"><svg viewBox="0 0 1744 720" style="width:100%;height:100%"><path d="M200 360H1500" stroke="var(--ink)" stroke-width="4"/><circle id="focus" cx="200" cy="360" r="24" fill="var(--focus)"/></svg></div></div>',
            'cue_code':"on(0,()=>{tws.push({t:0,d:1000,e:eo,f:p=>$('#focus').setAttribute('cx',200+1000*p)});});"}


def coordinator_reply(reply, payload):
    reply['narrative_contract']=payload.get('narrative_contract',NARRATIVE)
    reply['full_narration']='\n\n'.join(s['narration']+''.join('$'+f+'$' for f in s.get('formulas',[])) for s in reply['script_outline'])
    previous='given objects'
    previous_id=''
    for row in reply['script_outline']:
        row.update(purpose='explain the construction',input_state=previous,output_state='result of '+row['segment_id'],
                   input_from=previous_id,
                   visual_beats=[{'start_fraction':0,'end_fraction':1,'action':'展示对象的变化','on_screen_text':['对象','结论']}])
        previous=row['output_state']
        previous_id=row['segment_id']
    return reply


def audit_reply(candidate, payload=None):
    rows=candidate['segments']
    reply = {'summary':'fixture audit','decision':'pending_human_confirmation','risk_notes':[], 'must_check':[],
            'candidate_sha256':fingerprint(candidate),
            'evidence_checks':[{'name':name,'status':'ok','evidence':'checked fixture source and complete narration'}
                               for name in ['mathematics','claim_scope','continuity','spoken_language','language_consistency','visual_load']],
            'language_checks':[{'segment_id':row['segment_id'],'status':'ok',
                'first_quote':row['narration'].strip()[:1],'last_quote':row['narration'].strip()[-1:],
                'evidence':'fixture reads within-segment and cross-segment register, viewpoint and terms'} for row in rows],
            'continuity_pairs':[{'from_segment':a['segment_id'],'to_segment':b['segment_id'],
                'from_quote':a['narration'],'to_quote':b['narration'],'reason':'the second uses the established result','status':'ok'}
                for a,b in zip(rows,rows[1:])],
            'return_recommendation_if_needed':{'should_return':False}}
    if payload and payload.get('humanizer_task'):
        import hashlib
        task=payload['humanizer_task']
        text=payload['full_narration']
        source=next(node['anchor'] for node in task['reconstruction']['nodes'] if 'anchor' in node)
        reply['humanizer_review']={'document_id':task['document_id'],
            'candidate_sha256':hashlib.sha256(text.encode()).hexdigest(),
            'reconstruction_sha256':task['reconstruction']['reconstruction_sha256'],
            'checks':[{'id':key,'status':'pass','start':0,'end':len(text),'quote':text,
                'reason':'deterministic external content reviewer fixture','evidence':[source]}
                for key in ('hypotheses','dependencies','mechanisms','attribution','scope')]}
        import re
        reply['focus_coverage']=[{'path':item['path'],'start_char':m.start(),'end_char':m.end(),
            'source_quote':m.group(),'status':'omitted','reason':'fixture deliberately records an omission'}
            for item in payload.get('production_brief',[]) for m in re.finditer(r'[^\n]+',item['text']) if m.group().strip()]
    if payload and payload.get('audit_scope')=='narration':
        reply['audit_scope']='narration'
        reply['evidence_checks']=[c for c in reply['evidence_checks'] if c['name']!='visual_load']
    return reply


def understanding_reply(reply,payload):
    sources=payload.get('humanizer_sources')
    if not sources:
        return reply
    doc=sources[0]
    # Fixture source text is available from the local canonical extraction;
    # real models must supply these annotations from explorer's source evidence.
    from manimind.ingest import _read_pdf
    path=Path(doc['source'])
    text=_read_pdf(path)[0] if path.suffix=='.pdf' else path.read_text(encoding='utf-8')
    anchor={'document_id':doc['document_id'],'start':0,'end':len(text),'quote':text}
    reply['humanizer_annotations']={'document_id':doc['document_id'],
        'nodes':[{'id':'fixture-result','kind':'external_result','anchor':anchor}],
        'main_theorems':['fixture-result'],'edges':[],'claims':[],
        'reading_coverage':[anchor], 'coverage':{'fixture-result':{'status':'reviewed','evidence':[anchor]}},
        'arguments':{'fixture-result':{'statement':anchor,'hypotheses':[],'conclusion':anchor,
            **{k:{'text':'fixture evidence for '+k,'evidence':[anchor]} for k in ('obstruction','mechanism','idea')},
            'status':'reviewed'}}}
    return reply



def wrap_role(call):
    def wrapped(**kwargs):
        if kwargs['recipe'].name=='humanizer-editorial':
            return {'full_narration':kwargs['payload']['full_narration'],
                'narrative_contract':kwargs['payload']['candidate']['narrative_contract'],
                'script_outline':[],'storyboard_master':{},'handoff_notes':{}},{'model':'fixture-editor'}
        if kwargs['recipe'].name=='audio-visual-plan':
            payload=kwargs['payload'];cursor=0;shots=[]
            for row in payload['blocks']:
                span=payload['audio_timeline']['segments'][row['segment_id']]
                refs=[f['id'] for f in payload['formula_catalog'] if f['formula'] in row.get('formulas',[])]
                end=cursor+len(row['narration'])
                shots.append({'shot_id':row['segment_id'],'text_spans':[{'start_char':cursor,'end_char':end}],
                    'start_sample':span['source_start_sample'],'end_sample':span['source_end_sample'],
                    'renderer':'manim' if refs else 'html','title':row.get('title','fixture'),
                    'reason':'fixture measured shot','formula_refs':refs,
                    'worker_instructions':{'math_spec':math_spec(),'visual_elements':visual_elements(row['narration'])},
                    'visual_beats':[{'action':'fixture','start_fraction':0,'end_fraction':1}]})
                cursor=end
            return {'shots':shots,'storyboard_master':{'theme':'fixture'},
                    'handoff_notes':{'review_focus':['fixture']}},{'model':'fixture-visual-plan'}
        if kwargs['recipe'].name=='visual-unit-review':
            return unit_review_reply(kwargs['payload']),{'model':'fixture-image-reviewer'}
        if kwargs['recipe'].name == 'swiss-shot-plan':
            return shot_plan_reply(kwargs['payload']['entries']), {'model':'fixture-shot-planner'}
        if kwargs['recipe'].name == 'approved-visual-plan':
            import copy
            candidate = copy.deepcopy(kwargs['payload']['candidate'])
            return {'script_outline':candidate['segments'], 'narrative_contract':candidate['narrative_contract'],
                    'storyboard_master':{}, 'handoff_notes':{}}, {'model':'fixture-visual-plan'}
        if kwargs['recipe'].name == 'script-repair':
            candidate = kwargs['payload']['candidate']
            return {'full_narration':kwargs['payload']['full_narration'], 'script_outline':candidate['segments'], 'narrative_contract':candidate['narrative_contract'],
                    'storyboard_master':{}, 'handoff_notes':{}}, {'model':'fixture-repair'}
        if kwargs['recipe'].name=='script-preflight':
            return audit_reply(kwargs['payload']['candidate'],kwargs['payload']),{'model':'fixture-auditor'}
        reply,meta=call(**kwargs)
        if kwargs['role_id']=='lead':
            reply=understanding_reply(reply,kwargs['payload'])
        if kwargs['role_id']=='coordinator':
            reply=coordinator_reply(reply,kwargs['payload'])
        if kwargs['role_id']=='reviewer':
            reply=final_review_reply(reply, kwargs['payload'])
        return reply,meta
    return wrapped


def wrap_generator(call):
    def wrapped(**kwargs):
        payload=json.loads(kwargs['prompt'].split('输入载荷（JSON）：\n',1)[1])
        if kwargs.get('images'):
            return unit_review_reply(payload),{'model':'fixture-image-reviewer'}
        if kwargs['role_id']=='coordinator' and payload.get('humanizer_task',{}).get('stage')=='editorial':
            return {'full_narration':payload['full_narration'],'narrative_contract':payload['candidate']['narrative_contract'],
                'script_outline':[],'storyboard_master':{},'handoff_notes':{}},{'model':'fixture-editor'}
        if kwargs['role_id'] == 'coordinator' and 'entries' in payload:
            return shot_plan_reply(payload['entries']), {'model':'fixture-shot-planner'}
        if kwargs['role_id'] == 'coordinator' and 'audit' in payload:
            candidate = payload['candidate']
            return {'script_outline':candidate['segments'], 'narrative_contract':candidate['narrative_contract'],
                    'storyboard_master':{}, 'handoff_notes':{}}, {'model':'fixture-repair'}
        if kwargs['role_id']=='reviewer' and 'candidate_sha256' in payload:
            return audit_reply(payload['candidate'],payload),{'model':'fixture-auditor'}
        reply,meta=call(**kwargs)
        if kwargs['role_id']=='lead':
            reply=understanding_reply(reply,payload)
        if kwargs['role_id']=='coordinator':
            reply=coordinator_reply(reply,payload)
        if kwargs['role_id']=='reviewer':
            reply=final_review_reply(reply, payload)
        return reply,meta
    return wrapped


def unit_review_reply(payload):
    units=payload['units']
    return {'summary':'fixture inspected supplied image parts','decision':'pending_human_confirmation',
            'risk_notes':[],'must_check':[],'evidence_checks':[{'name':'images','status':'ok','evidence':'fixture'}],
            'unit_checks':[{'unit_id':u['unit_id'],'status':'ok','evidence':'fixture image inspection'} for u in units],
            'swiss_shot_checks':[{'shot_id':u['unit_id'],**{key:{'status':'ok','evidence':'fixture image inspection'}
                for key in ('system','flatness','hierarchy','chart_match')}} for u in units if u['swiss']]}


def run_stages_to_review(plan,session_id,source_manifest):
    """Stage-level regression harness; public human checkpoint tests are separate."""
    from legacy_stage_harness import _run_unattended
    result=_run_unattended(plan=plan,session_id=session_id,source_manifest=source_manifest)
    return {'project_id':plan.project_id,'session_id':session_id,'current_stage':plan.current_stage.value,
            'rendered_tasks':result.get('runner_results',{}).get('dispatch',{}).get('data',{}).get('rendered_tasks',[]),
            **result.get('runner_results',{}).get('review',{}).get('data',{})}


def write_voice(path, text, pitch=220, duration=None):
    path=Path(path)
    path.parent.mkdir(parents=True,exist_ok=True)
    sr=16000
    duration=duration if duration is not None else max(.25,text_units(text)/4)
    import struct
    frames=b''.join(struct.pack('<h',int(6000*math.sin(2*math.pi*pitch*i/sr))) for i in range(round(sr*duration)))
    with wave.open(str(path),'wb') as stream:
        stream.setnchannels(1);stream.setsampwidth(2);stream.setframerate(sr);stream.writeframes(frames)
    return str(path)


def install_prosody(monkeypatch):
    def prepare(plan,session_id,outline,cfg=None):
        from manimind.execution_control import digest
        from manimind.runtime_store import _write_json
        text=''.join(row['spoken_text'] for row in outline)
        candidate={'source_sha256':digest(text),'groups':[{'text':text,'pause_after':'none'}]}
        record={'status':'pass','source_sha256':digest(text),'candidate':candidate,
            'candidate_sha256':digest(candidate),'protected_spans':[],'tts_text':text,
            'tts_text_sha256':hashlib.sha256(text.encode()).hexdigest(),
            'audit':{'status':'pass','candidate_sha256':digest(candidate)}}
        _write_json(Path(plan.runtime_layout.project_context_dir)/'narration-prosody.json',record)
        return record
    monkeypatch.setattr('manimind.stages.audio.prepare_narration_prosody',prepare)


def install_voice(monkeypatch):
    install_prosody(monkeypatch)
    monkeypatch.setenv('MANIMIND_AUDIO_TRANSCRIPT_COMMAND','["offline-fixture", "{audio}", "{output}"]')
    def prepare(plan,session_id,outline,cfg=None):
        from manimind.tts import pocket_spoken_text
        from manimind.prompt_system import spoken_reading_instructions, spoken_reading_input
        from manimind.execution_control import digest
        readings=json.loads((Path(__file__).resolve().parents[1]/'configs/speech-pronunciation.json').read_text(encoding='utf-8'))
        result=[{**row,'spoken_text':pocket_spoken_text(row['narration'],readings)} for row in outline]
        candidate={'full_spoken_text':''.join(row['spoken_text'] for row in result)}
        inputs=spoken_reading_input(plan,outline)
        path=Path(plan.runtime_layout.project_context_dir)/'spoken-narration.json'
        path.parent.mkdir(parents=True,exist_ok=True)
        path.write_text(json.dumps({'status':'pass','source_sha256':hashlib.sha256(''.join(r['narration'] for r in outline).encode()).hexdigest(),
            'instruction_sha256':digest(list(spoken_reading_instructions())),
            'speech_policy':dict(plan.speech_policy),'reading_policy_version':inputs['reading_policy_version'],
            'context_sha256':digest(inputs['math_context']),
            'candidate':candidate,'candidate_sha256':fingerprint(candidate),
            'audit':{'status':'pass','candidate_sha256':fingerprint(candidate)}}),encoding='utf-8')
        return result
    monkeypatch.setattr('manimind.stages.audio.prepare_spoken_narration',prepare)
    def complete_check(path,*args,**kwargs):
        from manimind.audio_quality import COMPLETE_TAKE_POLICY
        return {'status':'pass','issues':[],'wav_sha256':hashlib.sha256(Path(path).read_bytes()).hexdigest(),
                'spoken_text_sha256':hashlib.sha256(args[0].encode()).hexdigest(),
                'policy':dict(COMPLETE_TAKE_POLICY),'human_listening':'pending'}
    monkeypatch.setattr('manimind.audio_quality.check_complete_take',complete_check)
    def synthesize(job):
        path = Path(write_voice(job.output_path,job.script_text))
        if job.complete_narration:
            with wave.open(str(path),'rb') as audio:
                duration=audio.getnframes()/audio.getframerate()
            step=duration/len(job.script_text)
            path.with_suffix('.receipt.json').write_text(json.dumps({
                'provider':'offline_fixture','wav_sha256':hashlib.sha256(path.read_bytes()).hexdigest(),
                'synthesis_scope':'complete_narration','alignment':{
                    'characters':list(job.script_text),
                    'character_start_times_seconds':[i*step for i in range(len(job.script_text))],
                    'character_end_times_seconds':[(i+1)*step for i in range(len(job.script_text))]}}),encoding='utf-8')
        return str(path)
    monkeypatch.setattr('manimind.tts.build_tts_adapter',lambda *_:SimpleNamespace(synthesize=synthesize))


def visual_report(video, *, key_times=None):
    video=Path(video)
    frame=video.with_suffix('.frame.png')
    import base64
    frame.write_bytes(base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+ip1sAAAAASUVORK5CYII='))
    report={'version':2,'status':'pass','video_sha256':hashlib.sha256(video.read_bytes()).hexdigest(),
            'samples':[{'path':str(frame),'frame_sha256':hashlib.sha256(frame.read_bytes()).hexdigest(),'text_units':4,
                        'time_seconds':t} for t in key_times or [0]]}
    layout=video.with_suffix('.layout.json')
    layout.write_text(json.dumps(layout_report()),encoding='utf-8')
    report.update(layout_gate_version=1,layout_report_path=str(layout),
                  layout_report_sha256=hashlib.sha256(layout.read_bytes()).hexdigest())
    path=video.with_suffix('.visual-quality.json')
    report['report_path']=str(path)
    path.write_text(json.dumps(report),encoding='utf-8')
    return report


def wrap_render(call):
    def wrapped(**kwargs):
        result=call(**kwargs)
        video=next((Path(p) for p in result.artifact_files if p.endswith('.mp4')),None)
        if video is None:
            video=Path(result.artifact_files[0]).with_name('scene.mp4')
            video.write_bytes(b'external renderer fixture')
            result.artifact_files.append(str(video))
        quality=visual_report(video)
        result.metadata['visual_quality']=quality
        result.artifact_files += [quality['report_path'],quality['samples'][0]['path'],quality['layout_report_path']]
        if kwargs['task'].owner_role == 'html_worker':
            from manimind.swiss_production import SKILL, sha, compose_shot, KEY_FRACTIONS, skill_context
            import shutil
            entry=next(r for r in kwargs['shared_context']['storyboard_outline'] if r['segment_id']==kwargs['segment'].id)
            shots=[s for s in kwargs['shared_context']['swiss_shots'] if s['segment_id']==entry['segment_id']]
            plan_path=video.parent/'shot-plan.json'
            plan_path.write_text(json.dumps({'entries':[entry],'shots':shots}),encoding='utf-8')
            records=[]
            for shot in shots:
                folder=video.parent/shot['shot_id'];folder.mkdir(exist_ok=True)
                slots=folder/'slots.json';slots.write_text(json.dumps(swiss_slots()),encoding='utf-8')
                page=folder/'index.html';page.write_text(compose_shot(swiss_slots(),shot),encoding='utf-8')
                shutil.copytree(SKILL/'fonts',folder/'fonts',dirs_exist_ok=True)
                clip=folder/'scene.mp4';clip.write_bytes(b'external renderer fixture')
                browser=clip.with_suffix('.render.json')
                browser.write_text(json.dumps({'errors':[],'chart_area_fraction':.6,'source_sha256':sha(page),
                    **layout_report(shot['end_seconds']-shot['start_seconds'])}),encoding='utf-8')
                report=visual_report(clip,key_times=[(shot['end_seconds']-shot['start_seconds'])*f for f in KEY_FRACTIONS])
                paths=[slots,page,clip,browser,Path(report['report_path']),Path(report['samples'][0]['path'])] + list((folder/'fonts').iterdir())
                records.append({'shot_id':shot['shot_id'],'html_path':str(page),'slots_path':str(slots),
                    'video_path':str(clip),'browser_report':str(browser),'visual_report':report['report_path'],
                    'bindings':{str(p):sha(p) for p in paths}})
                result.artifact_files.extend(map(str,paths))
            result.artifact_files.append(str(plan_path))
            result.metadata['swiss_production']={'version':1,'style_id':skill_context()['source']['style_id'],'template_sha256':sha(SKILL/'assets/template.html'),
                'plan_path':str(plan_path),'plan_sha256':sha(plan_path),'shots':records}
        return result
    return wrapped


def freeze_control(plan,state):
    """Admission-unit fixture: seed actual SQLite, never production JSON."""
    from manimind.production_graph import update
    from manimind.production_control import project_lock
    with project_lock(plan):update(plan,state)
    plan.production_context=state


def adapter_review(plan,session_id,**kwargs):
    """Exercise the independent final-review adapter without scheduling a run."""
    from manimind.review_workflow import _record_final_approval
    from legacy_stage_harness import return_legacy_review
    decision = kwargs.pop('decision').strip().lower()
    if decision in {'approve', 'approved'}:
        return _record_final_approval(plan, session_id, **kwargs)
    if decision == 'return':
        return return_legacy_review(plan, session_id, **kwargs)
    raise ValueError(f'unsupported_review_decision:{decision}')


def install_media_tools(monkeypatch):
    """Only external video encoding/probing is replaced, graph/gates stay real."""
    def build(**kwargs):
        output=Path(kwargs['output_dir'])/'fixture-cut.mp4'
        output.parent.mkdir(parents=True,exist_ok=True)
        output.write_bytes(b'offline encoded video fixture')
        return str(output),None
    monkeypatch.setattr('manimind.post_produce._build_final_video',build)
    def duration(path):
        manifest=Path(path).with_name('plan.json')
        return json.loads(manifest.read_text(encoding='utf-8'))['duration_seconds'] if manifest.is_file() else 1.0
    monkeypatch.setattr('manimind.post_produce._probe_video_duration',duration)
    monkeypatch.setenv('MANIMIND_MANIM_PATH',__file__)
    def render_captions(command,**kwargs):
        media=Path(command[command.index('--media_dir')+1]);media.mkdir(parents=True,exist_ok=True)
        (media/'captions.mov').write_bytes(b'offline alpha movie fixture')
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr('manimind.caption_track.run_logged_process',render_captions)
    def overlay(video,receipt,output):
        output.write_bytes(Path(video).read_bytes()+b' caption fixture')
        return str(output)
    monkeypatch.setattr('manimind.caption_track.overlay_captions',overlay)
    def caption_frame(frame,time_seconds,receipt,output):
        output.parent.mkdir(parents=True,exist_ok=True)
        output.write_bytes(frame.read_bytes())
        return output
    monkeypatch.setattr('manimind.caption_track.caption_review_frame',caption_frame)
