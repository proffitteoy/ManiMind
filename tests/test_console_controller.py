import io
import json
from pathlib import Path
import subprocess
import sys
import threading

import pytest

from manimind.console_controller import ConsoleController
from manimind.execution_control import (RequestBlocked, bounded_map, progress_event, progress_scope,
                                        request_task, run_ffmpeg, run_logged_process)
from manimind.main import console_mode
from manimind.progress_model import ProgressModel, STAGES
from test_execution_control import plan, request


def controller(plan, tmp_path):
    return ConsoleController(tmp_path/'manifest.json', 'workbench-test', plan=plan)


def test_console_entry_defers_project_read_and_explains_a_missing_manifest(tmp_path, monkeypatch, capsys):
    import manimind.main as cli
    path = tmp_path/'项目.json'
    calls = []
    monkeypatch.setattr(sys, 'argv', ['manimind', 'console', str(path), '--plain'])
    monkeypatch.setattr(cli, '_build_plan_model_from_manifest', lambda _:pytest.fail('duplicate load'))
    monkeypatch.setattr('manimind.simple_console.run_console', lambda manifest, session:calls.append(manifest))
    with pytest.raises(SystemExit) as error:
        cli.main()
    assert error.value.code == 2 and '找不到项目清单' in capsys.readouterr().err
    path.write_text('{}')
    cli.main()
    assert calls == [path]


def test_status_uses_one_saved_checkpoint_for_tasks_and_estimates(plan, monkeypatch):
    from copy import deepcopy
    from manimind import production_graph as graph, production_control as control
    from test_executor_review_flow import _install_executor_stubs
    _install_executor_stubs(monkeypatch)
    control.advance(plan, 'one', 'fixture')
    original = graph.snapshot
    calls = []
    monkeypatch.setattr(graph, 'snapshot', lambda p:calls.append(p) or original(p))
    view = deepcopy(plan)
    current = control.status(plan, view=view)
    assert current['checkpoint_id'] and current['work_list']['action'] == current['next_action']
    assert len(calls) == 1
    assert plan.production_context is view.production_context is None


def test_idle_observation_reuses_validation_but_detects_changed_inputs(plan, tmp_path, monkeypatch):
    import manimind.console_controller as module
    original = module.status
    calls = []
    def status(*args, **kwargs):
        calls.append(True)
        return original(*args, **kwargs)
    monkeypatch.setattr(module, 'status', status)
    owner = controller(plan, tmp_path)
    first = owner.observe()
    assert first['model'] is not None and len(calls) == 1
    def no_read(*args, **kwargs):
        pytest.fail('unchanged observations must not reread media, versions or inputs')
    with monkeypatch.context() as patch:
        patch.setattr(Path, 'read_bytes', no_read)
        patch.setattr(Path, 'read_text', no_read)
        assert owner.observe()['model'] is None
    source = Path(plan.source_bundle.source_paths()[0])
    source.write_bytes(source.read_bytes()+b'\n')
    owner.observe()
    assert len(calls) == 2


def test_observation_tracks_humanizer_runtime_sources(plan, tmp_path, monkeypatch):
    from manimind import humanizer
    resources = tmp_path/'humanizer'
    resources.mkdir()
    source = resources/'SOURCE.json'
    source.write_text('{}', encoding='utf-8')
    monkeypatch.setattr(humanizer, 'RESOURCES', resources)
    owner = controller(plan, tmp_path)
    assert owner.observe()['model'] is not None
    assert owner.observe()['model'] is None
    source.write_text('{"version":"changed"}', encoding='utf-8')
    assert owner.observe()['model'] is not None


def test_new_events_do_not_revalidate_unchanged_production_files(plan, tmp_path, monkeypatch):
    owner = controller(plan, tmp_path)
    owner.observe()
    monkeypatch.setattr('manimind.console_controller.status', lambda *a, **k:pytest.fail('events are incremental'))
    (owner.root/'progress-events.jsonl').write_text(json.dumps({
        'kind':'operation','task':'probe','label':'新操作','event_id':'new','run_id':'run'})+'\n', encoding='utf-8')
    result = owner.observe()
    assert result['model'] is not None and len(result['model'].events) == 1


def test_reopening_unchanged_project_reuses_display_cache_but_not_command_checks(plan, tmp_path, monkeypatch):
    import manimind.console_controller as module
    original = module.status
    calls = []
    def status(*args, **kwargs):
        calls.append(True)
        return original(*args, **kwargs)
    monkeypatch.setattr(module, 'status', status)
    owner = controller(plan, tmp_path)
    owner.observe()
    reopened = controller(plan, tmp_path)
    assert reopened.observe()['current']['target_version'] == owner.model.snapshot['target_version']
    assert len(calls) == 1
    # Explicit fresh reads and production commands never consume the display cache.
    reopened.snapshot()
    assert len(calls) == 2


def test_display_cache_survives_new_session_and_unchanged_manifest_rewrite(plan, tmp_path, monkeypatch):
    import manimind.console_controller as module
    manifest = tmp_path/'manifest.json'
    manifest.write_text('{}', encoding='utf-8')
    first = ConsoleController(manifest, 'first', plan=plan)
    first.observe()
    manifest.write_text('{}', encoding='utf-8')
    original = module.status
    with monkeypatch.context() as patch:
        patch.setattr(module, 'status', lambda *a,**kw:pytest.fail('same project and inputs'))
        other = ConsoleController(manifest, 'other', plan=plan)
        other.observe()
    manifest.write_text('{"changed":true}', encoding='utf-8')
    calls = []
    monkeypatch.setattr(module,'status',lambda *a,**k:calls.append(1) or original(*a,**k))
    other.observe()
    assert calls


def test_reopening_preserves_request_ids_and_rechecks_review_policy(plan, tmp_path, monkeypatch):
    owner = controller(plan, tmp_path)
    shown = owner.observe()['current']
    owner.save_observation({**shown, 'request_results':{16:'succeeded'}})
    reopened = ConsoleController(owner.manifest, 'second', plan=plan)
    assert reopened.observe()['current']['request_results'] == {16:'succeeded'}
    monkeypatch.setenv('MANIMIND_HUMAN_REVIEW', 'essential')
    assert reopened.observe()['current']['human_review_mode'] == 'essential'


def test_idle_navigation_keeps_verified_text_and_heartbeat_is_not_a_change(plan, tmp_path, monkeypatch):
    owner = controller(plan, tmp_path)
    calls = []
    monkeypatch.setattr(owner,'stage_text',lambda part:calls.append(part) or part)
    owner.observe('final')
    owner.observe('script')
    owner.observe('final')
    assert calls.count('final') == 1
    (owner.root/'progress-events.jsonl').write_text(json.dumps(dict(kind='heartbeat',task='p',
        label='观测',event_id='h',run_id='idle'))+'\n',encoding='utf-8')
    assert owner.observe('final')['model'] is None
    assert calls.count('final') == 1


def test_edit_during_validation_cannot_be_saved_as_an_unchanged_observation(plan, tmp_path, monkeypatch):
    import manimind.console_controller as module
    original = module.status
    source = Path(plan.source_bundle.source_paths()[0])
    calls = []
    def status(*args, **kwargs):
        result = original(*args, **kwargs)
        if not calls:
            source.write_bytes(source.read_bytes()+b'\n')
        calls.append(True)
        return result
    monkeypatch.setattr(module, 'status', status)
    owner = controller(plan, tmp_path)
    owner.observe()
    owner.observe()
    owner.observe()
    assert len(calls) == 2


def test_reopening_and_browsing_every_stage_never_writes_or_executes(plan, tmp_path, monkeypatch):
    root = Path(plan.runtime_layout.project_context_dir)
    before = {str(p):p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()}
    monkeypatch.setattr('manimind.execution_control.run_logged_process', lambda *a, **k:pytest.fail('opening must not execute'))
    for _ in range(2):
        owner = controller(plan, tmp_path)
        owner.snapshot()
        for part in STAGES:
            owner.stage_text(part)
            owner.model.details(part)
    assert not (root/'request-ledger.sqlite3').exists()
    assert {str(p):p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()} == before


def test_partial_journal_and_repeated_reads_are_safe(plan, tmp_path):
    owner = controller(plan, tmp_path)
    journal = owner.root/'progress-events.jsonl'
    row = {'kind':'task', 'task':'old', 'label':'旧事件', 'event_id':'one', 'state':'started'}
    journal.write_text(json.dumps(row), encoding='utf-8')
    owner.read_events()
    assert not owner.model.events
    with journal.open('a', encoding='utf-8') as handle:
        handle.write('\n{invalid}\n')
    owner.read_events()
    owner.read_events()
    assert len(owner.model.events) == 1
    owner.snapshot()
    assert next(iter(owner.model.executions.values()))['state'] == 'interrupted'


def test_concurrent_real_ledger_events_keep_independent_requests(plan, tmp_path, monkeypatch):
    monkeypatch.setenv('MANIMIND_PROGRESS_LOG', '0')
    barrier = threading.Barrier(3)
    def worker(index):
        with progress_scope(part='facts', object_id=str(index), object_label='资料 '+str(index)):
            with request_task(plan, 'parallel-events', task_id='explore.references', stage='summarize',
                    profile='research', dependencies={'chunk':index},
                    partition={'context':'same-source', 'keys':[str(index)]}):
                progress_event('task', 'explore.references', '核对资料', state='started')
                def send():
                    barrier.wait(timeout=5)
                    return {'content':'fixture', 'usage':{'prompt_tokens':1, 'completion_tokens':1}}
                request(send, {'model':'test', 'prompt':str(index)})
                progress_event('task', 'explore.references', '核对资料', state='completed')
    bounded_map(worker, range(3), max_workers=3)
    owner = controller(plan, tmp_path)
    owner.snapshot()
    # Reopening preserves finished evidence in history, not in the live work list.
    assert owner.model.counts('facts')['objects'] == 0
    assert len(owner.model.rows('facts', include_history=True)) == 3
    requests = [r for r in owner.model.executions.values() if r['kind'] == 'request']
    assert len(requests) == 3 and all(r['state'] == 'completed' for r in requests)
    assert len({r['parent_id'] for r in requests}) == 3
    assert owner.model.counts('facts')['ready'] == 0


def test_final_view_never_presents_a_sample_as_the_final_video(plan, tmp_path):
    owner = controller(plan, tmp_path)
    sample = str(tmp_path/'sample.mp4')
    owner.model.snapshot = {'action':'samples', 'checkpoint':'storyboard', 'status':'waiting_for_human',
                            'preview':{'video':sample, 'segments':['S010'], 'producer_action':'samples'}}
    assert sample not in owner.stage_text('final')
    assert not owner.artifact_paths('final')


def test_running_script_view_uses_the_matching_candidate(plan, tmp_path, monkeypatch):
    owner = controller(plan, tmp_path)
    owner.model.snapshot = {'action':'script', 'status':'running'}
    monkeypatch.setattr('manimind.console_controller._read', lambda *a:{'full_narration':'old-committed-script'})
    monkeypatch.setattr('manimind.production_control.script_for_editing', lambda *a:{'full_narration':'new-matching-candidate'})
    assert 'new-matching-candidate' in owner.stage_text('script')
    assert 'old-committed-script' not in owner.stage_text('script')
    assert '尚未提交' in owner.stage_text('script')


def test_artifact_opening_checks_both_current_inputs_and_file_bytes(plan, tmp_path, monkeypatch):
    import hashlib
    from manimind.production_assets import version
    movie = tmp_path/'final.mp4'
    movie.write_bytes(b'valid-current-movie')
    reference = version(plan, 'preview', {'video':{'path':str(movie),'sha256':hashlib.sha256(movie.read_bytes()).hexdigest()}})
    owner = controller(plan, tmp_path)
    owner.model.snapshot = {'preview':{'producer_action':'final','input_binding':'inputs-v1'},
                            'current_versions':{'preview':reference}}
    monkeypatch.setattr('manimind.production_control.checkpoint_binding', lambda *a, **k:'inputs-v1')
    assert owner.view_path('final') == str(movie)
    monkeypatch.setattr('manimind.production_control.checkpoint_binding', lambda *a, **k:'inputs-v2')
    assert not owner.artifact_paths('final')
    monkeypatch.setattr('manimind.production_control.checkpoint_binding', lambda *a, **k:'inputs-v1')
    movie.write_bytes(b'changed')
    with pytest.raises(ValueError, match='有效文件'):
        owner.view_path('final')


def test_reopening_clears_stale_live_work_without_deleting_history(plan, tmp_path):
    owner = controller(plan, tmp_path)
    journal = owner.root/'progress-events.jsonl'
    journal.write_text(json.dumps({'kind':'task','task':'old-task','label':'旧生产任务','state':'started',
                                   'run_id':'old-run','execution_id':'old-call','part':'audio'})+'\n', encoding='utf-8')
    owner.snapshot()
    assert not owner.model.rows('audio')
    assert '旧生产任务' in owner.model.details('audio')
    assert owner.model.executions['old-call']['state'] == 'interrupted'


def test_truncated_event_file_does_not_leave_rows_from_the_replaced_log(plan, tmp_path):
    owner = controller(plan, tmp_path)
    journal = owner.root/'progress-events.jsonl'
    journal.write_text(json.dumps({'kind':'task','task':'old-task','label':'old'*100,'event_id':'reused'})+'\n', encoding='utf-8')
    owner.read_events()
    journal.write_text(json.dumps({'kind':'task','task':'new-task','label':'new','event_id':'reused'})+'\n', encoding='utf-8')
    owner.read_events()
    assert len(owner.model.events) == 1 and owner.model.events[0]['task'] == 'new-task'


def test_production_command_lifecycle_and_run_identity_survive_reopening(plan, tmp_path, monkeypatch):
    owner = controller(plan, tmp_path)
    monkeypatch.setattr('manimind.execution_control.run_logged_process', lambda command, **k:subprocess.CompletedProcess(command, 0, '', ''))
    owner.execute('run-to-review')
    first = owner.run_id
    owner.execute('run-to-review')
    assert first != owner.run_id
    reopened = controller(plan, tmp_path)
    reopened.snapshot()
    assert reopened.model.runs[first]['state'] == 'completed'
    assert reopened.model.runs[owner.run_id]['state'] == 'completed'
    assert reopened.model.run_seconds() is not None
    assert not reopened.model.rows('facts')


@pytest.mark.parametrize('complete', [False, True])
def test_delivery_opening_rejects_an_archive_changed_after_commit(plan, tmp_path, monkeypatch, complete):
    import hashlib
    from manimind.production_assets import version
    archive = tmp_path/'archive'
    archive.mkdir()
    (archive/'delivery').mkdir()
    movie = archive/'delivery/final.mp4'
    movie.write_bytes(b'current-movie')
    file_hash = hashlib.sha256(movie.read_bytes()).hexdigest()
    manifest = archive/'manifest.json'
    manifest.write_text(json.dumps({'archive_id':'archive-v1','files':[
        {'path':'delivery/final.mp4','sha256':file_hash,'bytes':movie.stat().st_size}]}), encoding='utf-8')
    reference = version(plan,'delivery',{'final_video':{'path':str(movie),'sha256':file_hash}})
    owner = controller(plan,tmp_path)
    owner.model.snapshot = {'status':'complete' if complete else 'waiting_for_human',
        'preview':{'producer_action':'final','input_binding':'inputs'},
        'current_versions':{'delivery':reference},'delivery':{'archive':{'archive_id':'archive-v1',
            'path':str(archive),'manifest':str(manifest),'manifest_sha256':hashlib.sha256(manifest.read_bytes()).hexdigest()}},
        'task_results':[{'id':'package.delivery','status':'completed'}]}
    monkeypatch.setattr('manimind.production_control.checkpoint_binding',lambda *a,**k:'inputs')
    assert owner.view_path('delivery') == str(archive.resolve())
    assert owner.view_path('delivery', 'movie') == str(movie.resolve())
    assert '已交付' in owner.stage_text('delivery')
    manifest.write_text('{}',encoding='utf-8')
    assert '已交付' not in owner.stage_text('delivery')
    with pytest.raises(ValueError,match='有效文件'):
        owner.view_path('delivery')
    with pytest.raises(ValueError,match='有效文件'):
        owner.view_path('delivery', 'movie')


def test_observing_another_console_uses_its_run_instead_of_the_last_local_run(plan, tmp_path, monkeypatch):
    owner = controller(plan,tmp_path)
    owner.run_id = 'old-local'
    owner.returncode = 7
    owner.last_stopped = True
    for run, state in [('old-local','completed'),('new-owner','started')]:
        owner.model.apply({'kind':'run','task':'production.run','label':'生产命令','run_id':run,'state':state})
    owner.model.apply({'kind':'task','task':'facts','label':'新生产任务','run_id':'new-owner','state':'started'})
    monkeypatch.setattr('manimind.console_controller.writer_active',lambda _:True)
    assert owner.snapshot()['display_run_id'] == 'new-owner'
    assert owner.returncode is None and not owner.last_stopped
    assert len(owner.model.rows('facts')) == 1


@pytest.mark.parametrize('fail', [False, True])
def test_local_scope_end_settles_resource_observations_without_claiming_an_artifact(plan, tmp_path, fail):
    def run():
        with progress_scope(part='batch', object_id='S010'):
            with request_task(plan, 'local-scope', task_id='render.S010.html', stage='dispatch',
                              profile='html', target='S010', dependencies='source'):
                progress_event('task', 'render.S010.html', '等待渲染资源', state='queued')
                progress_event('task', 'render.S010.html', '本地渲染', state='started')
                if fail:
                    raise RuntimeError('fixture render failure')
    if fail:
        with pytest.raises(RuntimeError, match='fixture render failure'):
            run()
    else:
        run()
    owner = controller(plan, tmp_path)
    owner.read_events()
    assert owner.model.rows('batch')[0]['state'] == ('failed' if fail else 'completed')
    assert owner.model.counts('batch')['active'] == owner.model.counts('batch')['ready'] == 0


def test_checkpoint_must_still_match_before_launch_or_submission(plan, tmp_path, monkeypatch):
    from manimind import production_control as control, production_graph as graph
    owner = controller(plan, tmp_path)
    control.ensure_control(plan)
    shown = owner.snapshot()
    owner.continue_command(shown)
    state = control.load_control(plan)
    state['batch_size'] += 1
    with control.project_lock(plan):
        graph.update(plan, state)
    monkeypatch.setattr('manimind.execution_control.run_logged_process', lambda *a, **k:pytest.fail('stale launch'))
    with pytest.raises(ValueError, match='stale_production_checkpoint_or_version'):
        owner.execute('run-to-review', shown=shown)
    owner.expected_snapshot = shown
    with pytest.raises(ValueError, match='stale_production_checkpoint_or_version'):
        owner.execute('run-to-review')
    with pytest.raises(ValueError, match='stale_production_checkpoint_or_version'):
        owner.submit('return', shown, checkpoint='facts', reason='需要修订')


def test_stop_keeps_ownership_until_child_has_exited_and_blocks_duplicate_start(plan, tmp_path, monkeypatch):
    owner = controller(plan, tmp_path)
    started, stopped = threading.Event(), threading.Event()
    observed = []
    def child(command, **kwargs):
        started.set()
        assert stopped.wait(5)
        observed.append((owner.running, owner.stopping, (owner.root/'stop-requested').is_file()))
        return subprocess.CompletedProcess(command, 1, '', '')
    monkeypatch.setattr('manimind.execution_control.run_logged_process', child)
    failure = []
    thread = threading.Thread(target=lambda:owner.execute('run-to-review'))
    thread.start()
    try:
        assert started.wait(5)
        with pytest.raises(RuntimeError, match='不能重复启动'):
            owner.execute('run-to-review')
        owner.request_stop()
        assert owner.running and owner.stopping
    finally:
        stopped.set()
        thread.join(5)
    assert observed == [(True, True, True)]
    assert not owner.running and not owner.stopping and owner.returncode == 1


def test_stop_requested_during_launch_is_not_cleared_as_an_old_stop(plan, tmp_path, monkeypatch):
    owner = controller(plan, tmp_path)
    marker = tmp_path/'should-not-run'
    def child(command, **kwargs):
        return run_logged_process([sys.executable, '-c', 'from pathlib import Path; import sys; Path(sys.argv[1]).touch()', str(marker)], **kwargs)
    monkeypatch.setattr('manimind.execution_control.run_logged_process', child)
    owner.request_stop(pending=True)
    with pytest.raises(RequestBlocked, match='execution_stop_requested'):
        owner.execute('run-to-review')
    assert not marker.exists() and not owner.running
    assert owner.execute('run-to-review').returncode == 0
    assert marker.exists()


def test_ffmpeg_end_with_failed_exit_never_becomes_success_or_ready(tmp_path, monkeypatch):
    from manimind import execution_control
    path = tmp_path/'events.jsonl'
    def child(command, **kwargs):
        assert command[1:4] == ['-progress', 'pipe:1', '-nostats']
        kwargs['on_output']('out_time_us=38000000\n')
        kwargs['on_output']('progress=end\n')
        return subprocess.CompletedProcess(command, 7, 'encode failed', '')
    monkeypatch.setattr(execution_control, 'run_logged_process', child)
    with progress_scope(event_path=str(path), part='final'):
        result = run_ffmpeg(['ffmpeg', '-y', 'out.mp4'], task='mux', label='音画封装', duration=140)
    model = ProgressModel()
    for line in path.read_text(encoding='utf-8').splitlines():
        model.apply(json.loads(line))
    row = model.rows('final')[0]
    assert result.returncode == 7 and row['state'] == 'failed'
    assert model.counts('final')['ready'] == 0
    measurements = [e for e in model.events if 'completed' in e]
    assert measurements[0]['completed'] == 38 and measurements[0]['total'] == 140


@pytest.mark.parametrize('input_tty,output_tty,environ,plain,panel,expected', [
    (True, True, {}, False, False, 'panel'),
    (True, True, {}, False, True, 'panel'),
    (True, True, {}, True, False, 'plain'),
    (True, True, {'NO_COLOR':''}, False, False, 'plain'),
    (True, True, {'TERM':'dumb'}, False, True, 'plain'),
    (False, True, {}, False, True, 'plain'),
    (True, False, {}, False, False, 'plain'),
])
def test_console_routing(input_tty, output_tty, environ, plain, panel, expected):
    class Stream(io.StringIO):
        def __init__(self, tty):
            super().__init__()
            self.tty = tty
        def isatty(self):return self.tty
    assert console_mode(stdin=Stream(input_tty), stdout=Stream(output_tty), environ=environ,
                        plain=plain, panel=panel) == expected


def test_manim_detector_change_invalidates_display_observation(plan, tmp_path, monkeypatch):
    import manimind.production_quality as quality
    import manimind.console_controller as module
    package = tmp_path/'policy/src/manimind'
    package.mkdir(parents=True)
    detector = package.parents[1]/'scripts/manim_layout.py'
    detector.parent.mkdir()
    detector.write_text('detector version 1', encoding='utf-8')
    monkeypatch.setattr(quality, '__file__', str(package/'production_quality.py'))
    original = module.status
    calls = []
    def checked(*args, **kwargs):
        calls.append(True)
        return original(*args, **kwargs)
    monkeypatch.setattr(module, 'status', checked)
    owner = controller(plan, tmp_path)
    owner.observe()
    owner.observe()
    assert len(calls) == 1
    detector.write_text('detector version 2 with changed geometry rules', encoding='utf-8')
    owner.observe()
    assert len(calls) == 2
