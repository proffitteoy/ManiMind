"""Project-owned LangGraph checkpoints; JSON files are compatibility views only.

The graph is the sole production-state writer. Its JSON-only state references
project versions and session evidence; request accounting remains independent.
"""
from __future__ import annotations

from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
import sqlite3
from typing import TypedDict

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from langsmith import tracing_context


class ProductionState(TypedDict):
    control: dict


ACTIONS = ('facts', 'script', 'audio', 'storyboard', 'samples', 'batch', 'repair', 'captions', 'final', 'delivery')


def database_path(plan) -> Path:
    return Path(plan.runtime_layout.project_context_dir) / 'production-state.sqlite3'


@contextmanager
def graph_for(plan, *, readonly=False, errors=None):
    from . import production_control as control

    path = database_path(plan)
    if readonly:
        connection = sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True,
                                     check_same_thread=False)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(path, check_same_thread=False)
    saver = SqliteSaver(connection, serde=JsonPlusSerializer(pickle_fallback=False))
    # Existing databases have already been set up by the first checkpoint.
    # A status query must not create a database or change the journal mode.
    if readonly:
        saver.is_setup = True
    builder = StateGraph(ProductionState)

    def prepare(value):
        state = deepcopy(value['control'])
        state.update(status='running', error=None, failure=None)
        plan.production_context = state
        try:
            control.sync_routes(plan)
            restore_tasks(plan, state)
            state['active_work'] = control.work_list(plan, state['action'], state.get('targets'))
            control.prepare_agent_work_refs(plan, state)
        except Exception as exc:
            if errors is not None:errors.append(exc)
            control._record_failure(plan,state,exc)
        finally:
            plan.production_context = None
        return {'control': state}

    def execute(value):
        state = deepcopy(value['control'])
        plan.production_context = state
        try:
            control.sync_routes(plan)
            restore_tasks(plan, state)
            control._perform_stage(plan, state)
            if state['status']=='complete':
                from .production_assets import capture_versions
                capture_versions(plan,state)
        except Exception as exc:
            # interrupt() is confined to the separate human node, never caught here.
            if errors is not None:errors.append(exc)
            control._record_failure(plan, state, exc)
        finally:
            state['task_results'] = [t.to_dict() for t in plan.execution_tasks]
            plan.production_context = None
        return {'control': state}

    def human(value):
        state = deepcopy(value['control'])
        answer = interrupt({'checkpoint': state['checkpoint'], 'binding': state['binding'],
                            'targets': state.get('targets', []), 'preview': state.get('preview', {}),
                            'warnings': state.get('warnings', [])})
        plan.production_context = state
        try:
            if answer.get('decision')!='return':control.sync_routes(plan)
            restore_tasks(plan, state)
            control._apply_decision(plan, state, **answer)
        finally:
            state['task_results'] = [t.to_dict() for t in plan.execution_tasks]
            plan.production_context = None
        return {'control': state}

    builder.add_node('prepare', prepare)
    for action in ACTIONS:
        builder.add_node(action, execute)
        builder.add_conditional_edges(action, lambda value:
            'human' if value['control']['status'] == 'waiting_for_human' else
            'prepare' if value['control']['status'] == 'ready' else END,
            {'human': 'human', 'prepare': 'prepare', END: END})
    builder.add_node('human', human)
    builder.add_edge(START, 'prepare')
    builder.add_conditional_edges('prepare', lambda value:
        END if value['control']['status']=='blocked' else value['control']['action'],
        {**{action: action for action in ACTIONS}, END:END})
    builder.add_edge('human', END)
    graph = builder.compile(checkpointer=saver)
    try:
        with tracing_context(enabled=False):
            yield graph, {'configurable': {'thread_id': plan.project_id}, 'recursion_limit': 100}
    finally:
        connection.close()


def snapshot(plan):
    if not database_path(plan).is_file():
        return None
    with graph_for(plan, readonly=True) as (graph, config):
        return graph.get_state(config)


def read(plan) -> dict:
    if getattr(plan,'production_context',None) is not None:
        return deepcopy(plan.production_context)
    saved = snapshot(plan)
    if saved and saved.values:
        return deepcopy(saved.values['control'])
    from .production_control import _legacy_control
    return _legacy_control(plan)


def restore_tasks(plan, state):
    """Only graph task results drive the rendering adapter's task view."""
    from .models import TaskStatus
    rows = {r['id']:r for r in state.get('task_results',[])}
    for task in plan.execution_tasks:
        row = rows.get(task.id)
        task.status = TaskStatus(row['status']) if row else TaskStatus.PENDING
        for name in ('blocked_reason', 'blocked_at', 'last_progress', 'last_progress_at'):
            setattr(task, name, row.get(name) if row else None)


def migrate(plan) -> dict:
    """Called only under the project lock; never calls models or approves content."""
    saved = snapshot(plan)
    if saved and saved.values:
        return deepcopy(saved.values['control'])
    from .production_control import _legacy_control, _export_projection
    from .production_assets import capture_versions, migrate_approvals
    state = _legacy_control(plan)
    old = Path(plan.runtime_layout.project_context_dir) / 'production-control.json'
    import shutil
    root=old.parent
    for source in [*root.glob('*.json'),*(root/'artifacts').rglob('*.json')]:
        backup=root/'legacy-v2'/source.relative_to(root)
        if not backup.exists():
            backup.parent.mkdir(parents=True,exist_ok=True)
            shutil.copyfile(source,backup)
    state.update(version=3, graph_version=1)
    plan.production_context = state
    try:
        try:
            capture_versions(plan, state)
        except (ValueError,OSError,KeyError) as exc:
            state.setdefault('warnings',[]).append('旧产物需要复查：'+str(exc))
        from .runtime_store import load_execution_task_snapshot
        load_execution_task_snapshot(plan)
        migrate_approvals(plan,state)
        try:
            capture_versions(plan,state)
        except (ValueError,OSError,KeyError) as exc:
            state.setdefault('warnings',[]).append('迁移后待复查产物：'+str(exc))
        state['task_results'] = [t.to_dict() for t in plan.execution_tasks]
    finally:
        plan.production_context = None
    # Seed at END; a bounded run starts with prepare. Importing a waiting
    # checkpoint is materialized as a genuine interrupt on the first advance.
    with graph_for(plan) as (graph, config):
        graph.update_state(config, {'control': state}, as_node='human')
    _export_projection(plan, state)
    return state


def advance(plan, session_id, source_manifest):
    from .production_control import _export_projection
    state = migrate(plan)
    if state['status'] in {'waiting_for_human', 'complete'}:
        return state
    state.update(session_id=session_id, source_manifest=source_manifest)
    errors=[]
    with graph_for(plan,errors=errors) as (graph, config):
        saved = graph.get_state(config)
        graph.invoke(None if saved.next and state['status'] == 'running'
                     else {'control': state}, config, durability='sync')
        result = graph.get_state(config).values['control']
    _export_projection(plan, result)
    if errors:raise errors[-1]
    if result['status'] == 'blocked' and result.get('error_message'):
        kind = ValueError if result.get('error_type') == 'ValueError' else RuntimeError
        raise kind(result['error_message'])
    return result


def decide(plan, answer):
    from .production_control import _apply_decision, _export_projection,validate_decision,sync_routes
    state = migrate(plan)
    with graph_for(plan) as (graph, config):
        saved = graph.get_state(config)
        plan.production_context=state
        try:
            if answer.get('decision')!='return':sync_routes(plan)
            restore_tasks(plan,state)
            validate_decision(plan,state,answer)
        finally:
            plan.production_context=None
        if saved.next==('human',) and any(task.error for task in saved.tasks):
            # A late filesystem/adapter failure may leave a resume value on an
            # errored task. Refresh the pure interrupt, never replay production.
            graph.update_state(config,{'control':state},as_node=state['action'])
            graph.invoke(None,config,durability='sync')
            saved=graph.get_state(config)
        if saved.next == ('human',):
            graph.invoke(Command(resume=answer), config, durability='sync')
        else:
            # Migrated checkpoints and explicit rework of completed work use
            # the same decision validator, without pretending an interrupt ran.
            plan.production_context = state
            try:
                from .production_control import sync_routes
                if answer.get('decision')!='return':sync_routes(plan)
                restore_tasks(plan,state)
                _apply_decision(plan, state, **answer)
            finally:
                state['task_results'] = [t.to_dict() for t in plan.execution_tasks]
                plan.production_context = None
            graph.update_state(config, {'control': state}, as_node='human')
        result = graph.get_state(config).values['control']
    _export_projection(plan, result)
    return result


def update(plan, state):
    """Persist an explicit non-generating command, already under the write lock."""
    from .production_control import _export_projection
    with graph_for(plan) as (graph, config):
        if state.get('status')=='waiting_for_human' and state.get('action') in ACTIONS:
            graph.update_state(config, {'control': state}, as_node=state['action'])
            # Refresh only the pure human interrupt after a metadata command.
            # Generation/rendering nodes are not replayed.
            graph.invoke(None,config,durability='sync')
        else:
            graph.update_state(config, {'control': state}, as_node='human')
    _export_projection(plan, state)
