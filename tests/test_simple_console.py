import json
from pathlib import Path

import pytest


def test_progress_view_distinguishes_queue_model_wait_and_real_frame_counts():
    import io
    from manimind.simple_console import ProgressDisplay
    output=io.StringIO()
    display=ProgressDisplay('配音',stream=output)
    def emit(**row):display.update('[manimind-progress] '+json.dumps(row,ensure_ascii=False))
    emit(kind='task',task='audio.synthesis',label='整稿配音',state='progress',
         detail='已生成 4624 令牌 · 0.8 令牌/秒',tokens=4624)
    emit(kind='task',task='render.a.html',label='模型请求',state='waiting_model')
    emit(kind='resources',task='render.pool',label='本地渲染资源',active=1,workers=3,queued=2)
    emit(kind='task',task='render.b.html',label='HTML 渲染',state='progress',completed=12,total=30,unit='帧')
    content=output.getvalue()
    assert '12/30帧' in content and '等待模型' in content and '4624' in content
    assert '%' not in content and '62810' not in content
    lines='\n'.join(display.lines())
    assert '运行 1/3' in lines and '排队 2' in lines and '等待模型' in lines
    assert '\x1b[' not in content
    emit(kind='message',task='diagnostic',label='错误说明',detail='first\n\x1b[31msecond\x1b[0m')
    assert output.getvalue().endswith('错误说明 · first second\n')

from test_execution_control import plan
from test_production_control import write
from manimind import simple_console as ui
from manimind.production_control import advance, load_control, state_path
from manimind.runtime_store import _write_json


def test_console_resume_clears_prior_stop_before_launching_child(plan, tmp_path, monkeypatch):
    import sys
    from manimind import execution_control
    stop = Path(plan.runtime_layout.project_context_dir) / 'stop-requested'
    stop.write_text('stop', encoding='utf-8')
    completed = tmp_path / 'resumed.txt'
    run = execution_control.run_logged_process
    def child(command, **kwargs):
        return run([sys.executable, '-c',
            'from pathlib import Path; import sys; Path(sys.argv[1]).write_text("resumed")', str(completed)], **kwargs)
    monkeypatch.setattr(execution_control, 'run_logged_process', child)
    ui._run_part(plan, tmp_path / 'manifest.json', 'resume-stop', 'run-to-review')
    assert completed.read_text() == 'resumed'
    assert not stop.exists()


@pytest.mark.parametrize('obstruction', ['stale_checkpoint', 'active_writer'])
def test_console_resume_preserves_stop_when_admission_fails(plan, tmp_path, monkeypatch, obstruction):
    from contextlib import nullcontext
    from manimind import production_control as control
    from manimind.production_graph import update
    control.ensure_control(plan)
    shown = control.status(plan)
    stop = Path(plan.runtime_layout.project_context_dir) / 'stop-requested'
    stop.write_text('stop', encoding='utf-8')
    monkeypatch.setattr('manimind.execution_control.run_logged_process',
        lambda *args, **kwargs: pytest.fail('failed admission must not launch a child'))
    if obstruction == 'stale_checkpoint':
        state = control.load_control(plan)
        state['batch_size'] += 1
        with control.project_lock(plan): update(plan, state)
        monkeypatch.setattr(ui, 'status', lambda _: shown)
    lock = control.project_lock(plan) if obstruction == 'active_writer' else nullcontext()
    with lock, pytest.raises((ValueError, RuntimeError), match='stale_production_checkpoint_or_version|project_execution_in_progress'):
        ui._run_part(plan, tmp_path / 'manifest.json', 'resume-stop', 'run-to-review')
    assert stop.read_text(encoding='utf-8') == 'stop'


def test_live_panel_keeps_part_shot_and_real_progress_through_model_and_tool_events(monkeypatch):
    import io
    from rich.console import Console
    monkeypatch.setenv('TERM','xterm-256color')
    output=io.StringIO()
    console=Console(file=output,force_terminal=True,legacy_windows=False,width=150,height=30,record=True)
    display=ui.ProgressDisplay('画面批量制作',part='batch',console=console,project='语音拓扑')
    def emit(**row):display.update('[manimind-progress] '+json.dumps(row,ensure_ascii=False))
    emit(kind='task',task='render.shot-05.html',label='等待镜头制作',state='queued',part='batch',
        shot_id='shot-05',shot_title='从局部结构到尺度变化',shot_index=5,shot_total=18)
    emit(kind='task',task='render.shot-05.html',label='模型请求',state='waiting_model')
    emit(kind='task',task='render.shot-05.html',label='HTML 渲染',state='progress',completed=72,total=240,unit='帧')
    emit(kind='task',task='render.shot-06.manim',label='模型请求',state='waiting_model',part='batch',
        shot_id='shot-06',shot_title='边界与连通分量',shot_index=6,shot_total=18)
    console.print(display.renderable())
    snapshot=console.export_text()
    assert 'PART 06 / 09' in snapshot and '分镜 05/18' in snapshot and 'shot-05' in snapshot
    assert '72/240帧 30%' in snapshot and '等待模型' in snapshot and '全片 18 镜' in snapshot
    assert len(display.tasks)==2 and len(display.progress.tasks)==2
    display.start()
    display.update('a raw loader line that belongs only in the diagnostic log\n')
    display.close()
    assert '\x1b[?1049h' in output.getvalue() and '\x1b[?1049l' in output.getvalue()
    assert 'a raw loader line' not in output.getvalue()


def test_preflight_percent_does_not_leak_into_next_render_and_unknown_tts_has_no_percent(monkeypatch):
    import io
    from rich.console import Console
    monkeypatch.setenv('TERM','xterm-256color')
    console=Console(file=io.StringIO(),force_terminal=True,legacy_windows=False,width=140,record=True)
    display=ui.ProgressDisplay('画面批量制作',part='batch',console=console)
    def emit(**row):display.update('[manimind-progress] '+json.dumps(row,ensure_ascii=False))
    emit(kind='task',task='render.s1.html',label='关键帧预检',state='progress',completed=4,total=4,unit='帧')
    emit(kind='task',task='render.s1.html',label='完整渲染',state='started')
    console.print(display.renderable())
    assert '100%' not in console.export_text()
    emit(kind='phase',task='phase',label='配音与实测对齐',state='started',action='audio')
    emit(kind='task',task='audio.synthesis',label='整稿配音',state='progress',tokens=4624,
        detail='已生成 4624 令牌，继续连续生成')
    console.print(display.renderable())
    snapshot=console.export_text()
    assert '4624 令牌' in snapshot and '%' not in snapshot and '余00:' not in snapshot


def test_unknown_progress_has_no_bar_and_step_clock_does_not_include_model_wait(monkeypatch):
    import io
    from rich.console import Console
    from rich.text import Text
    now=[10.0]
    monkeypatch.setattr(ui.time,'monotonic',lambda:now[0])
    console=Console(file=io.StringIO(),width=160,record=True)
    display=ui.ProgressDisplay('画面批量制作',part='batch',console=console,
                              completed_parts=['script','audio'])
    def emit(**event):display.update('[manimind-progress] '+json.dumps(event))
    emit(kind='task',task='render.s1.html',label='模型请求',state='waiting_model')
    console.print(display.renderable())
    task=display.progress.tasks[0]
    assert isinstance(display.wide_columns[4].render(task),Text)
    assert display.wide_columns[4].render(task).plain=='—'
    now[0]=70.0
    emit(kind='task',task='render.s1.html',label='HTML 渲染',state='started')
    now[0]=72.0
    emit(kind='task',task='render.s1.html',label='HTML 渲染',completed=2,total=10,unit='帧')
    console.print(display.renderable())
    assert display.progress.tasks[0].fields['timing'].startswith('00:00:02')
    assert display.progress.tasks[0].fields['measured'] is True
    snapshot=console.export_text()
    assert '总量未知' in snapshot and '进度条只表示当前子步骤' in snapshot
    assert '✓ 完整讲稿' in snapshot and '✓ 完整配音' in snapshot


def test_redirected_frame_progress_is_throttled_and_still_identifies_the_shot():
    import io
    output=io.StringIO()
    display=ui.ProgressDisplay('画面批量制作',part='batch',stream=output)
    for frame in range(200):
        display.update('[manimind-progress] '+json.dumps({'kind':'task','task':'render.shot-03.html',
            'label':'HTML 渲染','state':'progress','completed':frame,'total':200,'unit':'帧',
            'shot_id':'shot-03','shot_title':'对象与关系','shot_index':3,'shot_total':12}))
    assert len(output.getvalue().splitlines())<8
    assert 'Part 6/9' in output.getvalue() and '分镜 03/12' in output.getvalue()
    assert '\x1b[' not in output.getvalue()


def test_plain_retries_merge_per_shot_and_keep_changes_and_outcomes():
    import io
    output = io.StringIO()
    display = ui.ProgressDisplay('画面制作', part='batch', stream=output)
    for sid, reason in [('s1','布局'), ('s2','布局'), ('s1','布局'), ('s1','时长'), ('s1','布局')]:
        display.update('[manimind-progress] '+json.dumps(dict(kind='task', task='render.'+sid+'.html',
            shot_id=sid, label='修正当前候选', state='retrying', detail=reason)))
    display.update('[manimind-progress] '+json.dumps(dict(kind='task', task='render.s1.html',
        shot_id='s1', label='渲染结束', state='completed')))
    display.close()
    text = output.getvalue()
    notices = [line for line in text.splitlines() if '自动返修' in line]
    assert len(notices) == 3 and '时长' in notices[2] and '渲染结束' in text
    assert '布局 3 次' in text and '时长 1 次' in text


def test_incomplete_or_malformed_progress_cannot_stop_the_production_view(monkeypatch):
    import io
    from rich.console import Console
    monkeypatch.setenv('TERM','xterm-256color')
    console=Console(file=io.StringIO(),width=120,record=True)
    display=ui.ProgressDisplay('画面批量制作',part='batch',console=console)
    for event in ('not json',json.dumps({'kind':'task','task':'render.s1.html','label':'渲染',
            'state':{},'shot_index':[],'shot_total':None,'completed':'not a number','total':float('inf'),
            'job_done':'yes'}),json.dumps({'kind':'phase','task':'phase','label':'bad','action':[]})):
        display.update('[manimind-progress] '+event)
    console.print(display.renderable())
    assert '100%' not in console.export_text()


@pytest.mark.parametrize('width',[60,80,90,110,150])
def test_panel_right_border_stays_on_one_terminal_column_with_cjk_and_resize(monkeypatch,width):
    import io
    from rich.console import Console
    from rich.segment import Segment
    monkeypatch.setenv('TERM','xterm-256color')
    console=Console(file=io.StringIO(),width=150,height=28,force_terminal=True,legacy_windows=False)
    display=ui.ProgressDisplay('画面批量制作',console=console,part='batch',project='中英文 Voice 混排')
    display.update('[manimind-progress] '+json.dumps({'kind':'task','task':'render.shot-05.html',
        'label':'HTML 渲染','state':'progress','shot_id':'shot-05','shot_title':'局部结构与 English 标签',
        'shot_index':5,'shot_total':18,'completed':72,'total':240,'unit':'帧'},ensure_ascii=False))
    for resized_width in (width,150):
        console.width=resized_width
        lines=console.render_lines(display.renderable(),console.options,pad=False)
        bordered=[line for line in lines if ''.join(segment.text for segment in line).startswith(('│','╭','╰'))]
        assert len(bordered)>5
        assert all(Segment.get_line_length(line)==resized_width for line in bordered)
        assert all(''.join(segment.text for segment in line).rstrip().endswith(('│','╮','╯')) for line in bordered)
        snapshot='\n'.join(''.join(segment.text for segment in line) for line in lines)
        assert all(value in snapshot for value in ('PART 06 / 09','05/18','shot-05','HTML 渲染','72/240帧 30%'))
        assert any(segment.style and segment.style.bgcolor and segment.style.bgcolor.name=='cyan'
                   and Segment.get_line_length([segment])>=2 for line in lines for segment in line)


def test_error_panel_exposes_measurements_context_and_recovery_without_credentials(monkeypatch):
    import io
    from rich.console import Console
    from manimind.failure import failure_summary
    secret='live-terminal-fixture-secret'
    monkeypatch.setenv('MANIMIND_WORKER_API_KEY',secret)
    error=RuntimeError('visual_quality_failed:'+secret)
    error.failure_context={'part':'batch','shot_id':'shot-05','shot_title':'尺度变化','shot_index':5,'shot_total':18}
    error.quality_diagnostic={'report_path':'F:/diagnostic/shot-05.json','issues':[{
        'time_seconds':1.25,'reason':'too_much_screen_text','excess_units':34,
        'metrics':[{'metric':'text_units','actual':104,'threshold':70,'comparison':'<='}],
        'ocr_lines':[{'text':'需要精简的具体段落','units':104}]}]}
    wrapper=RuntimeError('render_failed:render.shot-05.html')
    wrapper.__cause__=error
    console=Console(file=io.StringIO(),width=120,record=True)
    console.print(ui.failure_panel(failure_summary(wrapper),title='Part 6/9 · 画面制作',
                                  diagnostics=['F:/diagnostic/console.log']))
    snapshot=console.export_text()
    assert all(value in snapshot for value in ('分镜 05/18','shot-05','1.25 秒','104','<= 70',
        '需要精简的具体段落','F:/diagnostic/shot-05.json','F:/diagnostic/console.log','下一步'))
    assert secret not in snapshot


def test_local_tool_timeout_and_missing_file_do_not_recommend_provider_reconciliation():
    import subprocess
    from manimind.failure import failure_summary
    summary=failure_summary(subprocess.TimeoutExpired(['ffmpeg','-i','clip.mp4'],30))
    assert summary['category']=='timeout' and summary['retry_mode']=='resume_after_fix'
    assert '本地工具' in summary['message'] and '供应商' not in summary['next_step']
    summary=failure_summary(FileNotFoundError('receipt.json'))
    assert summary['category']=='input_missing' and '路径' in summary['next_step']


@pytest.mark.parametrize('reason,owner,human',[
    ('agent_content_repair_limit:bad source','worker',False),
    ('agent_infrastructure_repair_limit:BrokenPipeError','harness',False),
    ('shot_math_spec_invalid:shot-1:checks','coordinator',False),
    ('shot_visual_elements_invalid:shot-2:quote_outside_shot','coordinator',False),
    ('request_result_unknown_or_in_flight','human',True),
    ('tool_result_unknown:render_candidate','human',True),
    ('request_budget_exceeded','human',True),
])
def test_failure_ownership_distinguishes_agent_repairs_from_necessary_human_decisions(reason,owner,human):
    from manimind.failure import failure_summary
    result=failure_summary(RuntimeError(reason))
    assert result['recovery_owner']==owner and result['human_action_required'] is human


def mount(plan, tmp_path, monkeypatch):
    manifest = tmp_path/'manifest.json'
    manifest.write_text('{}', encoding='utf-8')
    monkeypatch.setattr(ui, 'load_project_plan', lambda path: plan)
    return manifest


def test_blocked_spoken_reader_shows_concrete_audit_without_starting_production(plan,monkeypatch):
    monkeypatch.setattr('manimind.stages.audio.prepare_spoken_narration',
                        lambda *_:pytest.fail('opening feedback must not execute'))
    state=load_control(plan)
    state.update(status='blocked',action='audio',error='ValueError:spoken_reading_audit_blocked')
    _write_json(state_path(plan),state)
    reading=Path(plan.runtime_layout.project_context_dir)/'spoken-narration.json'
    _write_json(reading,{'status':'block','candidate':{'full_spoken_text':'模型 凯艾恩恩。'},
        'audit':{'status':'block','checks':[{'name':'english','status':'block',
            'evidence':'KNN多出艾音节，应保留K-N-N三个字母。<script>'}]}})
    before=state_path(plan).read_bytes(),reading.read_bytes()
    page=ui.review_page(plan,state).read_text(encoding='utf-8')
    assert 'KNN多出艾音节' in page and '&lt;script&gt;' in page and '<script>' not in page
    assert '定向修复' in page and '独立审核' in page
    assert (state_path(plan).read_bytes(),reading.read_bytes())==before


@pytest.mark.parametrize('with_script', [False, True])
def test_questions_and_unknown_commands_are_read_only(plan, tmp_path, monkeypatch, with_script):
    from test_executor_review_flow import _install_executor_stubs
    from manimind.production_graph import snapshot
    manifest = mount(plan, tmp_path, monkeypatch)
    if with_script:
        _install_executor_stubs(monkeypatch)
        assert advance(plan, 'one', str(manifest))['checkpoint'] == 'script'
    before = load_control(plan), snapshot(plan)
    answers = iter(['怎么看讲稿？', 'status', '状太', '修改', '', '退出'])
    ui.run_console(manifest, 'one', read=lambda _: next(answers), open_file=lambda _:None,
                   run_part=lambda *_:pytest.fail('a question must not dispatch work'))
    assert load_control(plan) == before[0]
    assert getattr(snapshot(plan), 'config', None) == getattr(before[1], 'config', None)


def test_plain_help_does_not_regenerate_review_page(plan, tmp_path, monkeypatch):
    from test_executor_review_flow import _install_executor_stubs
    _install_executor_stubs(monkeypatch)
    manifest = mount(plan, tmp_path, monkeypatch)
    advance(plan, 'one', str(manifest))
    answers = iter(['帮助', '', '怎么看讲稿？', '退出'])
    def read(prompt):
        monkeypatch.setattr(ui, 'status', lambda *_:pytest.fail('unnecessary status query'))
        monkeypatch.setattr(ui, 'review_page', lambda *_a, **_kw:pytest.fail('repeated page'))
        return next(answers)
    ui.run_console(manifest, 'one', read=read, open_file=lambda _:None,
                   run_part=lambda *_:pytest.fail('help must not execute'))


def test_plain_feedback_can_target_a_shot_with_an_empty_manifest(plan, tmp_path, monkeypatch):
    from manimind.console_controller import ConsoleController
    manifest = mount(plan, tmp_path, monkeypatch)
    current = dict(ui.status(plan), status='waiting_for_human', checkpoint='final', action='final',
                   targets=[], shots=[{'shot_id':'s05'}, {'shot_id':'s050'}])
    plan.segments = []
    monkeypatch.setattr(ui, 'status', lambda _:current)
    monkeypatch.setattr(ui, 'review_page', lambda *a,**kw:manifest)
    monkeypatch.setattr(ui, 'rework_preview', lambda *a,**kw:None)
    submitted = []
    monkeypatch.setattr(ConsoleController, 'submit', lambda self,action,shown,**kw:submitted.append((action,kw)))
    answers = iter(['修改 s05的标签太小', '退出'])
    ui.run_console(manifest, 'one', read=lambda _:next(answers), open_file=lambda _:None, run_part=lambda *_:None)
    assert submitted == [('return', dict(checkpoint='final', reason='s05的标签太小', segment_id=None, shot_id='s05'))]
    current['targets'] = ['s05']
    answers = iter(['修改 s09 的字幕', '修改 s05 和 s050', '退出'])
    ui.run_console(manifest, 'one', read=lambda _:next(answers), open_file=lambda _:None,
                   run_part=lambda *_:pytest.fail('never fall back to a different target'))
    assert len(submitted) == 1


def test_plain_feedback_accepts_a_segment_with_a_distinct_shot_id(plan, tmp_path, monkeypatch):
    from manimind.console_controller import ConsoleController
    manifest = mount(plan, tmp_path, monkeypatch)
    current = dict(ui.status(plan), status='ready', action='batch', targets=[],
                   shots=[{'shot_id':'shot-01', 'segment_id':'s1'}])
    monkeypatch.setattr(ui, 'status', lambda _:current)
    monkeypatch.setattr(ui, 'rework_preview', lambda *a, **kw:None)
    submitted = []
    monkeypatch.setattr(ConsoleController, 'submit', lambda self, action, shown, **kw:submitted.append(kw))
    answers = iter(['修改 s1 段落画面', '退出'])
    ui.run_console(manifest, 'one', read=lambda _:next(answers), run_part=lambda *_:None)
    assert submitted == [dict(checkpoint='batch', reason='s1 段落画面', segment_id='s1', shot_id=None)]


def test_plain_stages_use_verified_shots_without_rebinding_commands(plan, tmp_path, monkeypatch, capsys):
    from manimind import console_controller as controller
    manifest = mount(plan, tmp_path, monkeypatch)
    shots = [{'shot_id':'s05', 'title':'定义'}]
    shown = dict(ui.status(plan), action='batch', shots=shots)
    verified = dict(shown, rendered_tasks=['render.s05.html'], target_version='new-version',
                    current_versions={'storyboard':{'version':'board'}}, request_results={16:'succeeded'})
    event = dict(kind='request', task='render.s05.html', label='画面请求', part='batch',
                 state='waiting_model', attempt_id=16)
    journal = Path(plan.runtime_layout.project_context_dir)/'progress-events.jsonl'
    journal.write_text(json.dumps(event)+'\n', encoding='utf-8')
    monkeypatch.setattr(ui, 'status', lambda _:shown)
    monkeypatch.setattr(controller, 'status', lambda *a, **kw:verified)
    monkeypatch.setattr('manimind.production_assets.read_version', lambda ref:{'shots':shots})
    monkeypatch.setattr(controller, '_media_valid', lambda *a, **kw:True)
    submitted = []
    monkeypatch.setattr(controller.ConsoleController, 'continue_command',
                        lambda self, current, **kw:submitted.append(current['target_version']))
    answers = iter(['阶段 画面制作', '阶段 镜头规划', '历史 画面制作', '继续', '退出'])
    ui.run_console(manifest, 'one', read=lambda _:next(answers), run_part=lambda *_:None)
    output = capsys.readouterr().out
    assert output.count('当前版本就绪 1/1 镜') == 2
    assert '画面请求 · 执行结束' in output
    assert submitted == [shown['target_version']]


def test_plain_query_skips_estimates_and_ledger_totals_but_keeps_versions(plan, monkeypatch):
    from manimind import production_control
    full = production_control.status(plan)
    def unexpected(*args, **kwargs):
        pytest.fail('looking at the prompt must not plan production or total the ledger')
    for name in ('sync_routes', 'work_list', 'ledger_summary'):
        monkeypatch.setattr(production_control, name, unexpected)
    short = ui.status(plan)
    for key in ('status', 'action', 'available_actions', 'checkpoint_id', 'target_version',
                'pending_requests', 'blocking_requests', 'unsettled_requests'):
        assert short[key] == full[key]


def test_visual_target_choices_use_shot_titles_and_recording_times(plan, tmp_path, capsys):
    import wave
    audio = tmp_path/'voice.wav'
    with wave.open(str(audio), 'wb') as stream:
        stream.setparams((1,2,100,0,'NONE','not compressed'))
        stream.writeframes(bytes(500))
    current = {'action':'final', 'audio_master':str(audio), 'shots':[
        dict(shot_id='s05',title='定义',start_sample=0,end_sample=100),
        dict(shot_id='s06',title='例子',start_sample=100,end_sample=250)]}
    assert ui._target(plan, current, '标签太小', lambda _: '2') == 's06'
    output = capsys.readouterr().out
    assert 's06' in output and '例子' in output and '1.0–2.5 秒' in output


def test_plain_new_project_loads_existing_markdown_without_generation(plan, tmp_path, monkeypatch):
    manifest = mount(plan, tmp_path, monkeypatch)
    state_path(plan).unlink()
    plan.source_bundle.creative_brief = {}
    source = tmp_path/'已有 讲稿.md'
    source.write_text('请保留这份讲稿。', encoding='utf-8')
    answers = iter([f'使用讲稿 "{source}"', '退出'])
    ui.run_console(manifest, 'first', read=lambda _:next(answers), open_file=lambda _:None,
                   run_part=lambda *_:pytest.fail('manual script still needs approval'))
    assert load_control(plan)['checkpoint'] == 'script'
    assert ui._read(plan,'narration.script')['full_narration'] == source.read_text(encoding='utf-8')


def test_wait_exit_and_reopen_never_start_production(plan, tmp_path, monkeypatch):
    from test_executor_review_flow import _install_executor_stubs
    _install_executor_stubs(monkeypatch)
    manifest = mount(plan, tmp_path, monkeypatch)
    for key in ('research.summary','formula.catalog','glossary'):
        write(plan, key, {'summary':'可复查的事实。'})
    advance(plan, 'one', str(manifest))
    before = state_path(plan).read_bytes()
    opened = []
    for _ in range(2):
        ui.run_console(manifest, 'one', read=lambda _: '退出', open_file=opened.append,
                       run_part=lambda *args: pytest.fail('waiting/exit must not execute'))
    assert state_path(plan).read_bytes() == before
    assert len(opened) == 2
    assert '<article' in Path(opened[0]).read_text(encoding='utf-8')


def test_continue_stops_after_exactly_one_part_and_next_input_can_exit(plan, tmp_path, monkeypatch):
    from test_executor_review_flow import _install_executor_stubs
    _install_executor_stubs(monkeypatch)
    manifest = mount(plan, tmp_path, monkeypatch)
    for key in ('research.summary','formula.catalog','glossary'):
        write(plan, key, {'summary':'已有事实。'})
    calls = []
    answers = iter(['继续','退出'])
    def run(p, path, session, command):
        calls.append(command)
        advance(p, session, str(path))
    ui.run_console(manifest, 'one', read=lambda _: next(answers), open_file=lambda _:None, run_part=run)
    assert calls == ['run-to-review']
    assert load_control(plan)['checkpoint'] == 'script'
    assert not load_control(plan)['approvals']


def test_natural_feedback_targets_one_segment_and_preserves_upstream_approvals(plan, tmp_path, monkeypatch):
    manifest = mount(plan, tmp_path, monkeypatch)
    state = load_control(plan)
    state.update(status='waiting_for_human', checkpoint='batch', action='batch', next_action='batch',
                 targets=['s1','s2'], binding='fixture',
                 approvals=[{'checkpoint':'facts','binding':'facts'}, {'checkpoint':'script','binding':'script'},
                            {'checkpoint':'audio','binding':'audio'}, {'checkpoint':'storyboard','binding':'visual'}])
    from production_fixtures import freeze_control
    freeze_control(plan,state)
    plan.production_context=None
    answers = iter(['修改 第二段标签太小，其余保留','退出'])
    calls = []
    ui.run_console(manifest,'one',read=lambda _:next(answers),open_file=lambda _:None,
                   run_part=lambda *args:calls.append(args[-1]))
    result = load_control(plan)
    assert calls == ['run-to-review']
    assert result['action'] == 'repair' and result['targets'] == ['s2']
    assert len(result['approvals']) == 4
    feedback = json.loads(Path(result['feedback'][0]['path']).read_text(encoding='utf-8'))
    assert feedback['reason'] == '第二段标签太小，其余保留'


def test_ambiguous_multi_segment_feedback_does_not_start_rework(plan, tmp_path, monkeypatch):
    manifest = mount(plan, tmp_path, monkeypatch)
    state = load_control(plan)
    state.update(status='waiting_for_human',checkpoint='batch',action='batch',next_action='batch',targets=['s1','s2'])
    _write_json(state_path(plan),state)
    answers = iter(['修改 标签太小','退出'])
    ui.run_console(manifest,'one',read=lambda _:next(answers),open_file=lambda _:None,
                   run_part=lambda *args:pytest.fail('ambiguous scope must not execute'))
    assert not load_control(plan)['feedback']


def test_real_tts_boundaries_map_pronunciation_and_punctuation_without_guessing(tmp_path):
    path = tmp_path/'voice.wav'
    path.with_suffix('.receipt.json').write_text(json.dumps({'inputs':{'pronunciations':{'TopNN':'拓扑网络'}}}),encoding='utf-8')
    span = {'audio_path':str(path),'narration':'TopNN，补充信息。','sample_rate':100,
            'chunks':[{'text':'拓扑网络,','start_sample':0,'end_sample':125},
                      {'text':'补充信息。','start_sample':125,'end_sample':450}]}
    marks = ui._measured_spans(span)
    assert [(s['text'],s['start_seconds'],s['end_seconds']) for s in marks] == [
        ('TopNN，',0,1.25), ('补充信息。',1.25,4.5)]
    span['chunks'][0]['text'] = '不同的文字'
    assert ui._measured_spans(span) == []


def test_missing_or_changed_audio_never_acquires_approval(plan,tmp_path,monkeypatch):
    from manimind.audio_timeline import timeline_path
    from test_executor_review_flow import _install_executor_stubs
    from manimind.production_control import decide
    _install_executor_stubs(monkeypatch)
    advance(plan,'one','fixture');decide(plan,'one',decision='approve')
    advance(plan,'one','fixture')
    state=load_control(plan);before=timeline_path(plan).read_bytes()
    assert ui._confirm_audio(plan,state['binding'])==state['binding']
    assert timeline_path(plan).read_bytes()==before
    assert not any(a['checkpoint']=='audio' for a in load_control(plan)['approvals'])
    Path(state['audio_master']).write_bytes(b'corrupt audio')
    with pytest.raises(ValueError,match='waveform_changed'):
        ui._confirm_audio(plan,state['binding'])


@pytest.mark.parametrize('written,spoken',[('1.5。','15。'),('-1。','1。')])
def test_punctuation_matching_cannot_change_numbers_or_signs(tmp_path,written,spoken):
    span = {'audio_path':str(tmp_path/'voice.wav'),'narration':written,'sample_rate':100,
            'chunks':[{'text':spoken,'start_sample':0,'end_sample':100}]}
    assert ui._measured_spans(span) == []


def test_review_reader_escapes_source_html_and_has_no_remote_resources(plan):
    write(plan,'research.summary',{'summary':'<script>bad()</script>'})
    path = ui.review_page(plan,{'action':'facts','checkpoint':'facts','targets':[]})
    text = path.read_text(encoding='utf-8')
    assert '&lt;script&gt;' in text and '<script>' not in text
    assert 'https://' not in text and 'http://' not in text


def test_unavailable_audio_actions_cannot_jump_a_new_project_past_research(plan):
    from manimind.production_control import decide
    state_path(plan).unlink()
    with pytest.raises(ValueError,match='checkpoint_not_available'):
        decide(plan,'one',decision='return',checkpoint='audio',timing_only=True,reason='修正时间')
    assert not state_path(plan).exists()
    assert not list(Path(plan.runtime_layout.session_context_root).rglob('feedback-*.json'))


def test_truncated_work_can_resume_without_editing_or_clearing_state(plan,tmp_path,monkeypatch):
    from manimind.production_control import work_list
    manifest=mount(plan,tmp_path,monkeypatch)
    state=load_control(plan)
    failure=tmp_path/'failure.json'
    _write_json(failure,{'work':work_list(plan)})
    state.update(status='blocked',error='LLMRequestError:output_truncated',error_ref=str(failure))
    _write_json(state_path(plan),state)
    before=state_path(plan).read_bytes()
    answers=iter(['继续','退出'])
    calls=[]
    ui.run_console(manifest,'one',read=lambda _:next(answers),open_file=lambda _:None,
                   run_part=lambda *args:calls.append(args))
    assert len(calls)==1 and calls[0][-1]=='run-to-review'
    assert state_path(plan).read_bytes()==before


def test_blocked_script_reader_shows_matching_draft_and_language_feedback(plan,tmp_path,monkeypatch):
    from production_fixtures import coordinator_reply,audit_reply
    from manimind.production_quality import script_content
    manifest=mount(plan,tmp_path,monkeypatch)
    draft=coordinator_reply({'script_outline':[{'segment_id':s.id,'narration':s.narration,'formulas':s.formulas}
                                              for s in plan.segments]}, {})
    from manimind.contract_store import normalize_storyboard_outline as _normalize_storyboard_outline
    draft['script_outline']=_normalize_storyboard_outline(plan,draft['script_outline'])
    audit=audit_reply(script_content(draft['script_outline'],draft['narrative_contract']))
    audit['evidence_checks'][3].update(status='block',evidence='不能把制作指令读进旁白。')
    folder=Path(plan.runtime_layout.session_context_root)/'one/script-preparation'
    _write_json(folder/'candidate.json',{'recipe':'script-repair','response':draft})
    _write_json(folder/'audit.json',{'recipe':'script-preflight','response':audit})
    state=load_control(plan)
    state.update(status='blocked',action='script',checkpoint='facts',session_id='one',error='ValueError:mathematical_audit')
    _write_json(state_path(plan),state)
    opened=[]
    ui.run_console(manifest,'one',read=lambda _:'退出',open_file=opened.append,
                   run_part=lambda *args:pytest.fail('reading feedback must not execute'))
    assert len(opened)==1
    text=Path(opened[0]).read_text(encoding='utf-8')
    assert '不能把制作指令读进旁白' in text and plan.segments[0].narration in text
    assert '尚未通过完整审核' in text
    assert not load_control(plan)['approvals']


def test_editor_reader_matches_final_audit_after_restoring_tex_spacing(plan,tmp_path):
    import copy
    from production_fixtures import coordinator_reply,audit_reply
    from manimind.contract_store import normalize_storyboard_outline as _normalize_storyboard_outline
    from manimind.production_quality import script_content
    plan.segments[0].formulas=[r'x+y']
    baseline=coordinator_reply({'script_outline':[{'segment_id':s.id,'narration':s.narration,'formulas':s.formulas}
                                                  for s in plan.segments]}, {})
    baseline['script_outline']=_normalize_storyboard_outline(plan,baseline['script_outline'])
    editor=copy.deepcopy(baseline)
    editor['script_outline'][0]['formulas']=[r'x\;+\ y']
    audit=audit_reply(script_content(baseline['script_outline'],baseline['narrative_contract']))
    folder=Path(plan.runtime_layout.session_context_root)/'one/script-preparation'
    for name,recipe,payload in [('01','script-repair',baseline),('02','humanizer-editorial',editor),('03','script-preflight',audit)]:
        _write_json(folder/(name+'.json'),{'recipe':recipe,'response':payload})
    restored,matched=ui._pending_script(plan,{'session_id':'one'})
    assert restored['script_outline'][0]['formulas']==[r'x+y']
    assert matched['candidate_sha256']==audit['candidate_sha256']


def test_script_reader_separates_current_request_failure_from_old_visual_feedback(plan):
    from production_fixtures import coordinator_reply,audit_reply
    from manimind.contract_store import normalize_storyboard_outline as _normalize_storyboard_outline
    from manimind.production_quality import script_content
    draft=coordinator_reply({'script_outline':[{'segment_id':s.id,'narration':s.narration,'formulas':s.formulas}
                                              for s in plan.segments]}, {})
    draft['script_outline']=_normalize_storyboard_outline(plan,draft['script_outline'])
    audit=audit_reply(script_content(draft['script_outline'],draft['narrative_contract']))
    audit['summary']='旧审核的长篇诊断，只应保留在详情中。'
    next(c for c in audit['evidence_checks'] if c['name']=='visual_load').update(
        status='block',evidence='旧契约错误要求正文阶段补齐正式分镜。')
    session=Path(plan.runtime_layout.session_context_root)/'one'
    _write_json(session/'script-preparation/draft.json',{'recipe':'script-repair','response':draft})
    _write_json(session/'script-preparation/audit.json',{'recipe':'script-preflight','response':audit})
    failure=session/'failures/request.json'
    _write_json(failure,{'detail':'request_resource_limit'})
    state=load_control(plan)
    state.update(status='blocked',action='script',session_id='one',
                 error='RequestBlocked:request_resource_limit',error_ref=str(failure))
    _write_json(state_path(plan),state)
    before=state_path(plan).read_bytes()
    page=ui.review_page(plan,state).read_text(encoding='utf-8')
    main,_,details=page.partition('<details>')
    assert '输入容量超限' in main and '分镜将在正文确认、配音锁定后制作' in main
    assert draft['full_narration'] in main and page.count(draft['full_narration'])==1
    assert audit['summary'] not in main and audit['summary'] in details
    assert '旧契约错误要求正文阶段补齐正式分镜' in details
    assert 'request_resource_limit' in details and state_path(plan).read_bytes()==before


def test_editor_reader_does_not_hide_real_math_change_behind_an_older_draft(plan,tmp_path):
    import copy
    from production_fixtures import coordinator_reply
    from manimind.contract_store import normalize_storyboard_outline as _normalize_storyboard_outline
    plan.segments[0].formulas=['x^2']
    baseline=coordinator_reply({'script_outline':[{'segment_id':s.id,'narration':s.narration,'formulas':s.formulas}
                                                  for s in plan.segments]}, {})
    baseline['script_outline']=_normalize_storyboard_outline(plan,baseline['script_outline'])
    editor=copy.deepcopy(baseline);editor['script_outline'][0]['formulas']=['x^3']
    folder=Path(plan.runtime_layout.session_context_root)/'one/script-preparation'
    _write_json(folder/'01.json',{'recipe':'script-repair','response':baseline})
    _write_json(folder/'02.json',{'recipe':'humanizer-editorial','response':editor})
    # Explicitly make the baseline older; rapid writes can share a Windows mtime.
    import os
    os.utime(folder/'01.json',(1,1))
    candidate,diagnostic=ui._pending_script(plan,{'session_id':'one'})
    assert candidate['script_outline'][0]['formulas']==['x^3']
    assert '本地公式保护' in diagnostic['summary']
    assert diagnostic['evidence_checks'][0]['status']=='block'


@pytest.mark.parametrize('historical',[False,True])
def test_blocked_audio_reader_needs_no_timeline_and_preserves_approvals(plan,tmp_path,monkeypatch,historical,capsys):
    manifest=mount(plan,tmp_path,monkeypatch)
    log=Path(plan.runtime_layout.output_dir)/'audio/pocket-tts/test.generation.log'
    log.parent.mkdir(parents=True,exist_ok=True)
    row={'chunk':1,'text':'画出来是一条一维曲线。','seed':1729,
         'quality':{'status':'block','issues':['adjacent_loudness_drift'],
                    'previous_delivery_check':{'loudness_db':8.7}}}
    log.write_text(json.dumps(row,ensure_ascii=False),encoding='utf-8')
    failure=tmp_path/'failure.json'
    diagnostic={'chunk_index':1,'text':row['text'],'issues':row['quality']['issues'],
                'quality':row['quality'],'segment_id':'s1','log_path':str(log)}
    _write_json(failure,{'detail':'pocket_tts_failed:RuntimeError',
                         **({} if historical else {'audio_diagnostic':diagnostic})})
    state=load_control(plan)
    state.update(status='blocked',action='audio',checkpoint='script',session_id='one',
                 approvals=[{'checkpoint':'facts','binding':'facts'},{'checkpoint':'script','binding':'script'}],
                 error='RuntimeError:pocket_tts_failed',error_ref=str(failure))
    _write_json(state_path(plan),state)
    before=state_path(plan).read_bytes()
    opened=[]
    ui.run_console(manifest,'one',read=lambda _:'退出',open_file=opened.append,
                   run_part=lambda *args:pytest.fail('viewing failure cannot run TTS'))
    assert len(opened)==1
    page=Path(opened[0]).read_text(encoding='utf-8')
    assert row['text'] in page and '响度差超过6 dB' in page and '8.70 dB' in page
    assert '配音未完成，不能批准' in page and '第2个配音块' in page
    assert state_path(plan).read_bytes()==before
    assert '目标句：'+row['text'] in capsys.readouterr().out


def test_audio_failure_reader_does_not_trust_changed_log(plan,tmp_path):
    import hashlib
    log=tmp_path/'generation.log';log.write_bytes(b'original')
    failure=tmp_path/'failure.json'
    _write_json(failure,{'audio_diagnostic':{'text':'旧测量。','issues':['adjacent_pitch_drift'],
        'log_path':str(log),'log_sha256':hashlib.sha256(log.read_bytes()).hexdigest()}})
    log.write_bytes(b'changed')
    diagnostic=ui._audio_diagnostic(plan,{'error_ref':str(failure)})
    assert '已缺失或改变' in diagnostic['detail'] and 'text' not in diagnostic


@pytest.fixture
def legacy_audio_review(plan,tmp_path,monkeypatch):
    from test_executor_review_flow import _install_executor_stubs
    from production_fixtures import freeze_control
    from manimind import production_control as control
    _install_executor_stubs(monkeypatch)
    manifest=mount(plan,tmp_path,monkeypatch)
    control.advance(plan,'one',str(manifest))
    control.decide(plan,'one',decision='approve')
    control.advance(plan,'one',str(manifest))
    state=control.load_control(plan)
    audio=Path(state['audio_master'])
    state['binding']='legacy-unverifiable-binding'
    freeze_control(plan,state)
    assert state['binding']!=control.checkpoint_binding(plan,'audio')
    return manifest,audio


@pytest.mark.parametrize('change', ['rules', 'missing_timeline', 'changed_timeline', 'invalid_timeline',
                                  'missing_audio', 'invalid_reading'])
def test_stale_audio_can_reopen_and_reject_continue_without_rebinding(
        plan, tmp_path, monkeypatch, legacy_audio_review, capsys, change):
    from manimind.audio_timeline import timeline_path
    manifest, audio = legacy_audio_review
    if change == 'missing_timeline':
        timeline_path(plan).unlink()
    elif change == 'changed_timeline':
        timeline = json.loads(timeline_path(plan).read_text(encoding='utf-8'))
        timeline['segments']['s1']['duration_seconds'] = 3
        _write_json(timeline_path(plan), timeline)
    elif change == 'invalid_timeline':
        timeline_path(plan).write_text('{', encoding='utf-8')
    elif change == 'missing_audio':
        audio.unlink()
    elif change == 'invalid_reading':
        (Path(plan.runtime_layout.project_context_dir)/'spoken-narration.json').write_text('{', encoding='utf-8')
    before = state_path(plan).read_bytes()
    wave_before = audio.read_bytes() if audio.exists() else None
    timeline_before = timeline_path(plan).read_bytes() if timeline_path(plan).exists() else None
    opened = []
    for _ in range(2):
        answers = iter(['继续', '修改 第1段 时间：0-2.5', '退出'])
        ui.run_console(manifest, 'reopened', read=lambda _:next(answers), open_file=opened.append,
                       run_part=lambda *args:pytest.fail('stale review must not execute'))
    assert len(opened) == 2
    page = Path(opened[0]).read_text(encoding='utf-8')
    assert '音频审核依据已失效，不能批准' in page
    assert '历史Pocket失败' not in page and '输入“继续”即确认' not in page
    if wave_before:
        assert audio.read_bytes() == wave_before and audio.resolve().as_uri() in page
    assert state_path(plan).read_bytes() == before
    assert (timeline_path(plan).read_bytes() if timeline_path(plan).exists() else None) == timeline_before
    output = capsys.readouterr().out
    assert '旧音频不能批准或继续制作' in output and '不能只修改时间范围' in output


@pytest.mark.parametrize('feedback,target', [('第1段公式重复，请整句读清楚', 's1'),
                                          ('全片配音的公式重复，讲解太赶，请按整稿重录', None)])
def test_stale_audio_accepts_return_and_preserves_script_and_wave(
        plan, legacy_audio_review, feedback, target):
    manifest, audio = legacy_audio_review
    before = load_control(plan)
    wave_before = audio.read_bytes()
    calls = []
    answers = iter(['修改 ' + feedback, '退出'])
    ui.run_console(manifest, 'reopened', read=lambda _:next(answers), open_file=lambda _:None,
                   run_part=lambda *args:calls.append(args[-1]))
    result = load_control(plan)
    assert calls == ['run-to-review']
    assert result['status'] == 'ready' and result['action'] == 'audio' and result['redo_audio']
    assert result['targets'] == []  # Audio feedback always schedules the complete take.
    assert result['approvals'] == before['approvals']
    assert result['binding'] == before['binding']  # return does not migrate the old receipt
    assert audio.read_bytes() == wave_before
    record = json.loads(Path(result['feedback'][-1]['path']).read_text(encoding='utf-8'))
    assert record['checkpoint'] == 'audio' and record['reason'] == feedback and record['segment_id'] == target


@pytest.mark.parametrize('initialized', [False, True])
def test_new_project_console_collects_the_goal_without_starting_production(plan, tmp_path, monkeypatch, initialized):
    from manimind import workflow
    from manimind.bootstrap import build_runtime_layout
    from manimind.production_control import ensure_control
    state_path(plan).unlink()
    if initialized:
        ensure_control(plan)
    before = ui.status(plan)['checkpoint_id']
    manifest = tmp_path / 'new-project.json'
    manifest.write_text(json.dumps(plan.to_dict(), ensure_ascii=False), encoding='utf-8')
    monkeypatch.setattr(workflow, 'build_runtime_layout', lambda project: build_runtime_layout(project, root=tmp_path))
    answers = iter(['为什么要观察多个尺度？', '理解环的出现与消失。', '退出'])
    ui.run_console(manifest, 'new-project', read=lambda _: next(answers), open_file=lambda _: None,
                   run_part=lambda *_: pytest.fail('filling a brief must not start production'))
    brief = json.loads(manifest.read_text(encoding='utf-8'))['source_bundle']['creative_brief']
    assert brief == {'central_question': '为什么要观察多个尺度？', 'communication_goal': '理解环的出现与消失。'}
    from manimind.production_graph import database_path
    assert database_path(plan).exists() == initialized
    if not initialized:
        assert not state_path(plan).exists()
    assert ui.status(plan)['checkpoint_id'] == before


@pytest.mark.parametrize('answers', [['退出'], ['问题', '退出'], ['问题', ' ']])
def test_new_project_console_can_exit_without_saving_or_running(plan, tmp_path, monkeypatch, answers):
    from manimind import workflow
    from manimind.bootstrap import build_runtime_layout
    state_path(plan).unlink()
    manifest = tmp_path / 'new-project.json'
    manifest.write_text(json.dumps(plan.to_dict(), ensure_ascii=False), encoding='utf-8')
    before = manifest.read_bytes()
    monkeypatch.setattr(workflow, 'build_runtime_layout', lambda project: build_runtime_layout(project, root=tmp_path))
    responses = iter(answers)
    ui.run_console(manifest, 'new-project', read=lambda _: next(responses), open_file=lambda _: None,
                   run_part=lambda *_: pytest.fail('cancelled brief must not run'))
    assert manifest.read_bytes() == before and not state_path(plan).exists()


def test_blocked_console_summarizes_once_and_reader_keeps_diagnostics(plan,tmp_path,monkeypatch,capsys):
    from manimind.failure import failure_summary
    manifest=mount(plan,tmp_path,monkeypatch)
    detail='swiss_segment_coverage_mismatch:'+json.dumps({
        'missing_segment_ids':['visual-2'],'unexpected_segment_ids':['source-block-timeout-budget'],
        'required':'逐字使用制作镜头编号 <script>'},ensure_ascii=False)
    failure=tmp_path/'failure.json'
    _write_json(failure,{'detail':detail})
    current={'status':'blocked','action':'storyboard','checkpoint':'audio',
             'error':'ValueError:swiss_segment_coverage_mismatch','error_message':detail,
             'error_ref':str(failure),'failure':failure_summary(ValueError(detail)),
             'available_actions':['continue']}
    assert current['failure']['category']=='schema_validation_failed'
    monkeypatch.setattr(ui,'status',lambda _:current)
    before=state_path(plan).read_bytes()
    answers=iter(['','退出'])
    ui.run_console(manifest,'one',read=lambda _:next(answers),open_file=lambda _:None,
                   run_part=lambda *_:pytest.fail('viewing diagnostics must not execute production'))
    output=capsys.readouterr().out
    assert output.count('已暂停') == 1 and '诊断' in output
    assert 'schema_validation_failed' not in output and 'missing_segment_ids' not in output
    page=ui.review_page(plan,current).read_text(encoding='utf-8')
    assert '具体错误与完整诊断' in page and 'visual-2' in page and 'source-block' in page
    assert '&lt;script&gt;' in page and '<script>' not in page
    assert failure.resolve().as_uri() in page
    assert state_path(plan).read_bytes()==before


def test_audio_checkpoint_hints_match_next_stage_and_do_not_repeat_on_empty_input(plan,tmp_path,monkeypatch,capsys):
    from test_executor_review_flow import _install_executor_stubs
    from manimind.production_control import decide
    _install_executor_stubs(monkeypatch)
    manifest=mount(plan,tmp_path,monkeypatch)
    advance(plan,'one',str(manifest))
    decide(plan,'one',decision='approve')
    current=advance(plan,'one',str(manifest))
    assert current['checkpoint']=='audio'
    audio=Path(current['audio_master'])
    before=state_path(plan).read_bytes(),audio.read_bytes()
    capsys.readouterr()
    answers=iter(['','','退出'])
    opened=[]
    ui.run_console(manifest,'one',read=lambda _:next(answers),open_file=opened.append,
        run_part=lambda *args:pytest.fail('empty input must not approve or restart audio'))
    output=capsys.readouterr().out
    assert output.count('输入“继续”确认后进入分镜制作。')==1
    assert '可亲自修改讲稿：' not in output
    assert output.count('只更新时间，保留录音。')==1
    assert '讲稿确认后输入“继续”开始配音。' not in output
    assert '已有录音保留，但后续需要重新配音' not in output
    assert '执行程序已停止' not in output
    assert len(opened)==1
    assert (state_path(plan).read_bytes(),audio.read_bytes())==before


def test_editable_manuscript_survives_reopen_without_overwriting_changes(plan,tmp_path,monkeypatch):
    from test_executor_review_flow import _install_executor_stubs
    _install_executor_stubs(monkeypatch)
    manifest=mount(plan,tmp_path,monkeypatch)
    current=advance(plan,'one',str(manifest))
    path,base=ui._editable_script(plan,current)
    text=path.read_text(encoding='utf-8')+'\n\n这是我亲自改写的正文。'
    path.write_text(text,encoding='utf-8')
    before=state_path(plan).read_bytes()
    opened=[]
    answers=iter(['编辑讲稿','','退出'])
    ui.run_console(manifest,'one',read=lambda _:next(answers),open_file=opened.append,
        run_part=lambda *args:pytest.fail('unsubmitted edits must not approve or run'))
    assert str(path) in opened
    assert path.read_text(encoding='utf-8')==text
    assert state_path(plan).read_bytes()==before
    assert ui._editable_script(plan,current)==(path,base)


def test_saved_draft_opens_during_interrupted_run_without_importing_or_approving(plan,tmp_path,monkeypatch,capsys):
    from test_executor_review_flow import _install_executor_stubs
    from manimind import production_control as control
    from manimind.production_graph import update
    _install_executor_stubs(monkeypatch)
    manifest=mount(plan,tmp_path,monkeypatch)
    current=advance(plan,'one',str(manifest))
    draft={**control._read(plan,'narration.script'),'full_narration':'已保存的未审草稿。'}
    monkeypatch.setattr(control,'pending_script',lambda *_:(draft,{}))
    state=control.load_control(plan)
    state.update(status='running',action='script',active_work=None)
    with control.project_lock(plan):update(plan,state)
    before=state_path(plan).read_bytes()
    assert 'import_script' not in control.status(plan)['available_actions']
    answers=iter(['编辑讲稿','退出'])
    opened=[]
    ui.run_console(manifest,'one',read=lambda _:next(answers),open_file=opened.append,
        run_part=lambda *_:pytest.fail('opening a draft must not resume production'))
    assert len(opened)==1 and Path(opened[0]).read_text(encoding='utf-8')=='已保存的未审草稿。'
    assert '已请求编辑器打开：' in capsys.readouterr().out
    assert state_path(plan).read_bytes()==before
    assert 'import_script' not in control.status(plan)['available_actions']


def test_windows_edit_verb_falls_back_to_notepad_without_rewriting_manuscript(plan,tmp_path,monkeypatch):
    from types import SimpleNamespace
    import subprocess
    from test_executor_review_flow import _install_executor_stubs
    _install_executor_stubs(monkeypatch)
    manifest=mount(plan,tmp_path,monkeypatch)
    current=advance(plan,'one',str(manifest))
    path,_=ui._editable_script(plan,current)
    before=path.read_bytes(),state_path(plan).read_bytes()
    edits=[];launched=[]
    def shell_open(path,operation='open'):
        if operation=='edit':
            edits.append(path)
            raise OSError('No Markdown edit association')
    monkeypatch.setattr(ui,'os',SimpleNamespace(name='nt',startfile=shell_open))
    monkeypatch.setattr(subprocess,'Popen',lambda command:launched.append(command))
    answers=iter(['编辑讲稿','退出'])
    ui.run_console(manifest,'one',read=lambda _:next(answers),
        run_part=lambda *_:pytest.fail('editing must not approve or run'))
    assert edits==[str(path.resolve())]
    assert launched==[['notepad.exe',str(path.resolve())]]
    assert (path.read_bytes(),state_path(plan).read_bytes())==before


@pytest.mark.parametrize('entry', ['导入讲稿', '继续'])
@pytest.mark.parametrize('blocked', [False, True])
def test_console_adopts_human_edit_without_any_model_review(plan,tmp_path,monkeypatch,entry,blocked):
    from test_executor_review_flow import _install_executor_stubs
    from manimind import role_executor, production_control as control
    from production_fixtures import freeze_control
    _install_executor_stubs(monkeypatch)
    manifest=mount(plan,tmp_path,monkeypatch)
    current=advance(plan,'one',str(manifest))
    if blocked:
        state=load_control(plan)
        state.update(status='blocked',action='script',error='ValueError:focus_coverage_invalid')
        freeze_control(plan,state)
        current=control.status(plan)
    path,_=ui._editable_script(plan,current)
    text=path.read_text(encoding='utf-8')+'\r\n\r\n这是由我亲自编辑的一段，设 𝑥=2。'
    path.write_bytes(text.encode('utf-8'))
    submitted=path.read_bytes().decode('utf-8')
    calls=[]
    answers=iter([entry,'退出'])
    monkeypatch.setattr(role_executor,'load_llm_runtime_config',lambda:pytest.fail('human text must not load a model'))
    monkeypatch.setattr(role_executor,'call_json_role',lambda **_:pytest.fail('human text must not be audited or edited'))
    def run(p,manifest,session,command):
        calls.append(command)
        advance(p,session,str(manifest))
    ui.run_console(manifest,'one',read=lambda _:next(answers),open_file=lambda _:None,run_part=run)
    assert calls==['run-to-review']
    assert load_control(plan)['checkpoint']=='script' and not load_control(plan)['approvals']
    assert ui._read(plan,'narration.script')['full_narration']==submitted
    assert len(ui._read(plan,'narration.script')['script_outline'])==3
    assert path.read_bytes()==text.encode('utf-8')
    assert ui._read(plan,'narration.script')['production_quality']['human_authority']['decision']=='use_exact_text'


@pytest.mark.parametrize('action',['storyboard','final'])
@pytest.mark.parametrize('rerecord',[False,True])
def test_correspondence_failure_shows_audio_and_only_explicit_return_restarts_recording(
        plan,tmp_path,monkeypatch,capsys,action,rerecord):
    from test_executor_review_flow import _install_executor_stubs
    from manimind.production_control import decide
    from production_fixtures import freeze_control
    _install_executor_stubs(monkeypatch)
    manifest=mount(plan,tmp_path,monkeypatch)
    advance(plan,'one','fixture');decide(plan,'one',decision='approve')
    advance(plan,'one','fixture')
    decide(plan,'one',decision='approve',listening_checks={'whole_recording':True})
    state=load_control(plan)
    diagnostic={'shot_id':'shot-05','start_sample':0,'end_sample':100,
                'unmatched_spoken_text':'待核对的尾段<script>','detail':'缺少正文与录音对应证据。'}
    failure=tmp_path/'correspondence.json'
    _write_json(failure,{'audio_diagnostic':diagnostic})
    state.update(status='blocked',action=action,error='ValueError:shot_audio_text_correspondence_required',
                 error_ref=str(failure),session_id='one')
    freeze_control(plan,state);plan.production_context=None
    audio=Path(state['audio_master'])
    script=ui._read(plan,'narration.script')
    before=audio.read_bytes(),state_path(plan).read_bytes()
    answers=iter(['重做整稿配音','退出'] if rerecord else ['退出'])
    calls,opened=[],[]
    ui.run_console(manifest,'one',read=lambda _:next(answers),open_file=opened.append,
                   run_part=lambda *args:calls.append(args[-1]))
    page=Path(opened[0]).read_text(encoding='utf-8')
    assert 'shot-05' in page and '待核对的尾段&lt;script&gt;' in page
    assert 'ASR缺口不等于已确认漏读' in page and '#t=0.000,' in page
    assert '重做整稿配音' in page and '输入“继续”，或直接写修改意见' not in page
    assert '疑点镜头：shot-05' in capsys.readouterr().out
    assert audio.read_bytes()==before[0] and ui._read(plan,'narration.script')==script
    if rerecord:
        assert calls==['run-to-review']
        result=load_control(plan)
        assert result['action']=='audio' and result['redo_audio'] and result['targets']==[]
        assert {a['checkpoint'] for a in result['approvals']}=={'script'}
        feedback=json.loads(Path(result['feedback'][-1]['path']).read_text(encoding='utf-8'))
        assert feedback['checkpoint']=='audio' and feedback['reason']=='重做整稿配音'
    else:
        assert not calls and state_path(plan).read_bytes()==before[1]
