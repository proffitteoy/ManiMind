import asyncio
import importlib.util
import json
from pathlib import Path
import sys

import pytest

if importlib.util.find_spec('textual') is None:
    cached=Path(__file__).resolve().parents[1]/'runtime/cache/console-deps'
    if cached.exists():sys.path.insert(0,str(cached))
pytest.importorskip('textual')

from test_execution_control import plan
from manimind.console import ProductionConsole
from test_narrative_first import narrative_plan


async def settle_until(pilot, predicate):
    """Wait for the UI message, rather than assuming a single pause delivered it."""
    for _ in range(20):
        await pilot.pause()
        if predicate():
            return
    raise AssertionError('Textual interaction did not settle')


async def settle(pilot):
    """Wait for the requested background observation, not a fixed wall delay."""
    app = pilot.app
    for _ in range(4):
        await pilot.pause()
        workers = [worker.wait() for worker in app.workers if worker.group == 'observations']
        if workers:
            await asyncio.wait_for(asyncio.gather(*workers), timeout=15)
        await pilot.pause()
        if not app.query('#summary') or (app._view_key and app._view_key[:4] == (
                app.view_stage, app.selected_object, app.query_one('#view-tabs').active, app.history_all)):
            return
        app.refresh_state()


def test_slow_first_observation_leaves_keyboard_responsive(plan, tmp_path, monkeypatch):
    import threading
    monkeypatch.setattr('manimind.console.load_project_plan', lambda _:plan)
    app = ProductionConsole(tmp_path/'manifest.json', 'slow-reader')
    entered, release = threading.Event(), threading.Event()
    original = app._observer.observe
    def slow(*args):
        entered.set()
        assert release.wait(5)
        return original(*args)
    monkeypatch.setattr(app._observer, 'observe', slow)
    async def exercise():
        async with app.run_test(size=(80, 30)) as pilot:
            try:
                assert await asyncio.to_thread(entered.wait, 2)
                for name in ('brief-pane', 'narrative-route', 'listening-checks', 'advanced', 'stop', 'import-script'):
                    assert not app.query_one('#'+name).display
                await asyncio.wait_for(pilot.press('f8'), timeout=1)
                assert app.theme == 'textual-light'
                assert '正在读取' in str(app.query_one('#summary').render())
            finally:
                release.set()
            await settle(pilot)
    asyncio.run(exercise())


def test_panel_requires_a_route_and_approves_the_selected_one(narrative_plan, tmp_path, monkeypatch):
    from textual.widgets import Button, Select
    from manimind.production_control import advance, load_control
    from manimind.context_assembly import approved_narrative
    plan, _, _ = narrative_plan
    advance(plan, 'new-panel', 'fixture')
    manifest = tmp_path / 'manifest.json'
    manifest.write_text(json.dumps(plan.to_dict(), ensure_ascii=False), encoding='utf-8')
    monkeypatch.setattr('manimind.console.load_project_plan', lambda _: plan)
    app = ProductionConsole(manifest, 'new-panel')
    app.plan = plan
    commands = []
    monkeypatch.setattr(app, 'execute_child', lambda command: commands.append(command))
    async def exercise():
        async with app.run_test(size=(160,70)) as pilot:
            await settle(pilot)
            # The test validates approval, not the button's cosmetic click debounce.
            app.query_one('#continue',Button).active_effect_duration=0
            chooser = app.query_one('#narrative-route', Select)
            assert chooser.display and chooser.value is Select.NULL
            await pilot.click('#continue'); await settle(pilot)
            assert not commands and load_control(plan)['status'] == 'waiting_for_human'
            chooser.value = 'B'
            await settle(pilot); await pilot.click('#continue'); await settle(pilot)
            assert commands, (str(app.query_one('#error').render()), app.shown_state.get('status'),
                              app.view_stage, app.controller.model.active_stage,
                              app.query_one('#continue', Button).disabled)
            assert approved_narrative(plan)['route']['id'] == 'B'
            assert commands == ['run-to-review'] and load_control(plan)['action'] == 'script'
    asyncio.run(exercise())


def test_console_mounts_and_dispatches_explicit_continue_without_model_calls(plan,tmp_path,monkeypatch):
    manifest=tmp_path/'manifest.json'
    manifest.write_text(json.dumps({'project_id':plan.project_id,'title':plan.title,
        'source_bundle':plan.source_bundle.to_dict(),'segments':[s.to_dict() for s in plan.segments]}),encoding='utf-8')
    app=ProductionConsole(manifest,'console-test')
    app.plan=plan
    commands=[]
    monkeypatch.setattr(app,'execute_child',lambda command:commands.append(command))
    async def exercise():
        async with app.run_test(size=(160,65)) as pilot:
            await settle(pilot)
            assert app.query_one('#work').text
            assert not str(app.query_one('#impact').render())
            await pilot.click('#continue')
            await settle(pilot)
            assert commands==['run-to-review']
            stop = Path(plan.runtime_layout.project_context_dir)/'stop-requested'
            assert not app.query_one('#stop').display
            app.request_stop()
            assert not stop.exists()
            app.launching = True
            app.render_state()
            await settle(pilot)
            assert app.query_one('#stop').display
            await pilot.click('#stop')
            await settle(pilot)
            assert stop.exists()
            app.launching = False
    asyncio.run(exercise())


def test_listening_confirmations_reset_when_the_bound_audio_changes(plan,tmp_path):
    from textual.widgets import Checkbox
    from manimind.production_control import load_control,state_path
    from manimind.runtime_store import _write_json
    state=load_control(plan)
    state.update(status='waiting_for_human',checkpoint='audio',action='audio',next_action='storyboard',binding='wave-one')
    _write_json(state_path(plan),state)
    # Use the same real manifest path as the normal console startup.
    manifest=tmp_path/'manifest.json'
    manifest.write_text(json.dumps({'project_id':plan.project_id,'title':plan.title,
        'source_bundle':plan.source_bundle.to_dict(),'segments':[s.to_dict() for s in plan.segments]}),encoding='utf-8')
    app=ProductionConsole(manifest,'listening');app.plan=plan
    async def exercise():
        async with app.run_test(size=(160,70)) as pilot:
            await settle(pilot)
            assert app.query_one('#continue').disabled
            await pilot.press('f5')
            assert not str(app.query_one('#error').render())
            app.query_one('#listen-whole_recording',Checkbox).value=True
            await settle(pilot)
            assert not app.query_one('#continue').disabled
            state['binding']='wave-two';_write_json(state_path(plan),state)
            app.refresh_state();await settle(pilot)
            assert not app.query_one('#listen-whole_recording',Checkbox).value
    asyncio.run(exercise())


@pytest.mark.parametrize('width,height', [(60, 24), (80, 30), (120, 40)])
def test_workbench_layout_keeps_navigation_and_primary_action_accessible(plan, tmp_path, monkeypatch, width, height):
    from textual.widgets import Button, DataTable
    monkeypatch.setattr('manimind.console.load_project_plan', lambda _:plan)
    app = ProductionConsole(tmp_path/'manifest.json', 'layout')
    monkeypatch.setattr(app, 'execute_child', lambda _:pytest.fail('mounting must not start production'))
    async def exercise():
        async with app.run_test(size=(width, height)) as pilot:
            await settle(pilot)
            assert app.query_one('#stage-nav').display == (width >= 120)
            assert app.query_one('#stage').display == (width < 120)
            assert len(app.query_one('#objects', DataTable).columns) == (2 if width < 80 else 5)
            button = app.query_one('#continue', Button)
            assert button.region.y >= 0 and button.region.bottom <= height-1
            assert app.query_one('#work').text
            app.controller.running = True
            app.controller.run_id = 'layout-run'
            journal = app.controller.root/'progress-events.jsonl'
            journal.write_text(''.join(json.dumps({
                'kind':'task', 'task':'explore.references', 'label':'读取资料',
                'run_id':'layout-run', 'execution_id':f'layout-{index}', 'object_id':f'chunk-{index}',
                'object_label':f'资料 {index}', 'part':'facts', 'state':'started',
            })+'\n' for index in range(3)), encoding='utf-8')
            app.refresh_state()
            await settle(pilot)
            await settle_until(pilot, lambda: app.query_one('#objects', DataTable).row_count == 3)
            if width < 80:
                assert not app.query_one('#view-tabs').display
                await pilot.press('f6')
                await settle(pilot)
                assert app.query_one('#view-tabs').display and not app.query_one('#objects').display
                await pilot.press('f6')
                await settle(pilot)
                assert app.query_one('#objects').display
            (tmp_path/f'workbench-{width}.svg').write_text(app.export_screenshot(), encoding='utf-8')
            app.controller.running = False
    asyncio.run(exercise())


def test_background_updates_preserve_browsed_stage_and_chinese_multiline_feedback(plan, tmp_path, monkeypatch):
    from textual.widgets import Collapsible, TextArea, Select
    monkeypatch.setattr('manimind.console.load_project_plan', lambda _:plan)
    app = ProductionConsole(tmp_path/'manifest.json', 'history')
    commands = []
    monkeypatch.setattr(app, 'execute_child', lambda command:commands.append(command))
    async def exercise():
        async with app.run_test(size=(80, 38)) as pilot:
            await settle(pilot)
            app.query_one('#stage', Select).value = 'script'
            await settle(pilot)
            current = dict(app.shown_state, status='running', action='batch', writer_active=True)
            app.controller.model.reconcile(current, owner_active=True)
            monkeypatch.setattr(app._observer, 'snapshot', lambda **kw:current)
            app._observer.model = app.controller.model
            app._observer._published_signature = None
            app.refresh_state()
            assert app.view_stage == 'script'
            assert '画面制作' in str(app.query_one('#summary').render())
            app.query_one('#advanced', Collapsible).collapsed = False
            feedback = app.query_one('#feedback', TextArea)
            feedback.focus()
            feedback.load_text('请保留公式与中文。')
            await pilot.press('end', 'enter', 'c', 'q')
            await settle(pilot)
            assert '请保留公式与中文。' in feedback.text and '\n' in feedback.text and 'cq' in feedback.text
            assert not commands and app.view_stage == 'script'
            await pilot.press('f8')
            assert app.theme == 'textual-light'
    asyncio.run(exercise())


def test_reading_history_cannot_approve_the_active_checkpoint(narrative_plan, tmp_path, monkeypatch):
    from textual.widgets import Button, Select
    from manimind.production_control import advance
    plan, _, _ = narrative_plan
    advance(plan, 'history-panel', 'fixture')
    monkeypatch.setattr('manimind.console.load_project_plan', lambda _:plan)
    app = ProductionConsole(tmp_path/'manifest.json', 'history-panel')
    async def exercise():
        async with app.run_test(size=(80, 32)) as pilot:
            await settle(pilot)
            app.query_one('#stage', Select).value = 'facts'
            await settle_until(pilot,lambda:app.view_stage=='facts')
            assert app.query_one('#continue', Button).disabled
            await pilot.press('f2')
            await settle(pilot)
            assert app.view_stage == 'narrative' and app.query_one('#continue', Button).disabled
            assert 'F2' not in str(app.query_one('#decision').render())
            app.query_one('#narrative-route', Select).value = 'A'
            await settle(pilot)
            assert not app.query_one('#continue', Button).disabled
    asyncio.run(exercise())


def test_child_failure_before_a_checkpoint_is_visible_in_the_workbench(plan, tmp_path, monkeypatch):
    import subprocess
    monkeypatch.setattr('manimind.console.load_project_plan', lambda _:plan)
    app = ProductionConsole(tmp_path/'manifest.json', 'child-exit')
    monkeypatch.setattr(app.controller, 'execute', lambda _:subprocess.CompletedProcess([], 7, '', ''))
    async def exercise():
        async with app.run_test(size=(80, 30)) as pilot:
            await settle(pilot)
            app.execute_child('run-to-review')
            await app.workers.wait_for_complete()
            assert '退出码 7' in str(app.query_one('#error').render())
            assert not app.launching
    asyncio.run(exercise())


def test_late_refresh_during_screen_teardown_does_not_access_removed_widgets(plan, tmp_path, monkeypatch):
    monkeypatch.setattr('manimind.console.load_project_plan', lambda _:plan)
    app = ProductionConsole(tmp_path/'manifest.json', 'late-refresh')
    async def exercise():
        async with app.run_test(size=(80, 30)) as pilot:
            await settle(pilot)
            await app.query_one('#summary').remove()
            app.refresh_state()
            app.show_error('late child diagnostic')
            await settle(pilot)
    asyncio.run(exercise())


def test_opening_a_saved_manuscript_is_read_only_even_while_production_runs(plan, tmp_path, monkeypatch):
    from textual.widgets import Button
    monkeypatch.setattr('manimind.console.load_project_plan', lambda _:plan)
    manuscript = tmp_path/'saved.md'
    manuscript.write_text('已保存的讲稿。', encoding='utf-8')
    monkeypatch.setattr('manimind.console.editable_script', lambda *a:(manuscript, 'base'))
    app = ProductionConsole(tmp_path/'manifest.json', 'read-during-run')
    opened = []
    monkeypatch.setattr(app, 'open_file', lambda path, **kwargs:opened.append((path, kwargs)))
    monkeypatch.setattr(app, 'execute_child', lambda _:pytest.fail('editing must not execute'))
    async def exercise():
        async with app.run_test(size=(80, 35)) as pilot:
            await settle(pilot)
            app.controller.running = True
            app.select_stage('script')
            app.refresh_state()
            app.query_one('#edit-script', Button).press()
            await settle(pilot)
            app.controller.running = False
            assert opened == [(manuscript, {'edit':True})]
            assert manuscript.read_text(encoding='utf-8') == '已保存的讲稿。'
    asyncio.run(exercise())


def test_manuscript_version_and_primary_action_stay_visible(narrative_plan,tmp_path,monkeypatch):
    import hashlib
    from textual.widgets import Button,Collapsible,Static
    from test_production_graph import send
    plan,_,_=narrative_plan
    source=tmp_path/'讲稿.md'
    source.write_bytes('用户完整讲稿。\n天地从来无空地，新芽尽发旧坟茔。'.encode('utf-8'))
    send(plan,'use_script',path=str(source),sha256=hashlib.sha256(source.read_bytes()).hexdigest())
    monkeypatch.setattr('manimind.console.load_project_plan',lambda _:plan)
    app=ProductionConsole(tmp_path/'manifest.json','version-display')
    monkeypatch.setattr(app,'execute_child',lambda _:pytest.fail('view must not launch production'))
    async def exercise():
        async with app.run_test(size=(80,30)) as pilot:
            await settle(pilot)
            primary=app.query_one('#continue',Button)
            assert primary.display and not primary.disabled
            assert '已同步' in str(app.query_one('#manuscript-status',Static).render())
            assert '新芽尽发旧坟茔' in str(app.query_one('#manuscript-status',Static).render())
            assert app.query_one('#manuscript-status').parent.id == 'results-tab'
            assert '新芽尽发旧坟茔' not in str(app.query_one('#summary',Static).render())
            source.write_bytes('刚保存的新稿。'.encode('utf-8'))
            app.refresh_state();await settle(pilot)
            assert primary.disabled and '未导入' in str(app.query_one('#manuscript-status',Static).render())
            assert app.query_one('#advanced',Collapsible).collapsed
            importer=app.query_one('#import-script',Button)
            assert importer.visible and not importer.disabled and importer.region.bottom<=29
            await pilot.press('f5');await settle(pilot)
            current=dict(app.shown_state,status='running',action='audio',writer_active=True)
            monkeypatch.setattr(app._observer,'snapshot',lambda **kw:current)
            app._observer.model=app.controller.model
            app._observer._published_signature=None
            app.refresh_state();await settle(pilot)
            assert primary.display and primary.disabled and '执行中' in str(primary.label)
            app.select_stage('audio');await settle(pilot)
            assert not app.query_one('#manuscript-status').display
    asyncio.run(exercise())


def test_initialized_project_still_offers_the_required_brief(plan, tmp_path, monkeypatch):
    from manimind.production_control import ensure_control, state_path
    state_path(plan).unlink()
    ensure_control(plan)
    monkeypatch.setattr('manimind.console.load_project_plan', lambda _:plan)
    app = ProductionConsole(tmp_path/'manifest.json', 'initialized')
    monkeypatch.setattr(app, 'execute_child', lambda *_:pytest.fail('missing brief'))
    async def exercise():
        async with app.run_test(size=(100, 40)) as pilot:
            await settle(pilot)
            assert app.shown_state['checkpoint_id']
            assert app.query_one('#brief-pane').display and not app.query_one('#continue').display
            assert not app.query_one('#use-script').display
            assert '已有讲稿' not in str(app.query_one('#decision').render())
    asyncio.run(exercise())


def test_fresh_workbench_can_use_a_manuscript_without_starting_production(plan, tmp_path, monkeypatch):
    from manimind.production_control import state_path, load_control
    state_path(plan).unlink()
    plan.source_bundle.creative_brief = {}
    source = tmp_path/'原稿.md'
    source.write_text('保留这篇讲稿的原文。', encoding='utf-8')
    monkeypatch.setattr('manimind.console.load_project_plan', lambda _:plan)
    app = ProductionConsole(tmp_path/'manifest.json', 'new-script')
    monkeypatch.setattr(app, 'execute_child', lambda *_:pytest.fail('must wait for approval'))
    async def exercise():
        async with app.run_test(size=(100, 40)) as pilot:
            await settle(pilot)
            assert app.query_one('#use-script').display and app.query_one('#brief-pane').display
            assert not app.query_one('#pending-request').display
            app.query_one('#use-script').active_effect_duration = 0
            app.query_one('#use-script').press()
            await settle(pilot)
            assert app.query_one('#import-path').has_focus and not state_path(plan).exists()
            app.query_one('#import-path').value = str(source)
            app.query_one('#use-script').press()
            await settle(pilot)
            assert load_control(plan)['checkpoint'] == 'script'
            assert not app.query_one('#brief-pane').display and not app.query_one('#use-script').display
            assert '保留这篇讲稿的原文' in app.query_one('#work').text
    asyncio.run(exercise())


def test_delivery_shows_playback_and_only_the_selected_bill_fields(plan, tmp_path, monkeypatch):
    from textual.widgets import Select
    monkeypatch.setattr('manimind.console.load_project_plan', lambda _:plan)
    app = ProductionConsole(tmp_path/'manifest.json', 'finished')
    current = app._observer.snapshot()
    current.update(status='complete', action='delivery', delivery={'archive':{'path':str(tmp_path)}},
                   available_actions=['return', 'reconcile_request'], delivery_paths=[str(tmp_path)],
                   shots=[{'shot_id':'s05'}], media_issues={'s05':'layout_evidence_incomplete'},
                   unsettled_requests=[{'attempt_id':9, 'kind':'cost', 'status':'succeeded'}])
    app._observer.model.reconcile(current)
    monkeypatch.setattr(app._observer, 'snapshot', lambda **kw:current)
    monkeypatch.setattr(app, 'execute_child', lambda *_:pytest.fail('already delivered'))
    async def exercise():
        async with app.run_test(size=(120, 40)) as pilot:
            await settle(pilot)
            assert '已交付' in str(app.query_one('#summary').render())
            assert '0/1' not in str(app.query_one('#summary').render())
            assert all(app.query_one('#'+name).display for name in ('play', 'open', 'records'))
            assert not any(app.query_one('#'+name).display for name in ('continue', 'stop', 'settlement-amount'))
            await pilot.press('f5')
            app.query_one('#advanced').collapsed = False
            app.query_one('#pending-request', Select).value = '9'
            await settle(pilot)
            assert app.query_one('#settlement-amount').display
            assert not any(app.query_one('#'+name).display for name in ('duplicate-cost', 'resolution', 'response-path'))
            assert app.query_one('#resolution', Select).value == 'settle_cost'
            assert '镜头编号' in str(app.query_one('#impact').render())
            app.select_stage('batch')
            await settle(pilot)
            assert '缺少完整布局记录' in app.query_one('#work').text
            feedback = app.query_one('#feedback')
            feedback.load_text('s05 标签太小，不要重做整稿配音')
            assert app.rework_target() == ('batch', None, 's05')
            feedback.load_text('  重做整稿配音  ')
            assert app.rework_target() == ('audio', None, None)
    asyncio.run(exercise())


def test_human_manuscript_navigation_and_flow_follow_the_imported_path(narrative_plan, tmp_path, monkeypatch):
    import hashlib
    from manimind.console_controller import ConsoleController
    from test_production_graph import send
    plan, _, _ = narrative_plan
    plan.source_bundle.creative_brief = {}
    source = tmp_path/'human.md'
    source.write_text('用户确认的完整讲稿。', encoding='utf-8')
    send(plan, 'use_script', path=str(source), sha256=hashlib.sha256(source.read_bytes()).hexdigest())
    owner = ConsoleController(tmp_path/'manifest.json', 'human-path', plan=plan)
    snap = owner.snapshot()
    stages = {row['key']:row for row in owner.model.stages()}
    assert 'facts' not in stages and 'narrative' not in stages
    assert stages['script']['inputs'] == []
    assert stages['storyboard']['inputs'] == ['script', 'audio']
    assert stages['final']['inputs'] == ['batch', 'captions', 'audio']
    assert snap['human_script_path']
    assert '用户讲稿 → 讲稿' in owner.flow_text()
    monkeypatch.setenv('MANIMIND_VISUAL_PREPARATION', '1')
    assert '与配音并行' in owner.flow_text()
    monkeypatch.setenv('MANIMIND_VISUAL_PREPARATION', '0')
    assert '与配音并行' not in owner.flow_text()
    monkeypatch.setattr('manimind.console.load_project_plan',lambda _:plan)
    app = ProductionConsole(tmp_path/'manifest.json','human-without-brief')
    async def exercise():
        async with app.run_test(size=(80,32)) as pilot:
            await settle(pilot)
            assert not app.query_one('#brief-pane').display
            assert not app.query_one('#continue').disabled
    asyncio.run(exercise())
    from manimind import simple_console
    monkeypatch.setattr(simple_console,'load_project_plan',lambda _:plan)
    prompts=[]
    simple_console.run_console(tmp_path/'manifest.json','plain-human-path',
        read=lambda prompt:prompts.append(prompt) or '退出', open_file=lambda _:None,
        run_part=lambda *a:pytest.fail('opening an imported manuscript must not produce anything'))
    assert prompts and not any('核心问题' in prompt for prompt in prompts)
    parts=[]
    original_init=simple_console.ProgressDisplay.__init__
    def record_parts(self,*args,**kwargs):
        parts.append(kwargs['parts'])
        original_init(self,*args,**kwargs)
    monkeypatch.setattr(simple_console.ProgressDisplay,'__init__',record_parts)
    import subprocess
    monkeypatch.setattr('manimind.execution_control.run_logged_process',lambda command,**kwargs:
        subprocess.CompletedProcess(command,0,'',''))
    simple_console._run_part(plan,tmp_path/'manifest.json','plain-human-path','run-to-review',shown=snap)
    assert parts == [list(snap['stage_dependencies'])]


def test_open_and_rework_follow_the_highlighted_shot(plan, tmp_path, monkeypatch):
    from textual.widgets import Button, Collapsible, DataTable, Input, TextArea
    from manimind.production_assets import version
    from manimind.production_control import status

    shot_ids = ('S010', 'S020')
    board = {'shots': [{'shot_id': sid} for sid in shot_ids]}
    # Stand in for the completed production checkpoint, not for the workbench's
    # observer, event reader, or selection logic.
    current = dict(status(plan), status='waiting_for_human', action='batch', checkpoint='batch',
                   shots=board['shots'], current_versions={'storyboard': version(plan, 'storyboard', board)})
    monkeypatch.setattr('manimind.console_controller.status', lambda *a, **kw: dict(current))
    monkeypatch.setattr('manimind.console.load_project_plan', lambda _:plan)
    app = ProductionConsole(tmp_path/'manifest.json', 'object-actions')
    # Seed the files read by the worker before it starts. Never share its model with the UI.
    app.controller.run_id = 'selection-run'
    journal = app.controller.root/'progress-events.jsonl'
    journal.write_text(''.join(json.dumps({
        'kind':'task', 'task':'render.'+sid, 'label':'镜头制作', 'state':'completed',
        'part':'batch', 'run_id':'selection-run', 'object_id':sid,
        'object_kind':'shot', 'execution_id':sid,
    })+'\n' for sid in shot_ids), encoding='utf-8')
    opened, submitted, commands = [], [], []
    monkeypatch.setattr(app, 'open_file', opened.append)
    monkeypatch.setattr(app, 'execute_child', commands.append)
    monkeypatch.setattr(app.controller, 'view_path', lambda part, obj:str(part)+'/'+str(obj))
    monkeypatch.setattr(app.controller, 'submit', lambda action, shown, **payload:submitted.append((action,payload)))
    async def exercise():
        async with app.run_test(size=(120,50)) as pilot:
            table = app.query_one('#objects', DataTable)
            await settle(pilot)
            await settle_until(pilot, lambda: app.view_stage == 'batch' and table.row_count == 2)
            assert app.selected_object == app.query_one('#shot', Input).value == 'S010'
            app.select_stage('storyboard')
            assert app.selected_object is None
            app.select_stage('batch')
            assert app.selected_object == app.query_one('#shot', Input).value == 'S010'
            app.query_one('#advanced',Collapsible).collapsed=False
            feedback=app.query_one('#feedback',TextArea)
            feedback.focus()
            await settle_until(pilot,lambda:feedback.has_focus)
            feedback.load_text('写给 S010 的修改意见。')
            await settle_until(pilot,lambda:app._feedback_context is not None)
            assert app.selected_object == app.query_one('#shot', Input).value == 'S010'
            table.move_cursor(row=1)
            # Selection must be set before queued Textual messages are delivered.
            assert app.selected_object == app.query_one('#shot', Input).value == 'S020'
            # Rebuilding at a new width must keep S020 by key, not revert to row zero.
            app.apply_width(100)
            app.render_stage()
            await settle(pilot)
            assert table.cursor_row == 1
            assert app.selected_object == app.query_one('#shot', Input).value == 'S020'
            app.query_one('#return',Button).press()
            await settle(pilot)
            assert not submitted and not commands
            assert '对象已变化' in str(app.query_one('#error').render())
            app.query_one('#open',Button).press()
            await settle(pilot)
            assert opened == ['batch/S020']
            feedback.focus()
            feedback.load_text('')
            await settle(pilot)
            feedback.load_text('保留原文，调整画面。')
            await settle(pilot)
            app.render_stage()
            await settle(pilot)
            assert app.selected_object == app.query_one('#shot',Input).value == 'S020'
            app.query_one('#return',Button).press()
            await settle(pilot)
            assert submitted[-1][0] == 'return'
            assert submitted[-1][1]['checkpoint'] == 'batch'
            assert submitted[-1][1]['shot_id'] == 'S020'
            assert submitted[-1][1]['segment_id'] is None
            assert commands == ['run-to-review']
    asyncio.run(exercise())


@pytest.mark.parametrize('tty,term,clears', [(True,'xterm-256color',2),(False,'xterm-256color',0),(True,'dumb',0)])
def test_fullscreen_entry_and_exit_clear_the_viewport_only_on_a_tty(tmp_path, monkeypatch, tty, term, clears):
    import io
    from types import SimpleNamespace
    from manimind.console import run_console
    output = io.StringIO()
    output.isatty = lambda:tty
    monkeypatch.setattr('sys.stdout', output)
    monkeypatch.setenv('TERM', term)
    monkeypatch.delenv('NO_COLOR', raising=False)
    fake_controller = SimpleNamespace(snapshot=lambda:pytest.fail('exit must not read media'),
                                     plain_summary=lambda:'已退出工作台', log_path=tmp_path/'log')
    monkeypatch.setattr('manimind.console.ProductionConsole', lambda *a:SimpleNamespace(run=lambda:None, controller=fake_controller))
    run_console(tmp_path/'manifest.json', 'clear-screen')
    assert output.getvalue().count('\x1b[2J\x1b[H') == clears
    assert '\x1b[3J' not in output.getvalue()
    assert str(fake_controller.log_path) not in output.getvalue()


def test_opening_a_verified_archive_directory_uses_the_native_opener(tmp_path,monkeypatch):
    from types import SimpleNamespace
    opened=[]
    monkeypatch.setattr('manimind.console.os.startfile',lambda path,*args:opened.append(path),raising=False)
    monkeypatch.setattr('manimind.console.subprocess.Popen',lambda args:opened.append(args[-1]))
    ProductionConsole.open_file(SimpleNamespace(),tmp_path)
    assert opened == [str(tmp_path.resolve())]
    with pytest.raises(ValueError,match='可打开'):
        ProductionConsole.open_file(SimpleNamespace(),tmp_path,edit=True)


def test_primary_action_uses_actual_next_action_instead_of_a_previous_checkpoint(plan,tmp_path,monkeypatch):
    from textual.widgets import Button
    monkeypatch.setattr('manimind.console.load_project_plan',lambda _:plan)
    app=ProductionConsole(tmp_path/'manifest.json','next-action')
    monkeypatch.setattr(app,'execute_child',lambda _:pytest.fail('viewing must not start production'))
    async def exercise():
        async with app.run_test(size=(80,32)) as pilot:
            await settle(pilot)
            current=dict(app.shown_state,status='ready',action='audio',checkpoint='script',
                         available_actions=['continue','return'],narrative_first_required=False)
            app.controller.model.reconcile(current)
            monkeypatch.setattr(app._observer,'snapshot',lambda **kw:current)
            app._observer.model=app.controller.model
            app._observer._published_signature=None
            app.select_stage('audio')
            await settle(pilot)
            primary=app.query_one('#continue',Button)
            assert not primary.disabled and '开始配音' in str(primary.label)
            assert '确认讲稿' not in str(primary.label)
            app.select_stage('script')
            await settle(pilot)
            assert primary.disabled and 'F2' in str(primary.label)
            await pilot.press('f5')
            await settle(pilot)
    asyncio.run(exercise())


def test_import_button_preserves_windows_newlines_and_accepts_next_edit(narrative_plan,tmp_path,monkeypatch):
    import hashlib
    from textual.widgets import Button
    from test_production_graph import send
    from manimind.production_control import _read,load_control
    plan,_,_=narrative_plan
    source=tmp_path/'讲稿.md'
    source.write_bytes('初稿。\r\n\r\n结尾。'.encode('utf-8'))
    send(plan,'use_script',path=str(source),sha256=hashlib.sha256(source.read_bytes()).hexdigest())
    monkeypatch.setattr('manimind.console.load_project_plan',lambda _:plan)
    app=ProductionConsole(tmp_path/'manifest.json','repeated-import')
    monkeypatch.setattr(app,'open_file',lambda *a,**k:None)
    monkeypatch.setattr(app,'execute_child',lambda _:send(plan,'continue'))
    async def exercise():
        async with app.run_test(size=(100,45)) as pilot:
            await settle(pilot)
            app.query_one('#edit-script',Button).press();await settle(pilot)
            importer=app.query_one('#import-script',Button)
            importer.active_effect_duration=0
            for text in ('新版。\r\n\r\n古诗结尾。','再改一处。\r\n\r\n古诗结尾。'):
                source.write_bytes(text.encode('utf-8'))
                importer.press();await settle(pilot)
                assert _read(plan,'narration.script')['full_narration']==text
                assert source.read_bytes()==text.encode('utf-8')
                assert load_control(plan)['status']=='waiting_for_human'
                assert not load_control(plan)['approvals']
    asyncio.run(exercise())


def test_unknown_audio_request_opens_reconciliation_instead_of_starting(narrative_plan,tmp_path,monkeypatch):
    import hashlib
    from copy import deepcopy
    from textual.widgets import Button,Checkbox,Collapsible,Select,Static
    from manimind.execution_control import request_task,execute_request,pending_requests,ledger_summary
    from manimind.production_control import load_control,work_list
    from production_fixtures import freeze_control
    from test_production_graph import send
    plan,_,_=narrative_plan
    source=tmp_path/'讲稿.md';source.write_bytes('用户已经保存的新版讲稿。'.encode('utf-8'))
    send(plan,'use_script',path=str(source),sha256=hashlib.sha256(source.read_bytes()).hexdigest())
    before=load_control(plan)
    running=deepcopy(before)
    running.update(status='running',action='audio',active_work=work_list(plan,'audio'))
    freeze_control(plan,running)
    route=next(r['route'] for r in running['active_work']['allowed'] if r['task_id']=='audio.spoken-reading')
    with request_task(plan,'old',task_id='audio.spoken-reading',stage='plan',profile='script',
            target='audio',recipe='spoken-reading',dependencies='old-script'):
        with pytest.raises(TimeoutError):
            execute_request(payload={'model':route['model'],'prompt':'old'},route=route['name'],
                endpoint=route['endpoint'],
                send=lambda:(_ for _ in ()).throw(TimeoutError('unknown')))
    freeze_control(plan,before)
    monkeypatch.setattr('manimind.console.load_project_plan',lambda _:plan)
    app=ProductionConsole(tmp_path/'manifest.json','unknown-request')
    monkeypatch.setattr(app,'execute_child',lambda _:pytest.fail('blocked request must not start production'))
    async def exercise():
        async with app.run_test(size=(80,32)) as pilot:
            await settle(pilot)
            primary=app.query_one('#continue',Button)
            assert str(primary.label)=='处理请求 1' and not primary.disabled
            assert '尚未开始配音' in str(app.query_one('#decision',Static).render())
            assert app.shown_state['blocking_requests'][0]['attempt_id']==1
            source.write_text('讲稿在核对请求前再次保存。', encoding='utf-8')
            app.refresh_state()
            await settle(pilot)
            assert app.shown_state['manuscript']['matches'] is False
            assert str(primary.label)=='处理请求 1' and not primary.disabled
            assert '请求 1' in str(app.query_one('#decision',Static).render())
            await pilot.press('f5');await settle(pilot)
            assert not app.query_one('#advanced',Collapsible).collapsed
            assert app.query_one('#pending-request',Select).value=='1'
            assert app.query_one('#resolution',Select).value=='retry_authorized'
            assert not app.query_one('#duplicate-cost',Checkbox).value
            assert load_control(plan)==before
            save=app.query_one('#reconcile',Button);save.active_effect_duration=0
            save.press();await settle(pilot)
            assert len(pending_requests(plan))==1
            assert '请先勾选' in str(app.query_one('#error',Static).render())
            app.query_one('#duplicate-cost',Checkbox).value=True
            save.press();await settle(pilot)
            assert not pending_requests(plan)
            assert ledger_summary(Path(plan.runtime_layout.project_context_dir))['sends']==1
            assert load_control(plan)==before
    asyncio.run(exercise())
