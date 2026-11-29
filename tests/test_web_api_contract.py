"""Exercise real API responses in the TypeScript consumers used by live pages."""
import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest

pytest.importorskip('fastapi')

from test_execution_control import plan


def run_consumer(source, payload, **environment):
    node = shutil.which('node')
    if node is None:
        pytest.skip('Node.js 22+ is required for the live TypeScript contract')
    version = subprocess.run([node, '-p', 'process.versions.node'], capture_output=True,
                             text=True, check=True).stdout
    if int(version.split('.')[0]) < 22:
        pytest.skip('Node.js 22+ is required for native TypeScript stripping')
    library = Path(__file__).resolve().parents[1] / 'frontend/manimind-console/src/lib'
    prelude = f"""import assert from 'node:assert/strict';
const api = await import({json.dumps((library / 'live-api.ts').as_uri())});
const view = await import({json.dumps((library / 'live-transform.ts').as_uri())});
let input = '';
for await (const chunk of process.stdin) input += chunk;
const data = JSON.parse(input);
"""
    env = {**os.environ, **environment}
    result = subprocess.run([node, '--experimental-strip-types', '--input-type=module', '-e', prelude + source],
                            input=json.dumps(payload), text=True, encoding='utf-8', capture_output=True,
                            env=env, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize('action,production_status,label', [
    ('script', 'waiting_for_human', '讲稿审核'),
    ('captions', 'running', '字幕准备'),
])
@pytest.mark.parametrize('narrative_first', [False, True])
def test_actual_event_and_graph_runtime_responses_reach_live_consumers(plan, monkeypatch, action, production_status, label, narrative_first):
    from backend.api import common, events, execution, projects
    from manimind import bootstrap
    from manimind.production_control import load_control
    from production_fixtures import freeze_control

    project = Path(plan.runtime_layout.project_context_dir)
    project.mkdir(parents=True, exist_ok=True)
    session = Path(plan.runtime_layout.session_context_root) / 'contract-session'
    session.mkdir(parents=True, exist_ok=True)
    event = {'event': 'worker.progress', 'timestamp': '2026-11-29T12:00:00Z',
             'project_id': plan.project_id, 'session_id': 'contract-session',
             'stage': 'plan', 'role_id': 'coordinator', 'payload': {'progress': 'checked'}}
    (project / 'events.jsonl').write_text('bad json\n' + json.dumps(event) + '\n[]\n', encoding='utf-8')
    (session / 'events.jsonl').write_text(json.dumps(event) + '\n', encoding='utf-8')
    # A stale compatibility projection must not win over the Graph response.
    (project / 'state.json').write_text(json.dumps({'project_id': plan.project_id,
        'current_stage': 'dispatch', 'stages': ['dispatch', 'done'], 'updated_at': 'old'}), encoding='utf-8')
    state = load_control(plan)
    state.update(action=action, status=production_status, narrative_first_required=narrative_first,
                 checkpoint='script' if action == 'script' else None,
                 next_action='audio' if action == 'script' else 'final', binding={},
                 session_id='contract-session', task_results=[task.to_dict() for task in plan.execution_tasks])
    freeze_control(plan, state)
    monkeypatch.setattr(bootstrap, 'build_runtime_layout', lambda _: plan.runtime_layout)
    monkeypatch.setattr(projects, 'build_runtime_layout', lambda _: plan.runtime_layout)
    monkeypatch.setattr(common, 'plan_for_project', lambda _: plan)
    payload = {
        'narrativeFirst': narrative_first,
        'expectedPhase': action,
        'expectedLabel': label,
        'production': execution.get_production(plan.project_id),
        'runtime': projects.get_project_runtime(plan.project_id),
        'projectEvents': events.get_events(plan.project_id, session_id=None, limit=50),
        'sessionEvents': events.get_events(plan.project_id, session_id='contract-session', limit=50),
    }
    run_consumer("""
assert.equal(view.selectEvents(data.projectEvents)[0].event, 'worker.progress');
assert.equal(view.selectEvents(data.sessionEvents)[0].stage, 'plan');
assert.equal(view.transformEvents(view.selectEvents(data.sessionEvents))[0].type, 'worker.progress');
assert.equal(view.runtimeState(data.runtime).current_stage, data.production.phase);
assert.equal(view.runtimeState(data.runtime).current_stage, data.expectedPhase);
assert.deepEqual(data.runtime.execution_tasks.execution_tasks, data.production.task_results);
const dashboard = view.transformApiToDashboardProps(data.runtime, data.sessionEvents);
assert.equal(dashboard.stages.find(stage => stage.status === 'active').title, data.expectedLabel);
assert.equal(dashboard.stages.some(stage => stage.title === '内容取舍与叙事路线'), data.narrativeFirst);
assert.deepEqual(dashboard.stages.slice(data.narrativeFirst ? 5 : 4, data.narrativeFirst ? 8 : 7).map(stage => stage.title), ['分批渲染', '字幕准备', '最终审核']);
assert.equal(dashboard.events[0].type, 'worker.progress');
data.runtime.production.status = 'complete';
assert.equal(view.runtimeState(data.runtime).current_stage, 'done');
assert.equal(view.transformStages(view.runtimeState(data.runtime), []).filter(stage => stage.status === 'done').length, data.narrativeFirst ? 9 : 8);
assert.deepEqual(view.selectEvents({project_events: data.projectEvents.project_events, session_events: []}), []);
""", payload)


@pytest.mark.parametrize('public,expected_browser,expected_server', [
    ('', '', 'http://private.test:8000'),
    ('https://public.test///', 'https://public.test', 'https://public.test'),
])
def test_live_configuration_urls_and_failures_use_one_contract(public, expected_browser, expected_server):
    run_consumer("""
assert.equal(api.API_BASE_URL, data.browser);
assert.equal(api.SERVER_API_BASE_URL, data.server);
assert.deepEqual(api.liveSelection({project_id: [' other-project ', 'ignored'], session_id: 'review session'}),
  {projectId: 'other-project', sessionId: 'review session'});
assert.deepEqual(api.liveSelection(), {projectId: 'environment-project', sessionId: 'manual-session'});
const link = new URL(api.liveHref('/live/review', 'project+one', 'session two'), 'http://console.test');
assert.equal(link.searchParams.get('project_id'), 'project+one');
assert.equal(link.searchParams.get('session_id'), 'session two');
assert.equal(api.projectApiPath('project+one'), '/api/projects/project%2Bone');
assert.equal(api.outputUrl('F:\\\\repo\\\\outputs\\\\project+one\\\\a b.html', 'project+one'),
  data.browser + '/outputs/project%2Bone/a%20b.html');
assert.equal(api.outputUrl('outputs/another-project/a.html', 'project+one'), '');
assert.equal(api.outputUrl('outputs/project+one/../other/a.html', 'project+one'), '');
let sends = 0;
globalThis.fetch = async () => { sends++; return new Response(JSON.stringify({detail: 'checkpoint_changed'}), {status: 409}); };
await assert.rejects(api.fetchLiveJson('http://api.test/commands'), error =>
  error instanceof api.ApiError && error.status === 409 && error.message === 'checkpoint_changed');
assert.equal(sends, 1);
globalThis.fetch = async () => new Response('bad gateway', {status: 502});
await assert.rejects(api.fetchLiveJson('http://api.test/production'), error => error.status === 502);
""", {'browser': expected_browser, 'server': expected_server},
        NEXT_PUBLIC_MANIMIND_API_BASE_URL=public, MANIMIND_API_BASE_URL='http://private.test:8000/',
        NEXT_PUBLIC_MANIMIND_PROJECT_ID='environment-project')
