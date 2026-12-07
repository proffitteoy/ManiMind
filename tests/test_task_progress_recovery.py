"""Task views retain checkpointed progress across Graph and API reconstruction."""
from copy import deepcopy
from pathlib import Path

import pytest

from test_execution_control import plan
from manimind import production_control as control
from manimind.models import TaskStatus
from manimind.production_graph import database_path, update
from manimind.runtime_store import _write_json, load_execution_task_snapshot
from manimind.workflow import build_project_plan


VIEW = {
    'status': 'in_progress', 'blocked_reason': 'render needs correction',
    'blocked_at': '2026-11-28T01:02:03Z',
    'last_progress': 'render_candidate failed: paper_fraction',
    'last_progress_at': '2026-11-28T01:02:02Z',
}


def set_view(task):
    task.status = TaskStatus(VIEW['status'])
    for name, value in VIEW.items():
        if name != 'status':
            setattr(task, name, value)


def seed_checkpoint(plan, rows):
    state = control._legacy_control(plan)
    state.update(status='blocked', action='batch', task_results=rows)
    with control.project_lock(plan):
        update(plan, state)


def reopened_plan(plan):
    result = build_project_plan(plan.project_id, plan.title, deepcopy(plan.source_bundle),
                                deepcopy(plan.segments))
    result.runtime_layout = deepcopy(plan.runtime_layout)
    return result


def task_view(task):
    row = task.to_dict() if hasattr(task, 'to_dict') else task
    return {name: row[name] for name in VIEW}


def test_reopened_graph_uses_saved_progress_not_compatibility_json(plan):
    task = next(task for task in plan.execution_tasks if task.id == 'render.s1.html')
    set_view(task)
    seed_checkpoint(plan, [task.to_dict()])
    _write_json(Path(plan.runtime_layout.project_context_dir) / 'execution-tasks.json',
                {'execution_tasks': [dict(task.to_dict(), status='completed',
                                          last_progress='untrusted legacy projection')]})
    before = database_path(plan).read_bytes()
    fresh = reopened_plan(plan)
    assert load_execution_task_snapshot(fresh)
    restored = next(task for task in fresh.execution_tasks if task.id == 'render.s1.html')
    assert task_view(restored) == VIEW
    assert database_path(plan).read_bytes() == before


def test_api_task_list_rebuild_preserves_progress_without_writing_graph(plan, monkeypatch):
    pytest.importorskip('fastapi')
    from backend.api import common, tasks

    task = next(task for task in plan.execution_tasks if task.id == 'render.s1.html')
    set_view(task)
    seed_checkpoint(plan, [task.to_dict()])
    build = common.build_plan_from_manifest_payload
    built = []
    monkeypatch.setattr('manimind.workflow.build_runtime_layout', lambda _: deepcopy(plan.runtime_layout))

    def build_in_temporary_layout(payload):
        result = build(payload)
        built.append(result)
        return result

    monkeypatch.setattr(tasks, 'build_plan_from_manifest_payload', build_in_temporary_layout)
    before = database_path(plan).read_bytes()
    reply = tasks.list_tasks(tasks.TaskListRequest(manifest=plan.to_dict()))
    row = next(row for row in reply['execution_tasks'] if row['id'] == task.id)
    assert built and built[0] is not plan
    assert task_view(row) == VIEW
    assert database_path(plan).read_bytes() == before


@pytest.mark.parametrize('saved_row', [None, {'status': 'pending'}])
def test_missing_checkpoint_progress_clears_stale_live_fields(plan, saved_row):
    task = next(task for task in plan.execution_tasks if task.id == 'render.s1.html')
    set_view(task)
    rows = [{'id': task.id, **saved_row}] if saved_row is not None else []
    seed_checkpoint(plan, rows)
    assert load_execution_task_snapshot(plan)
    assert task_view(task) == {name: 'pending' if name == 'status' else None for name in VIEW}


@pytest.mark.parametrize('media_choices', [False, True])
def test_route_rebuild_retains_existing_task_progress(plan, media_choices):
    task = next(task for task in plan.execution_tasks if task.id == 'render.s1.html')
    set_view(task)
    seed_checkpoint(plan, [task.to_dict()])
    rows = [{'segment_id': segment.id, 'narration': segment.narration,
             'modality': segment.modality.value} for segment in plan.segments]
    control._write(plan, 'narration.script', {'script_outline': rows})
    board = {'media_choices': [
        {'segment_id': segment.id, 'renderer': segment.modality.value, 'reason': 'same renderer'}
        for segment in plan.segments]} if media_choices else {}
    control._write(plan, 'storyboard.master', board)
    control.sync_routes(plan)
    rebuilt = next(item for item in plan.execution_tasks if item.id == task.id)
    assert rebuilt is not task
    assert task_view(rebuilt) == VIEW
