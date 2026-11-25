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
            assert (Path(plan.runtime_layout.project_context_dir)/'stop-requested').exists()
    asyncio.run(exercise())
