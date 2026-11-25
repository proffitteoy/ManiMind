import copy
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

from manimind.worker_adapters import HtmlWorkerAdapter
from manimind.execution_control import PROFILES
from manimind.runtime_store import _write_json


def test_one_html_shot_rework_preserves_sibling_bytes_and_waveform(tmp_path,monkeypatch):
    from test_worker_adapters import _plan,_task,_shared_context,_install_text_stub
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
    calls=[]
    changed=False
    def generate(**kwargs):
        calls.append(kwargs['prompt'])
        slots=swiss_slots()
        if changed:slots['markup']+='<span id="corrected-label">修正标签</span>'
        return json.dumps(slots),{'model':'fixture'}
    monkeypatch.setattr('manimind.worker_adapters.generate_text_for_role',generate)
    adapter=HtmlWorkerAdapter();task=_task('render.seg-1.html','html_worker')
    original=adapter.render(plan=plan,segment=plan.segments[0],task=task,session_id='initial',shared_context=context)
    assert len(calls)==2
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
    assert len(calls)==3
    assert all(Path(p).read_bytes()==data for p,data in before.items())
    assert waveform.read_bytes()==audio_before
    corrected=result.metadata['swiss_production']['shots'][1]
    assert '修正标签' in Path(corrected['html_path']).read_text(encoding='utf-8')
    assert 'current_source' in calls[-1]
