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


def test_panel_requires_a_route_and_approves_the_selected_one(narrative_plan, tmp_path, monkeypatch):
    from textual.widgets import Button, Select
    from manimind.production_control import advance, load_control
    from manimind.context_assembly import approved_narrative
    plan, _, _ = narrative_plan
    advance(plan, 'new-panel', 'fixture')
    manifest = tmp_path / 'manifest.json'
    manifest.write_text(json.dumps(plan.to_dict(), ensure_ascii=False), encoding='utf-8')
    app = ProductionConsole(manifest, 'new-panel')
    app.plan = plan
    commands = []
    monkeypatch.setattr(app, 'execute_child', lambda command: commands.append(command))
    async def exercise():
        async with app.run_test(size=(160,70)) as pilot:
            await pilot.pause()
            # The test validates approval, not the button's cosmetic click debounce.
            app.query_one('#continue',Button).active_effect_duration=0
            chooser = app.query_one('#narrative-route', Select)
            assert chooser.display and chooser.value is Select.NULL
            await pilot.click('#continue'); await pilot.pause()
            assert not commands and load_control(plan)['status'] == 'waiting_for_human'
            chooser.value = 'B'
            await pilot.pause(); await pilot.click('#continue'); await pilot.pause()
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
            await pilot.pause()
            assert app.query_one('#work').text
            assert '返工目标：s1, s2' in str(app.query_one('#impact').render())
            await pilot.click('#continue')
            await pilot.pause()
            assert commands==['run-to-review']
            await pilot.click('#stop')
            await pilot.pause()
            assert (Path(plan.runtime_layout.project_context_dir)/'stop-requested').exists()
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
            await pilot.pause()
            app.query_one('#listen-whole_recording',Checkbox).value=True
            state['binding']='wave-two';_write_json(state_path(plan),state)
            app.refresh_state();await pilot.pause()
            assert not app.query_one('#listen-whole_recording',Checkbox).value
    asyncio.run(exercise())
