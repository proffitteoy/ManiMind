"""Operator reconciliation preserves request identity, accounting and production gates."""
import hashlib
import json
from pathlib import Path
import sqlite3

import pytest

from test_execution_control import plan, scope
from manimind import execution_control as control
from manimind import production_control as production
from manimind.runtime_store import _write_json


ENDPOINT = 'https://channel.test/v1/chat/completions'


def payload(wire='chat_completions'):
    return {'model': 'test', 'messages' if wire == 'chat_completions' else 'input':
            [{'role': 'user', 'content': 'same original task'}]}


def provider_response(wire='chat_completions'):
    usage = {'prompt_tokens': 10, 'completion_tokens': 4, 'prompt_cache_hit_tokens': 0}
    if wire == 'chat_completions':
        return {'id': 'provider-request-1', 'choices': [{'message': {'role': 'assistant', 'content': 'received'}}],
                'usage': usage}
    return {'id': 'provider-request-1', 'status': 'completed', 'output': [
        {'type': 'message', 'content': [{'type': 'output_text', 'text': 'received'}]}], 'usage': usage}


def send_request(plan, send, *, wire='chat_completions', session='origin'):
    with scope(plan, session=session):
        return control.execute_request(payload=payload(wire), route='worker', endpoint=ENDPOINT, send=send)


def unknown(plan, *, wire='chat_completions'):
    calls = []

    def uncertain():
        calls.append(1)
        raise TimeoutError('fixture received no confirmed result')

    with pytest.raises(TimeoutError):
        send_request(plan, uncertain, wire=wire)
    assert calls == [1]
    return control.pending_requests(plan)[0]


def decision(pending, resolution='not_executed', **extra):
    return {key: pending[key] for key in ('attempt_id', 'operation_id', 'request_hash')} | {
        'resolution': resolution, 'evidence': 'Operator checked the original provider request record.', **extra}


def reconcile(plan, data):
    with production.project_lock(plan):
        return control.reconcile_request(plan, 'operator-review', **data)


def rows(plan):
    with sqlite3.connect(Path(plan.runtime_layout.project_context_dir) / 'request-ledger.sqlite3') as db:
        db.row_factory = sqlite3.Row
        return [dict(row) for row in db.execute('SELECT * FROM attempts ORDER BY id')]


def submit(plan, data, current=None):
    current = current or production.status(plan)
    return production.command(plan, action='reconcile_request', checkpoint_id=current['checkpoint_id'],
                              target_version=current['target_version'], session_id='operator-review', **data)


def test_pending_read_does_not_create_a_ledger_or_graph(plan):
    root = Path(plan.runtime_layout.project_context_dir)
    assert control.pending_requests(plan) == []
    assert not (root / 'request-ledger.sqlite3').exists()
    assert not (root / 'production-state.sqlite3').exists()


def test_cli_exec_can_reconcile_its_normalized_choices_without_accepting_responses(plan):
    with scope(plan):
        with pytest.raises(TimeoutError):
            control.execute_request(payload={'model':'one','messages':[]},route='worker',
                endpoint='codex-cli://fixture/exec',observation_level='exec',
                send=lambda:(_ for _ in ()).throw(TimeoutError('lost process result')))
    pending=control.pending_requests(plan)[0]
    with pytest.raises(ValueError,match='wire_api_mismatch'):
        reconcile(plan,decision(pending,'response_received',response=provider_response('responses')))
    result=reconcile(plan,decision(pending,'response_received',response=provider_response()))
    assert result['result_status']=='succeeded'
    assert rows(plan)[0]['cost'] is None


def test_response_cost_and_provider_settlement_remain_separate(plan):
    root=Path(plan.runtime_layout.project_context_dir)
    _write_json(root/'execution-policy.json', {'prices':{ENDPOINT+'|worker|test':{
        'input_per_million':1,'cached_input_per_million':.1,'output_per_million':2,'currency':'CNY'}}})
    pending=unknown(plan)
    reconcile(plan,decision(pending,'response_received',response=provider_response()))
    calculated=rows(plan)[0]['cost']
    assert calculated is not None
    reconcile(plan,decision(pending,'settle_cost',settlement={'cost':.02,'currency':'CNY'}))
    summary=control.ledger_summary(root)
    assert summary['calculated_cost']=={'CNY':calculated}
    assert summary['provider_settled_cost']=={'CNY':.02}
    assert summary['pending_settlement_attempts']==0 and summary['sends']==1


@pytest.mark.parametrize('details', ['input_tokens_details', 'output_tokens_details',
                                  'prompt_tokens_details', 'completion_tokens_details'])
def test_bad_provider_usage_details_do_not_settle_an_unknown_request(plan, details):
    pending = unknown(plan)
    received = provider_response()
    received['usage'][details] = 'invalid provider details'
    before = rows(plan)
    with pytest.raises(ValueError, match='reconciliation_provider_usage_invalid'):
        submit(plan, decision(pending, 'response_received', response=received))
    assert rows(plan) == before
    assert control.pending_requests(plan) == [pending]


def test_unknown_still_blocks_ordinary_continue_and_preserves_send(plan):
    pending = unknown(plan)
    with pytest.raises(control.RequestBlocked, match='request_result_unknown'):
        send_request(plan, lambda: pytest.fail('unknown must not send again'), session='reopened')
    current = production.status(plan)
    assert 'reconcile_request' in current['available_actions']
    assert current['pending_requests'] == [pending]
    assert current['costs']['sends'] == 1 and current['costs']['unresolved_sends'] == 1


@pytest.mark.parametrize('change,error', [
    ({'attempt_id': 999}, 'binding_mismatch'),
    ({'operation_id': 'different'}, 'binding_mismatch'),
    ({'request_hash': 'different'}, 'binding_mismatch'),
    ({'evidence': ' '}, 'evidence_required'),
    ({'resolution': 'retry_authorized'}, 'duplicate_cost_confirmation'),
    ({'resolution': 'erase_history'}, 'resolution_invalid'),
    ({'resolution': 'response_received', 'response': {'error': {'message': 'bad'}}}, 'provider_response'),
    ({'resolution': 'response_received', 'response': {'choices': []}}, 'provider_response_invalid'),
])
def test_invalid_operator_decisions_do_not_release_unknown(plan, change, error):
    pending = unknown(plan)
    before = rows(plan)
    with pytest.raises(ValueError, match=error):
        reconcile(plan, decision(pending) | change)
    assert rows(plan) == before
    assert control.pending_requests(plan) == [pending]


@pytest.mark.parametrize('wire', ['chat_completions', 'responses'])
def test_received_response_reuses_exact_original_request_and_original_pricing(plan, wire):
    root = Path(plan.runtime_layout.project_context_dir)
    rate = {'input_per_million': 1, 'output_per_million': 2, 'currency': 'CNY'}
    policy = {'prices': {ENDPOINT + '|worker|test': rate}}
    _write_json(root / 'execution-policy.json', policy)
    pending = unknown(plan, wire=wire)
    policy['prices'][ENDPOINT + '|worker|test']['output_per_million'] = 2000
    _write_json(root / 'execution-policy.json', policy)
    result = reconcile(plan, decision(pending, 'response_received', response=provider_response(wire)))
    assert result['result_status'] == 'succeeded'
    evidence = result['reference']
    assert Path(evidence['path']).is_relative_to(Path(plan.runtime_layout.session_context_root))
    assert evidence['sha256'] == hashlib.sha256(Path(evidence['path']).read_bytes()).hexdigest()
    received = send_request(plan, lambda: pytest.fail('received response must not be purchased twice'),
                            wire=wire, session='new-console')
    assert received['id'] == 'provider-request-1'
    assert received['_control']['cache_hit'] and received['_control']['new_sends'] == 0
    assert received['_control']['usage']['output_tokens'] == 4
    ledger = control.ledger_summary(root)
    assert ledger['sends'] == 1 and ledger['unresolved_sends'] == 0
    assert ledger['known_cost']['CNY'] == pytest.approx(18 / 1_000_000)
    assert ledger['token_usage']['input_tokens'] == 10


def test_wrong_protocol_does_not_release_a_known_wire_request(plan):
    pending = unknown(plan)
    with pytest.raises(ValueError, match='wire_api_mismatch'):
        reconcile(plan, decision(pending, 'response_received', response=provider_response('responses')))
    assert control.pending_requests(plan) == [pending]


@pytest.mark.parametrize('resolution', ['not_executed', 'retry_authorized'])
def test_explicit_decision_allows_next_send_without_deleting_old_usage_or_reservation(plan, resolution):
    root = Path(plan.runtime_layout.project_context_dir)
    _write_json(root / 'execution-policy.json', {'profiles': {'html': {'output_tokens': 100}}, 'prices': {
        ENDPOINT + '|worker|test': {'input_per_million': 1, 'output_per_million': 2, 'currency': 'CNY'}}})
    pending = unknown(plan)
    original = rows(plan)[0]
    assert original['reservation'] > 0
    reconcile(plan, decision(pending, resolution, accept_duplicate_cost=resolution == 'retry_authorized'))
    send_request(plan, lambda: provider_response(), session='new-console')
    attempts = rows(plan)
    assert len(attempts) == 2 and attempts[0]['id'] == original['id']
    assert attempts[0]['status'] == resolution and attempts[0]['cost'] is None
    assert attempts[0]['reservation'] == original['reservation']
    assert attempts[1]['status'] == 'succeeded'
    summary = control.ledger_summary(root)
    assert summary['sends'] == 2 and summary['unknown_cost_attempts'] == 1
    assert summary['reserved_unknown']['CNY'] == original['reservation']


def test_legacy_unknown_without_metadata_can_be_reconciled_with_explicit_settlement(plan):
    pending = unknown(plan)
    with sqlite3.connect(Path(plan.runtime_layout.project_context_dir) / 'request-ledger.sqlite3') as db:
        db.execute("UPDATE attempts SET metadata=NULL,status='sent'")
    reconcile(plan, decision(pending, settlement={'cost': 0.02, 'currency': 'CNY'}))
    assert control.pending_requests(plan) == []
    assert rows(plan)[0]['cost'] == 0.02
    assert control.ledger_summary(Path(plan.runtime_layout.project_context_dir))['sends'] == 1


def test_retry_authorization_does_not_release_the_original_budget_reservation(plan):
    root = Path(plan.runtime_layout.project_context_dir)
    policy = {'profiles': {'html': {'output_tokens': 100}}, 'prices': {
        ENDPOINT + '|worker|test': {'input_per_million': 1, 'output_per_million': 2, 'currency': 'CNY'}}}
    _write_json(root / 'execution-policy.json', policy)
    pending = unknown(plan)
    reserved = rows(plan)[0]['reservation']
    policy['budget'] = {'amount': reserved * 1.5, 'currency': 'CNY'}
    _write_json(root / 'execution-policy.json', policy)
    reconcile(plan, decision(pending, 'retry_authorized', accept_duplicate_cost=True))
    with pytest.raises(control.RequestBlocked, match='project_budget_exceeded'):
        send_request(plan, lambda: pytest.fail('retry permission must not bypass budget'))
    assert len(rows(plan)) == 1 and rows(plan)[0]['reservation'] == reserved


def test_retry_authorization_keeps_known_partial_usage_and_cost(plan):
    pending = unknown(plan)
    usage = {'input_tokens': 50, 'output_tokens': 7, 'valid': True}
    with sqlite3.connect(Path(plan.runtime_layout.project_context_dir) / 'request-ledger.sqlite3') as db:
        db.execute('UPDATE attempts SET usage=?,cost=?,currency=?', (json.dumps(usage), 0.03, 'CNY'))
    reconcile(plan, decision(pending, 'retry_authorized', accept_duplicate_cost=True))
    recorded = rows(plan)[0]
    assert recorded['cost'] == 0.03 and json.loads(recorded['usage']) == usage
    summary = control.ledger_summary(Path(plan.runtime_layout.project_context_dir))
    assert summary['known_cost']['CNY'] == 0.03 and summary['token_usage']['output_tokens'] == 7


def test_operator_settlement_cannot_change_the_attempt_currency(plan):
    root = Path(plan.runtime_layout.project_context_dir)
    _write_json(root / 'execution-policy.json', {'prices': {
        ENDPOINT + '|worker|test': {'input_per_million': 1, 'output_per_million': 2, 'currency': 'CNY'}}})
    pending = unknown(plan)
    original = rows(plan)
    with pytest.raises(ValueError, match='currency_mismatch'):
        reconcile(plan, decision(pending, settlement={'cost': 0.01, 'currency': 'USD'}))
    assert rows(plan) == original and control.pending_requests(plan) == [pending]


def test_received_response_does_not_replace_an_existing_known_bill_with_an_estimate(plan):
    root = Path(plan.runtime_layout.project_context_dir)
    _write_json(root / 'execution-policy.json', {'prices': {
        ENDPOINT + '|worker|test': {'input_per_million': 1, 'output_per_million': 2, 'currency': 'CNY'}}})
    pending = unknown(plan)
    with sqlite3.connect(root / 'request-ledger.sqlite3') as db:
        db.execute('UPDATE attempts SET cost=?,currency=?', (0.03, 'CNY'))
    reconcile(plan, decision(pending, 'response_received', response=provider_response()))
    assert rows(plan)[0]['cost'] == 0.03
    assert control.ledger_summary(root)['known_cost']['CNY'] == 0.03


def test_later_bill_settlement_preserves_execution_decision_and_releases_budget(plan):
    root = Path(plan.runtime_layout.project_context_dir)
    policy = {'profiles': {'html': {'output_tokens': 100}}, 'prices': {
        ENDPOINT + '|worker|test': {'input_per_million': 1, 'output_per_million': 2, 'currency': 'CNY'}}}
    _write_json(root / 'execution-policy.json', policy)
    pending = unknown(plan)
    reserved = rows(plan)[0]['reservation']
    policy['budget'] = {'amount': reserved * 1.5, 'currency': 'CNY'}
    _write_json(root / 'execution-policy.json', policy)
    execution = reconcile(plan, decision(pending))
    with pytest.raises(control.RequestBlocked, match='project_budget_exceeded'):
        send_request(plan, lambda: pytest.fail('unknown cost must retain its reservation'))
    bill = decision(pending, 'settle_cost', settlement={'cost': 0, 'currency': 'CNY'})
    recorded = reconcile(plan, bill)
    assert rows(plan)[0]['status'] == 'not_executed' and rows(plan)[0]['cost'] == 0
    assert Path(execution['reference']['path']).is_file()
    assert recorded != execution and reconcile(plan, bill) == recorded
    with sqlite3.connect(root / 'request-ledger.sqlite3') as db:
        assert db.execute('SELECT count(*) FROM request_reconciliations').fetchone()[0] == 2
    assert not production.status(plan)['unsettled_requests']
    send_request(plan, lambda: provider_response(), session='after-confirmed-bill')
    assert control.ledger_summary(root)['sends'] == 2


def test_cost_only_settlement_does_not_release_an_unresolved_execution(plan):
    pending = unknown(plan)
    reconcile(plan, decision(pending, 'settle_cost', settlement={'cost': 0, 'currency': 'CNY'}))
    remaining = control.pending_requests(plan)
    assert rows(plan)[0]['status'] == 'unknown' and len(remaining) == 1
    assert {key: remaining[0][key] for key in ('attempt_id', 'operation_id', 'request_hash', 'status')} == {
        key: pending[key] for key in ('attempt_id', 'operation_id', 'request_hash', 'status')}
    with pytest.raises(control.RequestBlocked, match='request_result_unknown'):
        send_request(plan, lambda: pytest.fail('billing cannot confirm request execution'))


def test_known_historical_bill_needs_no_original_reservation_for_a_new_budgeted_request(plan):
    root = Path(plan.runtime_layout.project_context_dir)
    pending = unknown(plan)
    assert rows(plan)[0]['reservation'] is None
    reconcile(plan, decision(pending))
    reconcile(plan, decision(pending, 'settle_cost', settlement={'cost': 0.02, 'currency': 'CNY'}))
    settled = rows(plan)[0]
    assert settled['cost'] == 0.02 and settled['currency'] == 'CNY' and settled['reservation'] is None
    _write_json(root / 'execution-policy.json', {
        'profiles': {'html': {'output_tokens': 100}},
        'prices': {ENDPOINT + '|worker|test': {
            'input_per_million': 1, 'output_per_million': 2, 'currency': 'CNY'}},
        'budget': {'amount': 1, 'currency': 'CNY'}})
    calls = []

    def send():
        calls.append(1)
        return provider_response()

    result = send_request(plan, send, session='after-priced-policy')
    assert calls == [1] and result['_control']['new_sends'] == 1
    summary = control.ledger_summary(root)
    assert summary['sends'] == 2 and summary['known_cost']['CNY'] == pytest.approx(0.02 + 18 / 1_000_000)


def test_same_decision_is_idempotent_but_a_different_decision_is_rejected(plan):
    pending = unknown(plan)
    data = decision(pending)
    first = reconcile(plan, data)
    before = rows(plan)
    assert reconcile(plan, data) == first
    assert rows(plan) == before
    assert len(list(Path(plan.runtime_layout.session_context_root).rglob('request-reconciliations/*.json'))) == 1
    with pytest.raises(ValueError, match='already_recorded'):
        reconcile(plan, data | {'evidence': 'A different operator decision.'})
    assert rows(plan) == before


def test_public_command_can_retry_the_same_decision_after_its_response_is_lost(plan):
    pending = unknown(plan)
    data = decision(pending)
    current = production.status(plan)
    first = submit(plan, data, current)
    second = submit(plan, data, current)
    assert first['costs'] == second['costs']
    assert not second['pending_requests']
    assert not (Path(plan.runtime_layout.project_context_dir) / 'production-state.sqlite3').exists()


def test_repeated_decision_does_not_accept_tampered_audit_evidence(plan):
    pending = unknown(plan)
    data = decision(pending)
    recorded = reconcile(plan, data)
    Path(recorded['reference']['path']).write_text('{}', encoding='utf-8')
    with pytest.raises(ValueError, match='evidence_changed'):
        reconcile(plan, data)


@pytest.mark.parametrize('bad', [None, 'text', 1])
def test_malformed_choice_items_are_rejected_as_operator_input(plan, bad):
    pending = unknown(plan)
    response = {'choices': [bad]}
    with pytest.raises(ValueError, match='provider_response_invalid'):
        reconcile(plan, decision(pending, 'response_received', response=response))
    assert control.pending_requests(plan) == [pending]


@pytest.mark.parametrize('response', [
    {'choices': [{'message': {'content': 42}}]},
    {'choices': [{'message': {'content': {'unexpected': 'object'}}}]},
    {'output': [None]},
    {'output': ['not a response item']},
])
def test_unusable_provider_response_cannot_poison_the_success_cache(plan, response):
    pending = unknown(plan, wire='responses' if 'output' in response else 'chat_completions')
    before = rows(plan)
    with pytest.raises(ValueError, match='provider_response_invalid'):
        reconcile(plan, decision(pending, 'response_received', response=response))
    assert rows(plan) == before and control.pending_requests(plan) == [pending]


def test_stale_graph_checkpoint_does_not_touch_the_ledger(plan):
    from manimind import production_graph as graph
    pending = unknown(plan)
    with production.project_lock(plan):
        state = graph.migrate(plan)
    stale = production.status(plan)
    with production.project_lock(plan):
        graph.update(plan, state | {'error': 'new checkpoint'})
    before = rows(plan)
    with pytest.raises(ValueError, match='stale_production_checkpoint_or_version'):
        submit(plan, decision(pending), stale)
    assert rows(plan) == before


def test_an_active_project_writer_prevents_operator_reconciliation(plan):
    pending = unknown(plan)
    current = production.status(plan)
    with production.project_lock(plan):
        with pytest.raises(RuntimeError, match='project_execution_in_progress'):
            submit(plan, decision(pending), current)
    assert control.pending_requests(plan) == [pending]


def test_combined_release_only_with_explicit_confirmation(plan):
    from manimind import request_admission
    import os
    shared = Path(os.environ['MANIMIND_REQUEST_ADMISSION_PATH'])
    pending = unknown(plan)
    data = decision(pending, 'retry_authorized', release_shared_capacity=True)
    with pytest.raises(ValueError, match='duplicate_cost_confirmation_required'):
        submit(plan, data)
    assert request_admission.status(shared)['leases'][0]['state'] == 'unknown'
    result = submit(plan, dict(data, accept_duplicate_cost=True))
    assert request_admission.status(shared)['leases'][0]['state'] == 'released_unknown'
    assert result['costs']['sends'] == result['costs']['unknown_cost_attempts'] == 1
    assert result['approvals'] == []

def test_actual_api_core_reconciles_without_starting_production_or_approval(plan, monkeypatch):
    pytest.importorskip('fastapi')
    from backend.api import common, execution
    pending = unknown(plan)
    monkeypatch.setattr(common, 'plan_for_project', lambda _: plan)
    monkeypatch.setattr('manimind.production_graph.advance', lambda *a: pytest.fail('must not advance'))
    current = production.status(plan)
    request = execution.ProductionCommandRequest(
        action='reconcile_request', checkpoint_id=current['checkpoint_id'], target_version=current['target_version'],
        payload=decision(pending))
    result = execution.production_command(plan.project_id, request)
    assert result['costs']['sends'] == 1 and not result['pending_requests']
    assert not result['approvals']
    before = rows(plan)
    replayed = execution.production_command(plan.project_id, request)
    assert replayed['costs'] == result['costs'] and replayed['approvals'] == result['approvals']
    assert rows(plan) == before


@pytest.mark.parametrize('malformed', ['missing_evidence', 'unexpected_field'])
def test_api_rejects_malformed_operator_payload_without_a_server_error(plan, monkeypatch, malformed):
    pytest.importorskip('fastapi')
    from fastapi import HTTPException
    from backend.api import common, execution
    pending = unknown(plan)
    monkeypatch.setattr(common, 'plan_for_project', lambda _: plan)
    current = production.status(plan)
    data = decision(pending)
    if malformed == 'missing_evidence':
        data.pop('evidence')
    else:
        data['allow_everything'] = True
    before = rows(plan)
    with pytest.raises(HTTPException) as rejected:
        execution.production_command(plan.project_id, execution.ProductionCommandRequest(
            action='reconcile_request', checkpoint_id=current['checkpoint_id'],
            target_version=current['target_version'], payload=data))
    assert rejected.value.status_code == 409
    assert rows(plan) == before and control.pending_requests(plan) == [pending]


@pytest.mark.parametrize('options', [{}, {'resolution':'retry_authorized', 'accept_duplicate_cost':True,
                                          'release_shared_capacity':True}])
def test_terminal_operator_reconciliation_does_not_implicitly_continue(plan, tmp_path, monkeypatch, capsys, options):
    from manimind import simple_console as ui
    pending = unknown(plan)
    receipt = tmp_path / 'operator-receipt.json'
    receipt.write_text(json.dumps(decision(pending, **options)), encoding='utf-8')
    manifest = tmp_path / 'manifest.json'
    manifest.write_text('{}', encoding='utf-8')
    monkeypatch.setattr(ui, 'load_project_plan', lambda _: plan)
    answers = iter(['请求对账 ' + str(receipt), '退出'])
    ui.run_console(manifest, 'operator', read=lambda _: next(answers),
                   open_file=lambda _: pytest.fail('must not open a production review'),
                   run_part=lambda *a: pytest.fail('must not continue automatically'))
    assert not control.pending_requests(plan)
    assert control.ledger_summary(Path(plan.runtime_layout.project_context_dir))['sends'] == 1
    assert '没有发送新请求或批准制作' in capsys.readouterr().out


@pytest.mark.parametrize('choice,extra,status', [
    ('2', [], 'not_executed'),
    ('3', ['接受重复费用'], 'retry_authorized'),
    ('4', ['0.25', 'CNY'], 'unknown'),
    ('1', ['response_file'], 'succeeded'),
])
def test_terminal_interactive_reconciliation_uses_original_identity_without_sending(
        plan, tmp_path, monkeypatch, capsys, choice, extra, status):
    from manimind import simple_console as ui
    pending=unknown(plan)
    response_file=tmp_path/'provider-response.json'
    response_file.write_text(json.dumps(provider_response()),encoding='utf-8')
    manifest=tmp_path/'manifest.json'
    manifest.write_text('{}',encoding='utf-8')
    monkeypatch.setattr(ui,'load_project_plan',lambda _:plan)
    answers=iter(['请求对账 '+str(pending['attempt_id']),choice,
                  *(str(response_file) if value=='response_file' else value for value in extra),
                  'Checked provider record 123; explicit operator decision.', '退出'])
    ui.run_console(manifest,'operator',read=lambda _:next(answers),open_file=lambda _:None,
                   run_part=lambda *_:pytest.fail('reconciliation must not run production'))
    recorded=rows(plan)
    assert len(recorded)==1 and recorded[0]['status']==status
    assert all(recorded[0][key]==pending[key] for key in ('operation_id','request_hash'))
    assert '没有发送新请求或批准制作' in capsys.readouterr().out
    assert not production.status(plan)['approvals']
    if choice=='4':
        assert recorded[0]['cost']==0.25 and control.pending_requests(plan)
        with pytest.raises(control.RequestBlocked,match='request_result_unknown'):
            send_request(plan,lambda:pytest.fail('cost-only settlement must still block sending'))
    if choice=='1':
        result=send_request(plan,lambda:pytest.fail('claimed response must be reused'))
        assert result['_control']['new_sends']==0


@pytest.mark.parametrize('answers', [[], ['3','继续'], ['2','返回'], ['返回']])
def test_terminal_cancel_or_missing_duplicate_confirmation_preserves_pending(plan, answers):
    from manimind import simple_console as ui
    unknown(plan)
    current=production.status(plan)
    before=rows(plan)
    supplied=iter(answers)
    ui._reconcile_interactive(plan,current,'operator',lambda _:next(supplied,'返回'))
    assert rows(plan)==before


def test_terminal_settled_execution_only_asks_for_bill(plan, capsys):
    from manimind import simple_console as ui
    item = dict(unknown(plan), kind='cost', status='succeeded')
    current = dict(available_actions=['reconcile_request'], unsettled_requests=[item])
    answers = iter(['0.25', 'CNY', '供应商账单'])
    saved = []
    ui._reconcile_interactive(plan, current, 'one', lambda _:next(answers),
                              submit_command=lambda *args, **data:saved.append(data))
    assert '允许重试' not in capsys.readouterr().out
    assert saved[0]['resolution'] == 'settle_cost'
    assert saved[0]['settlement'] == dict(cost=0.25, currency='CNY')


def test_terminal_reconciliation_rechecks_checkpoint_after_operator_input(plan):
    from manimind import simple_console as ui
    from manimind.production_graph import update
    unknown(plan)
    production.ensure_control(plan)
    current=production.status(plan)
    before=rows(plan)
    answers=iter(['2','Checked provider record.'])
    def read(_):
        answer=next(answers)
        if answer=='Checked provider record.':
            state=production.load_control(plan)
            state['batch_size']+=1
            with production.project_lock(plan):update(plan,state)
        return answer
    with pytest.raises(ValueError,match='stale_production_checkpoint_or_version'):
        ui._reconcile_interactive(plan,current,'operator',read)
    assert rows(plan)==before


def test_terminal_history_notice_does_not_repeat_or_claim_current_task_is_blocked(plan,tmp_path,monkeypatch,capsys):
    from manimind import simple_console as ui
    pending=unknown(plan)
    manifest=tmp_path/'manifest.json'
    manifest.write_text('{}',encoding='utf-8')
    monkeypatch.setattr(ui,'load_project_plan',lambda _:plan)
    answers=iter(['','','请求列表','退出'])
    before=rows(plan)
    ui.run_console(manifest,'operator',read=lambda _:next(answers),open_file=lambda _:None,
                   run_part=lambda *_:pytest.fail('viewing history must not run production'))
    output=capsys.readouterr().out
    assert output.count('账本另有待核对记录')==1
    assert output.count(f"请求 {pending['attempt_id']} · 结果未确认")==1
    assert '继续不会自动重发' not in output and pending['operation_id'] not in output
    assert rows(plan)==before


def test_pending_request_details_expose_only_whitelisted_transport_evidence(plan):
    pending=unknown(plan)
    path=Path(plan.runtime_layout.project_context_dir)/'request-ledger.sqlite3'
    with sqlite3.connect(path) as db:
        meta=json.loads(db.execute('SELECT metadata FROM attempts WHERE id=?',(pending['attempt_id'],)).fetchone()[0])
        meta.update(phase='response_body',http_status=200,response_bytes_received=0,
                    request_id='provider-id-123',authorization='fixture-private-value')
        db.execute('UPDATE attempts SET metadata=? WHERE id=?',(json.dumps(meta),pending['attempt_id']))
    transport=control.pending_requests(plan)[0]['transport']
    assert transport['http_status']==200 and transport['response_bytes_received']==0
    assert transport['request_id']=='provider-id-123' and 'authorization' not in transport


def test_delivered_terminal_can_inspect_history_without_exporting_again(plan,tmp_path,monkeypatch,capsys):
    from manimind import simple_console as ui
    pending=unknown(plan)
    current=production.status(plan)
    current.update(status='complete',action='delivery',checkpoint='final')
    next(task for task in current['task_results'] if task['id']=='package.delivery')['status']='completed'
    manifest=tmp_path/'manifest.json'
    manifest.write_text('{}',encoding='utf-8')
    monkeypatch.setattr(ui,'load_project_plan',lambda _:plan)
    monkeypatch.setattr(ui,'status',lambda _:current)
    answers=iter(['继续','请求详情 '+str(pending['attempt_id']),'退出'])
    before=rows(plan)
    ui.run_console(manifest,'operator',read=lambda _:next(answers),open_file=lambda _:None,
                   run_part=lambda *_:pytest.fail('delivered project must not export again'))
    output=capsys.readouterr().out
    assert '未影响已完成的交付' in output and pending['operation_id'] in output
    assert rows(plan)==before
