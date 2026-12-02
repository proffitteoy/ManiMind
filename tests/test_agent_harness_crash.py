"""Abrupt process exits exercise the real worker agent and SQLite checkpoints."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest
from langchain_core.messages import ToolMessage
from langgraph.checkpoint.sqlite import SqliteSaver

from test_agent_harness import ScriptedModel, happy, run
from test_execution_control import plan as plan_fixture
from manimind import agent_harness as harness
from manimind.execution_control import RequestBlocked
from manimind.runtime_store import _write_json


def _run_child(root, window, phase):
    """Use synthetic render bytes while leaving agent/checkpointer behavior real."""
    plan = plan_fixture.__wrapped__(root, pytest.MonkeyPatch())
    output = Path(plan.runtime_layout.output_dir) / 'manim' / 's2'
    output.mkdir(parents=True, exist_ok=True)
    mode = os.environ.get('MANIMIND_RECOVERY_MEDIA', 'synthetic')
    text = ('<!doctype html><html><body style="margin:0;background:#f7f0dd"><div id="dot" '
            'style="position:absolute;top:300px;width:120px;height:120px;border-radius:60px;background:#355fdd"></div>'
            '<script>window.__timelines={scene:{duration:()=>2,seek(t){document.getElementById("dot").style.left=(200+t*200)+"px";}}};</script></body></html>'
            if mode=='html' else 'from manim import *\nclass RecoveryScene(Scene):\n    def construct(self):\n        self.add(Dot())\n        self.wait(2)\n'
            if mode=='manimce' else 'good')
    source, media, report, frame = [output / name for name in (
        'scene.py', 'scene.mp4', 'scene.visual-quality.json', 'frame.png')]
    effects = root / 'render-effects.json'
    checked = {}
    if phase=='crash' and window=='process':
        from manimind import execution_control
        original_process = execution_control.run_logged_process
        def stop_during_process(*args, **kwargs):
            def exit_after_output(line):
                if line and ('Animation ' in line or '[manimind-progress]' in line):
                    os._exit(75)
            return original_process(*args, **{**kwargs, 'on_output':exit_after_output})
        execution_control.run_logged_process = stop_during_process

    def validate(text):
        count = json.loads(effects.read_text(encoding='utf-8'))['count'] if effects.exists() else 0
        _write_json(effects, {'count': count + 1})
        source.write_text(text, encoding='utf-8')
        if mode!='synthetic':
            from manimind.worker_adapters import render_html_to_video, _render_scene, _locate_rendered_video, _manim_executable
            from manimind.visual_quality import inspect_video
            if mode=='html':
                (output/'index.html').write_text(text,encoding='utf-8')
                render_html_to_video(output,media)
            else:
                import shutil
                success, log = _render_scene(manim_bin=_manim_executable('manimce'),scene_file=source,
                    scene_class='RecoveryScene',quality='ql',timeout=60,media_dir=output/'media',backend='manimce')
                if not success:
                    raise RuntimeError(log)
                shutil.copyfile(_locate_rendered_video(output/'media','RecoveryScene'),media)
            quality = inspect_video(media,key_times=[.1,1,1.9])
            checked.update(attempts=count+1, quality=quality)
            if phase=='crash' and window=='started':
                os._exit(71)
            return
        media.write_bytes(('video:' + text).encode())
        frame.write_bytes(('frame:' + text).encode())
        quality = {'status': 'pass', 'report_path': str(report), 'issues': [],
                   'samples': [{'path': str(frame), 'time_seconds': 0}],
                   'video_sha256': hashlib.sha256(media.read_bytes()).hexdigest()}
        _write_json(report, quality)
        checked.update(attempts=count + 1, quality=quality)
        if phase == 'crash' and window == 'started':
            # A real effect happened, but neither validation nor completion is saved.
            os._exit(71)

    def write_then_exit(path, value):
        _write_json(path, value)
        if (phase == 'crash' and window == 'completed' and Path(path).parent.name == 'tools'
                and value.get('status') == 'completed'
                and value.get('call', {}).get('name') == 'render_candidate'):
            # The ToolMessage exists in its receipt, but has not returned to the graph.
            os._exit(72)
        if phase=='crash' and window=='validated' and Path(path).name=='validation.json':
            os._exit(73)
        if phase=='crash' and window=='submitted' and Path(path).name=='submission.json':
            os._exit(74)

    harness._write_json = write_then_exit
    replies = happy(text) if phase == 'crash' else ([happy(text)[-1]] if window in {'completed','validated'} else [])
    model = ScriptedModel(replies=replies)
    harness.ControlledChatModel = lambda **kwargs: model
    worker = {'plan': plan, 'validate': validate, 'checked': checked,
              'artifacts': lambda: ([str(source),str(media),checked['quality']['report_path'],
                                    *[s['path'] for s in checked['quality']['samples']]]
                                    if mode!='synthetic' and checked else [str(source), str(media), str(report), str(frame)])}
    try:
        text, meta = run(worker, limit=0)
    except (RequestBlocked, harness.CandidateRejected) as exc:
        result = {'status': 'blocked', 'error_type': type(exc).__name__, 'message': str(exc)}
    else:
        result = {'status': 'submitted', 'text': text, 'agent_work_dir': meta['agent_work_dir'],
                  'tool_messages': [message.model_dump(mode='json') for message in (model.seen[-1] if model.seen else [])
                                    if isinstance(message, ToolMessage)]}
    result['model_calls'] = model.cursor
    result.update(window=window, media_mode=mode, phase=phase)
    _write_json(root / 'restart-result.json', result)


def _process(root, window, phase):
    env = os.environ.copy()
    env['PYTHONPATH'] = os.pathsep.join([str(Path(__file__).resolve().parent),
                                       str(Path(__file__).resolve().parents[1] / 'src')])
    env['LANGSMITH_TRACING'] = 'false'
    return subprocess.run([sys.executable, str(Path(__file__).resolve()), str(root), window, phase],
                          env=env, capture_output=True, text=True, encoding='utf-8', timeout=90)


@pytest.mark.parametrize('window,exit_code', [('started', 71), ('completed', 72)])
def test_abrupt_render_exit_recovers_without_repeating_effect(tmp_path, window, exit_code):
    crashed = _process(tmp_path, window, 'crash')
    assert crashed.returncode == exit_code, crashed.stdout + crashed.stderr
    assert json.loads((tmp_path / 'render-effects.json').read_text()) == {'count': 1}
    assert not (tmp_path / 'restart-result.json').exists()

    folders = list((tmp_path / 'runtime' / 'sessions' / 'origin' / 'agent-work').iterdir())
    assert len(folders) == 1
    work = folders[0]
    receipts = [json.loads(path.read_text(encoding='utf-8')) for path in (work / 'tools').glob('*.json')]
    render = next(value for value in receipts if value['call']['name'] == 'render_candidate')
    assert render['status'] == window
    assert (work / 'validation.json').exists() == (window == 'completed')
    assert not (work / 'submission.json').exists()
    with SqliteSaver.from_conn_string(str(work / 'checkpoints.sqlite3')) as saver:
        checkpoint = saver.get_tuple({'configurable': {'thread_id': work.name}})
        assert checkpoint is not None
        messages = checkpoint.checkpoint['channel_values']['messages']
        assert any(call['id'] == 'render' for message in messages
                   for call in getattr(message, 'tool_calls', []))
        assert not any(isinstance(message, ToolMessage) and message.tool_call_id == 'render'
                       for message in messages)

    restarted = _process(tmp_path, window, 'restart')
    assert restarted.returncode == 0, restarted.stdout + restarted.stderr
    result = json.loads((tmp_path / 'restart-result.json').read_text(encoding='utf-8'))
    assert json.loads((tmp_path / 'render-effects.json').read_text()) == {'count': 1}
    if window == 'started':
        assert result['status'] == 'blocked' and result['error_type'] == 'RequestBlocked'
        assert 'tool_result_unknown:render_candidate' in result['message']
        assert result['model_calls'] == 0
        assert not (work / 'submission.json').exists()
    else:
        assert result['status'] == 'submitted' and result['text'] == 'good'
        assert Path(result['agent_work_dir']) == work
        assert result['model_calls'] == 1
        returned = next(value for value in result['tool_messages'] if value['tool_call_id'] == 'render')
        # LangGraph adds a message ID when it appends the receipt to the channel.
        assert {key: value for key, value in returned.items() if key != 'id'} == {
            key: value for key, value in render['message'].items() if key != 'id'}
        assert (work / 'submission.json').is_file()


@pytest.mark.parametrize('window,exit_code', [('validated',73),('submitted',74)])
def test_saved_validation_and_submission_survive_process_death(tmp_path,window,exit_code):
    assert _process(tmp_path,window,'crash').returncode==exit_code
    restarted=_process(tmp_path,window,'restart')
    assert restarted.returncode==0,restarted.stdout+restarted.stderr
    result=json.loads((tmp_path/'restart-result.json').read_text(encoding='utf-8'))
    assert result['status']=='submitted' and json.loads((tmp_path/'render-effects.json').read_text())['count']==1
    assert result['model_calls']==(1 if window=='validated' else 0)


@pytest.mark.skipif(os.environ.get('MANIMIND_RUN_RECOVERY_RENDER_SMOKE')!='1',reason='explicit local real-media crash smoke')
@pytest.mark.parametrize('mode',['html','manimce'])
@pytest.mark.parametrize('window,code',[('started',71),('validated',73),('completed',72),('submitted',74)])
def test_real_two_second_media_crash_windows(tmp_path,monkeypatch,mode,window,code):
    monkeypatch.setenv('MANIMIND_RECOVERY_MEDIA',mode)
    crashed=_process(tmp_path,window,'crash')
    assert crashed.returncode==code,crashed.stdout+crashed.stderr
    restarted=_process(tmp_path,window,'restart')
    assert restarted.returncode==0,restarted.stdout+restarted.stderr
    result=json.loads((tmp_path/'restart-result.json').read_text(encoding='utf-8'))
    assert result['status']==('blocked' if window=='started' else 'submitted')
    assert json.loads((tmp_path/'render-effects.json').read_text())['count']==1


@pytest.mark.skipif(os.environ.get('MANIMIND_RUN_RECOVERY_RENDER_SMOKE')!='1' or os.name!='nt',reason='explicit Windows Job Object crash smoke')
@pytest.mark.parametrize('mode',['html','manimce'])
def test_real_render_parent_exit_reaps_owned_process_and_blocks_duplicate(tmp_path,monkeypatch,mode):
    import psutil
    monkeypatch.setenv('MANIMIND_RECOVERY_MEDIA',mode)
    crashed=_process(tmp_path,'process','crash')
    assert crashed.returncode==75,crashed.stdout+crashed.stderr
    events=tmp_path/'runtime/sessions/origin/render-events.jsonl'
    pids=[json.loads(line)['process_pid'] for line in events.read_text(encoding='utf-8').splitlines()
          if json.loads(line)['event']=='process_started']
    assert pids
    processes=[]
    for pid in pids:
        try:
            processes.append(psutil.Process(pid))
        except psutil.NoSuchProcess:
            pass
    _, alive=psutil.wait_procs(processes,timeout=3)
    assert not alive
    restarted=_process(tmp_path,'process','restart')
    assert restarted.returncode==0,restarted.stdout+restarted.stderr
    result=json.loads((tmp_path/'restart-result.json').read_text(encoding='utf-8'))
    assert result['status']=='blocked' and result['model_calls']==0
    assert json.loads((tmp_path/'render-effects.json').read_text())['count']==1


if __name__ == '__main__':
    _run_child(Path(sys.argv[1]), sys.argv[2], sys.argv[3])
