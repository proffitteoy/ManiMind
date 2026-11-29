"""Graph-owned references keep worker history in its original short-term session."""
from copy import deepcopy
import hashlib
from pathlib import Path

import pytest

from test_execution_control import plan
from manimind import production_control as control
from manimind import production_graph
from manimind.execution_control import PROFILES, RequestBlocked, digest


def work_state(plan, session='origin'):
    source = Path(plan.source_bundle.paper_path)
    row = {'stage': 'dispatch', 'task_id': 'render.s2.manim', 'targets': ['s2'],
           'profile': 'manim', 'resources': dict(PROFILES['manim']),
           'route': {'name': 'worker', 'model': 'fixture', 'endpoint': 'https://fixture.invalid/v1/responses'}}
    work = {'allowed': [row], 'bindings': {str(source): hashlib.sha256(source.read_bytes()).hexdigest()}}
    work['work_id'] = digest(work)
    return {'status': 'ready', 'action': 'batch', 'session_id': session,
            'revisions': {}, 'active_work': work}


def request_scope(state, target='s2'):
    row = state['active_work']['allowed'][0]
    return {'identity': {'stage': 'dispatch', 'task_id': row['task_id'], 'target': target},
            'work': state['active_work'], 'profile': row['resources']}


def reference(state, target='s2'):
    return state['agent_work_refs'][digest(['dispatch', 'render.s2.manim', target])]


@pytest.mark.parametrize('action', ['batch', 'samples', 'repair'])
@pytest.mark.parametrize('relative', ['stages/dispatch.py', 'artifact_store.py', 'task_board.py'])
def test_frozen_dispatch_work_rejects_each_moved_owner_before_request_or_worker(plan, monkeypatch, action, relative):
    from manimind.execution_control import request_task

    state = work_state(plan)
    state['action'] = action
    work = state['active_work']
    work['bindings'] = control._work_bindings(plan, action)
    work['work_id'] = digest(work['bindings'])
    implementation = Path(control.__file__).resolve().parent / relative
    assert str(implementation) in work['bindings']
    control.prepare_agent_work_refs(plan, state)
    production_graph.update(plan, state)
    checkpoint = production_graph.snapshot(plan).config
    binding = Path(reference(state)['path']) / 'binding.json'
    before = binding.read_bytes()
    ledger = Path(plan.runtime_layout.project_context_dir) / 'request-ledger.sqlite3'
    assert not ledger.exists()
    read = Path.read_bytes
    monkeypatch.setattr(Path, 'read_bytes', lambda path: read(path) + (b'changed owner' if path == implementation else b''))
    plan.production_context = state
    try:
        with pytest.raises(RequestBlocked, match='work_inputs_changed:'):
            with request_task(plan, 'changed-code', task_id='render.s2.manim', stage='dispatch', profile='manim',
                              target='s2', dependencies={'same': 'verified inputs'}, recipe='render'):
                pytest.fail('changed owner must stop before sending or rendering')
        with pytest.raises(RequestBlocked, match='work_inputs_changed:'):
            control.resolve_agent_work_reference(plan, request_scope(state))
    finally:
        plan.production_context = None
    assert not ledger.exists() and production_graph.snapshot(plan).config == checkpoint
    assert binding.read_bytes() == before


def test_prepare_is_before_dispatch_and_keeps_origin_after_blocked_restart(plan, monkeypatch):
    state = work_state(plan)
    work = state.pop('active_work')
    production_graph.update(plan, state)
    monkeypatch.setattr(control, 'sync_routes', lambda _: None)
    monkeypatch.setattr(control, 'work_list', lambda *args, **kwargs: deepcopy(work))
    seen = []

    def fail_after_reference(_plan, current):
        ref = reference(current)
        assert Path(ref['path'], 'binding.json').is_file()
        seen.append(deepcopy(ref))
        assert resolve(plan, current) == ref
        raise RuntimeError('fixture dispatch failure')

    monkeypatch.setattr(control, '_perform_stage', fail_after_reference)
    for session in ('origin', 'reopened-console'):
        with pytest.raises(RuntimeError, match='fixture dispatch failure'):
            production_graph.advance(plan, session, 'offline fixture')
        saved = production_graph.read(plan)
        assert saved['status'] == 'blocked'
        assert saved['active_work'] is None
        assert reference(saved)['origin_session'] == 'origin'
        assert production_graph.snapshot(plan).values.keys() == {'control'}
    assert seen[0] == seen[1]
    assert not (Path(plan.runtime_layout.session_context_root) / 'reopened-console' / 'agent-work').exists()


def resolve(plan, state, target='s2'):
    plan.production_context = state
    try:
        return control.resolve_agent_work_reference(plan, request_scope(state, target))
    finally:
        plan.production_context = None


@pytest.mark.parametrize('change', ['input', 'route', 'resources', 'revision'])
def test_semantic_changes_make_a_new_slot_without_overwriting_old_binding(plan, change):
    state = work_state(plan)
    control.prepare_agent_work_refs(plan, state)
    old = deepcopy(reference(state))
    old_bytes = Path(old['path'], 'binding.json').read_bytes()
    state['session_id'] = 'rework'
    row = state['active_work']['allowed'][0]
    if change == 'input':
        source = Path(plan.source_bundle.paper_path)
        source.write_text('updated source', encoding='utf-8')
        state['active_work']['bindings'][str(source)] = hashlib.sha256(source.read_bytes()).hexdigest()
    elif change == 'route':
        row['route']['model'] = 'new-fixture'
    elif change == 'resources':
        row['resources']['effort'] = 'high'
    else:
        state['revisions']['s2'] = 1
    control.prepare_agent_work_refs(plan, state)
    new = reference(state)
    assert new['slot_id'] != old['slot_id']
    assert new['origin_session'] == 'rework'
    assert Path(old['path'], 'binding.json').read_bytes() == old_bytes
    assert resolve(plan, state) == new


def test_different_targets_are_isolated_and_other_target_revision_is_irrelevant(plan):
    state = work_state(plan)
    state['active_work']['allowed'][0]['targets'] = ['s2', 'shot-two']
    control.prepare_agent_work_refs(plan, state)
    first, second = deepcopy(reference(state)), deepcopy(reference(state, 'shot-two'))
    assert first['path'] != second['path']
    state['revisions']['shot-two'] = 1
    state['session_id'] = 'local-rework'
    control.prepare_agent_work_refs(plan, state)
    assert reference(state) == first
    assert reference(state, 'shot-two')['slot_id'] != second['slot_id']


@pytest.mark.parametrize('damage', ['path', 'origin', 'binding', 'missing'])
def test_resolver_rejects_untrusted_or_missing_short_term_work(plan, damage, tmp_path):
    state = work_state(plan)
    control.prepare_agent_work_refs(plan, state)
    ref = reference(state)
    path = Path(ref['path'], 'binding.json')
    if damage == 'path':
        ref['path'] = str(tmp_path / 'outside')
    elif damage == 'origin':
        ref['origin_session'] = '../escape'
    elif damage == 'binding':
        path.write_bytes(path.read_bytes() + b'\n')
    else:
        path.unlink()
    with pytest.raises(RequestBlocked, match='agent_work_'):
        resolve(plan, state)


def test_resolver_rechecks_frozen_source_and_does_not_write_refs(plan):
    state = work_state(plan)
    control.prepare_agent_work_refs(plan, state)
    before = deepcopy(state['agent_work_refs'])
    source = Path(plan.source_bundle.paper_path)
    source.write_text('changed after prepare', encoding='utf-8')
    with pytest.raises(RequestBlocked, match='work_inputs_changed'):
        resolve(plan, state)
    assert state['agent_work_refs'] == before


def test_resolver_requires_project_prepare_but_standalone_worker_has_no_graph_reference(plan):
    state = work_state(plan)
    assert control.resolve_agent_work_reference(plan, request_scope(state)) is None
    plan.production_context = state
    try:
        with pytest.raises(RequestBlocked, match='agent_work_not_prepared'):
            control.resolve_agent_work_reference(plan, request_scope(state))
    finally:
        plan.production_context = None


def test_reused_media_does_not_create_an_unused_work_directory(plan):
    state = work_state(plan)
    state['active_work']['allowed'][0]['reuse'] = 'verified_completed_media'
    control.prepare_agent_work_refs(plan, state)
    assert state['agent_work_refs'] == {}
    assert not Path(plan.runtime_layout.session_context_root).exists()
