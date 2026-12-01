import copy
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

from manimind.worker_adapters import HtmlWorkerAdapter
from manimind.execution_control import PROFILES
from manimind.runtime_store import _write_json


def test_structured_title_repair_does_not_load_or_call_a_model(tmp_path, monkeypatch):
    from test_worker_adapters import _plan, _task, _shared_context, _install_text_stub
    from manimind.execution_control import ledger_summary
    _install_text_stub(monkeypatch)
    plan = _plan(tmp_path)
    context = _shared_context()
    shot = context['swiss_shots'][0]
    task = _task('render.seg-1.html', 'html_worker')
    adapter = HtmlWorkerAdapter()
    original = adapter.render(plan=plan, segment=plan.segments[0], task=task, session_id='parent', shared_context=context)
    record = original.metadata['swiss_production']['shots'][0]
    parent = Path(record['slots_path']).read_bytes()
    repair = {'kind':'title_only', 'shot_id':shot['shot_id'],
              'base_candidate_sha256':hashlib.sha256(parent).hexdigest(), 'changes':{'title':'新的明确标题'}}
    _write_json(Path(plan.runtime_layout.project_context_dir)/'production-control.json',
                {'version':1, 'revisions':{shot['shot_id']:1}, 'feedback':[]})
    monkeypatch.setattr('manimind.production_control.active_feedback', lambda _: [{'repairs':[repair]}])
    def forbidden():
        raise AssertionError('title edit must not load model credentials')
    monkeypatch.setattr('manimind.worker_adapters.load_llm_runtime_config', forbidden)
    sends = ledger_summary(Path(plan.runtime_layout.project_context_dir))['sends']
    result = adapter.render(plan=plan, segment=plan.segments[0], task=task, session_id='title', shared_context=context)
    changed = result.metadata['swiss_production']['shots'][0]
    assert json.loads(Path(changed['slots_path']).read_text(encoding='utf-8')) == json.loads(parent)
    assert '新的明确标题' in Path(changed['html_path']).read_text(encoding='utf-8')
    assert ledger_summary(Path(plan.runtime_layout.project_context_dir))['sends']==sends


def test_one_html_shot_rework_preserves_sibling_bytes_and_waveform(tmp_path,monkeypatch):
    from test_worker_adapters import _plan,_task,_shared_context,_install_text_stub,_worker_tool_reply
    from test_execution_control import Response
    from production_fixtures import write_voice,swiss_slots
    _install_text_stub(monkeypatch)
    plan=_plan(tmp_path)
    context=_shared_context()
    context['storyboard_outline'][0].update(duration_seconds=30,estimated_seconds=30)
    first=context['swiss_shots'][0];first['end_seconds']=15
    context['swiss_shots'].append({**first,'shot_id':'seg-1-2','start_seconds':15,'end_seconds':30})
    monkeypatch.setattr('manimind.worker_adapters._find_tool',lambda *_:'ffmpeg')
    def concatenate(command,**kwargs):
        Path(command[-1]).write_bytes(b'combined clips')
        return SimpleNamespace(returncode=0,stdout='',stderr='')
    monkeypatch.setattr('manimind.worker_adapters.subprocess.run',concatenate)
    calls=[];writes=[]
    changed=False
    def generate(request,timeout):
        body=json.loads(request.data)
        calls.append(body)
        slots=swiss_slots()
        if changed:slots['markup']+='<span id="corrected-label">修正标签</span>'
        reply=_worker_tool_reply(json.dumps(slots),body['messages'])
        if reply['tool_calls'][0]['function']['name']=='write_source':
            payload=json.loads(next(message['content'] for message in body['messages']
                if message['role']=='user').split('输入载荷（JSON）：\n',1)[1])
            writes.append(payload)
        return Response({'choices':[{'message':reply}],
            'usage':{'prompt_tokens':10,'completion_tokens':4}})
    monkeypatch.setattr('manimind.llm_client._open_model_http',generate)
    adapter=HtmlWorkerAdapter();task=_task('render.seg-1.html','html_worker')
    original=adapter.render(plan=plan,segment=plan.segments[0],task=task,session_id='initial',shared_context=context)
    assert [payload['swiss_shot']['shot_id'] for payload in writes]==['seg-1-1','seg-1-2']
    record=original.metadata['swiss_production']['shots'][0]
    before={p:Path(p).read_bytes() for p in record['bindings']}
    waveform=Path(write_voice(Path(plan.runtime_layout.output_dir)/'locked.wav','保持声音。',duration=1))
    audio_before=waveform.read_bytes()
    target='seg-1-2'
    work={'work_id':'explicit-target-work','allowed':[{'stage':'dispatch','task_id':task.id,'targets':[target],
          'profile':'html','resources':PROFILES['html'],'max_operations':1,'recipes':None}]}
    root=Path(plan.runtime_layout.project_context_dir)
    _write_json(root/'production-control.json',{'version':1,'status':'running','revisions':{target:1},
        'feedback':[],'active_work':work})
    repaired_context={**context,'_target_shot':target,
        '_existing_shots':{s['shot_id']:s for s in original.metadata['swiss_production']['shots']},
        '_existing_shot_specs':{s['shot_id']:s for s in context['swiss_shots']}}
    changed=True
    result=adapter.render(plan=plan,segment=plan.segments[0],task=task,session_id='repair',shared_context=repaired_context)
    assert [payload['swiss_shot']['shot_id'] for payload in writes]==['seg-1-1','seg-1-2',target]
    assert all(Path(p).read_bytes()==data for p,data in before.items())
    assert waveform.read_bytes()==audio_before
    corrected=result.metadata['swiss_production']['shots'][1]
    assert '修正标签' in Path(corrected['html_path']).read_text(encoding='utf-8')
    assert writes[-1]['current_source']
    from manimind.execution_control import ledger_summary
    assert ledger_summary(root)['sends']==len(calls)
