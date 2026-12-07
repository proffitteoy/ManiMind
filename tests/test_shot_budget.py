"""Shot allowances survive actual ledger recovery rather than worker cache identity."""
from pathlib import Path
import json
import os
import pickle
import sqlite3
import subprocess
import sys

import pytest

from manimind.execution_control import RequestBlocked, current_task, execute_request, request_task
from manimind.failure import failure_summary
from manimind.shot_budget import lineage, record, summary
from test_execution_control import plan, scope, request, prices
from test_agent_harness import worker, run, install, call, happy, sha


def policy(plan, **limits):
    path = Path(plan.runtime_layout.project_context_dir)/'execution-policy.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    value = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}
    value['shot_budget'] = {'default': limits}
    path.write_text(json.dumps(value), encoding='utf-8')


def root(plan):
    return Path(plan.runtime_layout.project_context_dir)


def test_lineage_budget_survives_model_session_candidate_and_epoch_changes(plan):
    policy(plan, max_outer_calls=2, soft_outer_calls=2)
    identities = []
    for index in range(2):
        with scope(plan, dep={'candidate': index, 'production_epoch': index}, session=str(index)):
            result = request(lambda: {'usage': {'input_tokens': 12, 'output_tokens': 3}},
                             {'model': 'model-'+str(index), 'prompt': str(index)})
            identities.append(result['_control']['work_lineage_id'])
    assert identities[0] == identities[1]
    assert result['_control']['shot_budget_warning'] == 'soft_outer_calls'
    with scope(plan, dep='new epoch and code', session='restarted'):
        with pytest.raises(RequestBlocked, match='shot_budget_exceeded:outer_calls') as caught:
            request(lambda: pytest.fail('new model cannot reset spent allowance'), {'model': 'third'})
    data = summary(root(plan), 's1')
    assert data['counts']['outer_calls'] == 2
    assert data['token_usage'] == {'input_tokens': 24, 'output_tokens': 6}
    assert data['unknown_cost_attempts'] == 2
    assert data['unobserved_transport_calls'] == 2
    assert data['progress']['last_stop_reason'] == 'shot_budget_exceeded:outer_calls'
    assert caught.value.metadata['failure_scope'] == 'shot'


def test_review_calls_charge_the_original_shot_without_changing_admission_target(plan):
    policy(plan, max_outer_calls=1)
    with scope(plan):
        request(lambda: {'value': 'candidate'})
    with request_task(plan, 'review', task_id='review.shot', stage='review', profile='visual_audit',
                      dependencies='same shot', recipe='visual-unit-review', lineage_target='s1'):
        assert current_task()['identity']['target'] == ''
        with pytest.raises(RequestBlocked, match='shot_budget_exceeded:outer_calls'):
            request(lambda: pytest.fail('review uses the existing shot allowance'))


def test_nested_review_inherits_owning_shot_and_audio_is_not_a_shot(plan):
    with scope(plan):
        before = lineage(current_task())
        with request_task(plan, 'review', task_id='review.shot', stage='review', profile='audit', dependencies='review'):
            assert lineage(current_task()) == before
    with request_task(plan, 'audio', task_id='audio.complete', stage='plan', profile='tts', target='audio', dependencies='sound'):
        assert lineage(current_task()) == (None, None)
        with request_task(plan, 'audit', task_id='audio.audit', stage='review', profile='audit', dependencies='sound'):
            assert lineage(current_task()) == (None, None)
    with scope(plan):
        with request_task(plan, 'two', task_id='render.s2.manim', stage='dispatch', profile='manim',
                          target='s2', dependencies='other shot'):
            assert lineage(current_task())[1] == 's2'


def test_response_reuse_does_not_spend_exhausted_allowance(plan):
    policy(plan, max_outer_calls=1)
    with scope(plan):
        expected = request(lambda: {'value': 'saved'})
    with scope(plan, session='reopened'):
        reused = request(lambda: pytest.fail('response reuse must not send'))
    assert reused['value'] == expected['value']
    assert reused['_control']['cache_hit']
    assert summary(root(plan), 's1')['counts']['outer_calls'] == 1


def test_no_policy_keeps_existing_jobs_unbounded_and_summary_is_read_only(plan):
    missing = root(plan)/'request-ledger.sqlite3'
    assert summary(root(plan), 's1')['counts']['outer_calls'] == 0
    assert not missing.exists()
    for index in range(4):
        with scope(plan, str(index)):
            request(lambda: {'value': 'returned'})
    assert summary(root(plan), 's1')['counts']['outer_calls'] == 4


def test_existing_attempts_are_imported_when_lineage_tables_are_missing(plan):
    for index in range(2):
        with scope(plan, str(index)):
            request(lambda: {'value': 'legacy'})
    with sqlite3.connect(root(plan)/'request-ledger.sqlite3') as db:
        for table in ('shot_attempts', 'shot_events', 'shot_lineages'):
            db.execute('DROP TABLE '+table)
    before = (root(plan)/'request-ledger.sqlite3').read_bytes()
    legacy = summary(root(plan), 's1')
    assert legacy['counts']['outer_calls'] == 2
    assert legacy['counts']['model_decisions'] is None and legacy['unmetered_history']
    assert (root(plan)/'request-ledger.sqlite3').read_bytes() == before
    policy(plan, max_outer_calls=2)
    with scope(plan, 'new renderer'):
        with pytest.raises(RequestBlocked, match='shot_budget_exceeded:outer_calls'):
            request(lambda: pytest.fail('legacy attempt count is not zero'))
    assert summary(root(plan), 's1')['counts']['outer_calls'] == 2


def test_completed_allowance_survives_a_real_process_restart(plan, tmp_path):
    policy(plan, max_outer_calls=1)
    snapshot = tmp_path/'shot-plan.pickle'
    snapshot.write_bytes(pickle.dumps(plan))
    child = '''
import pickle, sys
from manimind.execution_control import execute_request, request_task, RequestBlocked
with open(sys.argv[1], 'rb') as handle:
    plan = pickle.load(handle)
with request_task(plan, sys.argv[2], task_id='render.s1.html', stage='dispatch',
                  profile='html', target='s1', dependencies=sys.argv[2]):
    try:
        execute_request(payload={'model':sys.argv[2]}, route='worker',
                        endpoint='https://fixture.test/v1/chat/completions',
                        send=lambda:{'usage':{'input_tokens':10,'output_tokens':2}})
    except RequestBlocked as error:
        assert str(error)=='shot_budget_exceeded:outer_calls'
        raise SystemExit(27)
'''
    environment = os.environ.copy()
    environment['PYTHONPATH'] = os.pathsep.join([str(Path(__file__).resolve().parents[1]/'src'),
                                                environment.get('PYTHONPATH', '')])
    first = subprocess.run([sys.executable, '-c', child, str(snapshot), 'first'], env=environment,
                           capture_output=True, text=True, timeout=20)
    second = subprocess.run([sys.executable, '-c', child, str(snapshot), 'new-model-and-process'], env=environment,
                            capture_output=True, text=True, timeout=20)
    assert first.returncode == 0, first.stderr
    assert second.returncode == 27, second.stderr
    assert summary(root(plan), 's1')['counts']['outer_calls'] == 1


def test_unmetered_legacy_decisions_are_not_filled_with_zero(plan):
    with scope(plan):
        request(lambda: {'value': 'legacy'})
    with sqlite3.connect(root(plan)/'request-ledger.sqlite3') as db:
        for table in ('shot_attempts', 'shot_events', 'shot_lineages'):
            db.execute('DROP TABLE '+table)
    policy(plan, max_model_decisions=4)
    with scope(plan, 'changed'):
        with pytest.raises(RequestBlocked, match='shot_budget_has_unmetered_history:model_decisions'):
            request(lambda: pytest.fail('old decision count is not known'))


def test_unknown_result_keeps_slot_and_unknown_cost(plan):
    policy(plan, max_outer_calls=1)
    with scope(plan):
        with pytest.raises(ConnectionResetError):
            request(lambda: (_ for _ in ()).throw(ConnectionResetError('lost reply')))
    data = summary(root(plan), 's1')
    assert data['counts']['outer_calls'] == 1
    assert data['unknown_cost_attempts'] == data['unknown_usage_attempts'] == 1
    with scope(plan, 'new model'):
        with pytest.raises(RequestBlocked, match='request_result_unknown'):
            request(lambda: pytest.fail('unknown request cannot be resent'))


def test_cost_budget_is_cumulative_and_unknown_history_is_not_free(plan):
    prices(plan)
    policy(plan, budget={'amount': .1, 'currency': 'CNY'})
    with scope(plan):
        request(lambda: {'usage': {'prompt_tokens': 80000, 'completion_tokens': 10000, 'prompt_cache_hit_tokens': 0}})
    with scope(plan, 'next candidate'):
        with pytest.raises(RequestBlocked, match='shot_budget_exceeded:cost'):
            request(lambda: pytest.fail('spent monetary allowance persists'))
    assert summary(root(plan), 's1')['known_cost']['CNY'] == pytest.approx(.1)


def test_new_monetary_policy_does_not_treat_old_unknown_cost_as_zero(plan):
    with scope(plan):
        request(lambda: {'value': 'unpriced response'})
    prices(plan)
    policy(plan, budget={'amount': 1, 'currency': 'CNY'})
    with scope(plan, 'next candidate'):
        with pytest.raises(RequestBlocked, match='shot_budget_currency_mismatch|shot_budget_has_unpriced_history'):
            request(lambda: pytest.fail('unknown history is not a zero bill'))


def test_execs_and_logical_decisions_are_distinct_and_network_is_unobserved(plan):
    policy(plan, max_exec_calls=2)
    with scope(plan):
        for index in range(2):
            execute_request(payload={'model': 'cli', 'prompt': str(index)}, route='worker',
                endpoint='codex-cli://fixture/exec', send=lambda: {'value': 'reply'}, observation_level='exec')
        with pytest.raises(RequestBlocked, match='shot_budget_exceeded:exec_calls'):
            execute_request(payload={'model': 'cli', 'prompt': 'third'}, route='worker',
                endpoint='codex-cli://fixture/exec', send=lambda: pytest.fail('exec cap'), observation_level='exec')
    data = summary(root(plan), 's1')
    assert data['counts']['exec_calls'] == data['counts']['outer_calls'] == 2
    assert data['counts']['transport_attempts'] == 0 and data['unobserved_transport_calls'] == 2


def test_true_network_cap_requires_network_observation(plan):
    policy(plan, max_transport_attempts=2)
    with scope(plan):
        with pytest.raises(RequestBlocked, match='shot_budget_requires_transport_observation'):
            execute_request(payload={'model': 'cli'}, route='worker', endpoint='codex-cli://fixture/exec',
                            send=lambda: pytest.fail('an exec may contain several hidden requests'))


def test_budget_is_per_shot_and_target_override_is_explicit(plan):
    policy(plan, max_outer_calls=1)
    path = root(plan)/'execution-policy.json'
    value = json.loads(path.read_text())
    value['shot_budget']['targets'] = {'s2': {'max_outer_calls': 2}}
    path.write_text(json.dumps(value))
    with scope(plan):
        request(lambda: {'value': 'shot one'})
    for index in range(2):
        with request_task(plan, str(index), task_id='render.s2.manim', stage='dispatch', profile='manim',
                          target='s2', dependencies=str(index)):
            request(lambda: {'value': 'shot two'})
    assert summary(root(plan), 's1')['counts']['outer_calls'] == 1
    assert summary(root(plan), 's2')['counts']['outer_calls'] == 2


def test_read_only_agent_loop_stops_before_more_decisions_and_survives_resume(worker, monkeypatch):
    policy(worker['plan'], max_no_progress_decisions=2)
    model = install(monkeypatch, [call('read_source', identity='read-one'),
                                 call('read_source', identity='read-two')])
    with pytest.raises(RequestBlocked, match='shot_no_progress_limit'):
        run(worker)
    assert model.cursor == 2
    model = install(monkeypatch, [])
    with pytest.raises(RequestBlocked, match='shot_no_progress_limit'):
        run(worker, session='restarted')
    data = summary(root(worker['plan']), 's2')
    assert model.cursor == 0 and data['counts']['model_decisions'] == 2
    assert data['progress']['last_stop_reason'] == 'shot_no_progress_limit'


def test_source_hash_churn_does_not_reset_no_progress(worker, monkeypatch):
    policy(worker['plan'], max_no_progress_decisions=2)
    replies = [call('write_source', {'content': 'a'}),
               call('patch_source', {'expected_sha256': sha('a'), 'old': 'a', 'new': 'b'}, 'patch-b'),
               call('patch_source', {'expected_sha256': sha('b'), 'old': 'b', 'new': 'c'}, 'patch-c')]
    model = install(monkeypatch, replies)
    with pytest.raises(RequestBlocked, match='shot_no_progress_limit'):
        run(worker)
    assert model.cursor == 3
    assert summary(root(worker['plan']), 's2')['progress']['streak'] == 2


def test_resolved_constraints_advance_but_rotating_errors_and_reads_do_not(plan):
    policy(plan, max_no_progress_decisions=2)
    with scope(plan):
        s = current_task()
        record(s, 'issues-ab', 'progress', issues=('source', ['missing-head', 'missing-chart']))
        record(s, 'd1', 'model_decisions')
        record(s, 'd2', 'model_decisions')
        record(s, 'issues-a', 'progress', issues=('source', ['missing-head']))
        assert summary(root(plan), 's1')['progress']['streak'] == 0
        record(s, 'd3', 'model_decisions')
        record(s, 'different-error', 'progress', issues=('source', ['bad-css']))
        record(s, 'read-success', 'progress')
        record(s, 'd4', 'model_decisions')
        with pytest.raises(RequestBlocked, match='shot_no_progress_limit'):
            record(s, 'd5', 'model_decisions')


def test_successful_stages_allow_normal_agent_completion_and_evaluation_is_counted(worker, monkeypatch):
    policy(worker['plan'], max_no_progress_decisions=2, max_candidate_evaluations=1)
    install(monkeypatch, happy())
    text, _ = run(worker)
    assert text == 'good'
    data = summary(root(worker['plan']), 's2')
    assert data['counts']['candidate_evaluations'] == 1
    assert data['progress']['stage'] == 4
    run(worker)
    assert summary(root(worker['plan']), 's2')['counts']['candidate_evaluations'] == 1


def test_summary_explains_persistent_stop_and_scope(plan):
    policy(plan, max_outer_calls=1)
    with scope(plan):
        request(lambda: {'value': 'one'})
    with scope(plan, 'two'):
        with pytest.raises(RequestBlocked) as caught:
            request(lambda: pytest.fail('cap'))
    shown = failure_summary(caught.value)
    assert shown['failure_scope'] == 'shot'
    assert '镜头' in shown['message'] and '重启' in shown['next_step']


def test_dispatch_cannot_change_its_lineage_to_escape_an_existing_allowance(plan):
    with pytest.raises(RequestBlocked, match='shot_lineage_target_mismatch'):
        with request_task(plan, 'one', task_id='render.s1.html', stage='dispatch', profile='html',
                          target='s1', dependencies='fixed', lineage_target='s2'):
            pytest.fail('a worker owns its declared target')


def test_invalid_token_usage_remains_unknown_in_shot_summary(plan):
    from manimind.production_metrics import request_measurements
    with scope(plan):
        request(lambda: {'usage': {'input_tokens': 10, 'output_tokens': 3, 'reasoning_tokens': 9}})
    with sqlite3.connect(root(plan)/'request-ledger.sqlite3') as db:
        db.row_factory = sqlite3.Row
        attempts = [dict(row) for row in db.execute('SELECT * FROM attempts')]
    assert json.loads(attempts[0]['usage'])['valid'] is False
    shot = summary(root(plan), 's1')
    assert shot['token_usage'] == {}
    assert shot['unknown_usage_attempts'] == request_measurements(attempts)['unknown_usage_attempts'] == 1
