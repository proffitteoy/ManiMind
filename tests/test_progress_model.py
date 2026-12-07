import json

from manimind.progress_model import ProgressModel, measurement


def test_reopening_completed_delivery_preserves_stage_milestones_and_reports_recheck():
    model = ProgressModel()
    model.reconcile({'status':'complete','action':'delivery','delivery_paths':['archive'],
                     'stage_dependencies':{'script':[], 'captions':['script'], 'delivery':['captions']},
                     'approvals':[{'checkpoint':'script'}]})
    assert [row['status'] for row in model.stages()] == ['已批准','已完成','已完成']
    model.snapshot['delivery_issue'] = 'archive changed'
    assert model.stages()[-1]['status'] == '需要复核'


def test_valid_caption_receipt_stays_complete_while_final_work_runs():
    model = ProgressModel()
    model.reconcile({'status':'running','action':'final','writer_active':True,'captions_ready':True,
                     'stage_dependencies':{'captions':[], 'final':['captions']}})
    assert model.stages()[0]['status'] == '已完成'
    model.snapshot.update(captions_ready=False, caption_issue='timing changed')
    assert model.stages()[0]['status'] == '需要复核'


def event(model, execution, *, task='explore.references', part='facts', **data):
    model.apply({'kind': 'task', 'task': task, 'label': '读取资料', 'state': 'started',
                 'run_id': 'run-1', 'part': part, 'execution_id': execution, **data})


def test_interleaved_requests_keep_three_objects_and_independent_history():
    model = ProgressModel()
    for index in range(3):
        event(model, f'call-{index}', object_id=f'source-{index}', object_label=f'论文 {index}')
        event(model, f'request-{index}', kind='request', object_id=f'source-{index}',
              parent_id=f'call-{index}', label='模型请求', state='waiting_model')
    event(model, 'request-1', kind='request', object_id='source-1', state='completed')
    event(model, 'call-1', object_id='source-1', state='completed')
    assert model.counts('facts')['objects'] == 3
    assert model.counts('facts')['requests'] == 2
    assert model.counts('facts')['active'] == 2
    assert model.rows('facts')[1]['label'] == '论文 1'
    assert model.rows('facts')[0]['activity'] == '读取资料'


def test_retry_is_one_object_and_request_success_is_not_a_ready_artifact():
    model = ProgressModel()
    event(model, 'first', object_id='chunk', state='failed')
    event(model, 'retry', object_id='chunk', state='completed', outcome='需要修改')
    model.apply({'kind': 'phase', 'task': 'phase', 'label': '资料研究', 'part': 'facts', 'state': 'completed'})
    assert model.counts('facts')['objects'] == 1
    assert model.counts('facts')['ready'] == 0
    assert len(model.rows('facts')[0]['history']) == 2
    assert '需要修改' in model.details('facts')


def test_phase_completion_never_turns_incomplete_children_green():
    model = ProgressModel()
    event(model, 'unfinished')
    model.apply({'kind': 'phase', 'task': 'phase', 'label': '研究', 'part': 'facts', 'state': 'completed'})
    assert model.executions['unfinished']['state'] == 'started'


def test_parallel_stages_do_not_clear_history_or_activity():
    model = ProgressModel()
    event(model, 'render', part='batch', object_id='S010')
    event(model, 'captions', part='captions', object_id='track')
    assert model.counts('batch')['active'] == model.counts('captions')['active'] == 1
    assert model.details('batch')


def test_one_shot_has_multiple_executions_but_only_one_ready_result():
    model = ProgressModel()
    for index in range(3):
        event(model, str(index), part='batch', object_id='S010', object_kind='shot', state='completed')
    event(model, 'receipt', kind='artifact', part='batch', object_id='S010', object_kind='shot',
          state='completed', ready=True, version='v1')
    assert model.counts('batch')['ready'] == model.counts('batch')['new'] == 1
    model.reconcile({'action': 'batch', 'ready_shots': []})
    assert model.counts('batch')['ready'] == 0


def test_reopening_only_interrupts_orphaned_nonterminal_executions():
    model = ProgressModel()
    for state in ('completed', 'failed', 'cancelled', 'started'):
        event(model, state, object_id=state, state=state)
    event(model, 'request', kind='request', state='waiting_model')
    before = json.dumps(model.events)
    model.reconcile({'action': 'facts'}, owner_active=True)
    assert model.executions['started']['state'] == 'started'
    model.reconcile({'action': 'facts'})
    assert [model.executions[s]['state'] for s in ('completed', 'failed', 'cancelled')] == ['completed', 'failed', 'cancelled']
    assert model.executions['started']['state'] == 'interrupted'
    assert model.executions['request']['state'] == 'unknown'
    assert json.dumps(model.events) == before


def test_measurement_is_scoped_and_cleared_at_the_next_step():
    model = ProgressModel()
    event(model, 'audio', part='audio', step='asr', label='扫描音频', completed=84, total=140, unit='秒')
    assert model.rows('audio')[0]['measurement']['percent'] == 60
    event(model, 'audio', part='audio', step='alignment', label='对齐')
    assert model.rows('audio')[0]['measurement'] is None
    assert measurement({'completed': 5, 'total': 0, 'unit': '帧'}) is None
    assert measurement({'completed': float('nan'), 'total': 20, 'unit': '帧'}) is None
    assert measurement({'completed': 40, 'total': 100, 'unit': '准确率'}) is None


def test_replay_is_idempotent_and_old_events_remain_readable():
    model = ProgressModel()
    event(model, 'call', event_id='one')
    event(model, 'call', event_id='one')
    assert len(model.events) == 1
    assert model.apply('[manimind-progress] '+json.dumps({'kind': 'task', 'task': 'old', 'label': '旧任务'}))
    for invalid in ('noise', '[manimind-progress] {', '[manimind-progress] []', {'kind': 'task'}):
        assert not model.apply(invalid)


def test_unknown_totals_keep_actual_tokens_and_new_work_invalidates_old_ready_flag():
    model = ProgressModel()
    event(model, 'receipt', kind='artifact', object_id='recording', ready=True, state='completed')
    event(model, 'new-take', object_id='recording', state='started', tokens=1536)
    row = model.rows('facts')[0]
    assert not row['ready'] and row['tokens'] == 1536 and row['measurement'] is None


def test_ledger_corrects_a_missing_request_end_without_changing_successful_history():
    model = ProgressModel()
    event(model, 'request', kind='request', attempt_id=16, state='waiting_model')
    model.reconcile({'action':'facts', 'request_results':{16:'succeeded'}})
    assert model.executions['request']['state'] == 'completed'
    assert model.counts('facts')['requests'] == 0


def test_revised_sources_do_not_count_old_version_objects_as_current_results():
    model = ProgressModel()
    event(model, 'old', object_id='old-hash', object_label='论文旧版', kind='artifact', ready=True, state='completed')
    event(model, 'new', object_id='new-hash', object_label='论文新版', run_id='run-2')
    assert model.counts('facts')['objects'] == 1
    assert model.counts('facts')['ready'] == 0
    assert '论文旧版' in model.details('facts') and '论文新版' in model.details('facts')


def test_an_active_new_owner_does_not_own_an_old_unfinished_execution():
    model = ProgressModel()
    event(model, 'old', object_id='old')
    event(model, 'new', object_id='new', run_id='run-2')
    model.reconcile({'action':'facts', 'writer_active':True}, owner_active=True)
    assert model.executions['old']['state'] == 'interrupted'
    assert model.executions['new']['state'] == 'started'


def test_operation_clock_starts_again_when_the_work_changes():
    model = ProgressModel()
    event(model, 'call', step='model', at='2026-12-05T00:00:00+00:00')
    event(model, 'call', step='render', label='渲染', at='2026-12-05T00:01:00+00:00')
    event(model, 'call', step='render', label='渲染', state='completed', at='2026-12-05T00:01:05+00:00')
    row = model.rows('facts')[0]
    assert row['elapsed_seconds'] == 5
    assert row['execution_seconds'] == 65


def test_new_run_hides_old_work_across_all_stages_but_keeps_its_history():
    model = ProgressModel()
    event(model, 'old', part='audio', object_id='old-recording')
    event(model, 'heartbeat', kind='heartbeat', part='audio')
    event(model, 'root', kind='run', run_id='run-2', state='started')
    assert model.last_heartbeat is None
    event(model, 'new', part='batch', object_id='S010', run_id='run-2')
    model.reconcile({'action':'batch', 'writer_active':True}, owner_active=True)
    assert not model.rows('audio')
    assert model.executions['old']['state'] == 'interrupted'
    assert 'old-recording' == model.rows('audio', include_history=True)[0]['id']
    assert len(model.rows('batch')) == 1


def test_model_and_tool_calls_have_independent_counts_and_results():
    model = ProgressModel()
    event(model, 'business', object_id='S010', part='batch')
    event(model, 'model', kind='request', object_id='S010', part='batch', state='waiting_model', parent_id='business')
    event(model, 'tool', kind='operation', object_id='S010', part='batch', tool='render_candidate',
          parent_id='business', step='render_candidate')
    assert model.counts('batch')['requests'] == model.counts('batch')['tools'] == 1
    event(model, 'tool', kind='operation', object_id='S010', part='batch', tool='render_candidate', state='failed')
    assert model.counts('batch')['tools'] == 0
    assert model.counts('batch')['requests'] == 1
    assert '工具调用' in model.requests_text('batch') and '失败' in model.requests_text('batch')
    assert '模型请求' in model.requests_text('batch')


def test_resumed_invocation_keeps_each_run_and_its_own_clock():
    model = ProgressModel()
    event(model, 'same-invocation', object_id='script', at='2026-12-05T00:00:00+00:00')
    event(model, 'same-invocation', object_id='script', run_id='run-2', at='2026-12-05T01:00:00+00:00')
    event(model, 'same-invocation', object_id='script', run_id='run-2', state='completed',
          at='2026-12-05T01:00:05+00:00')
    assert model.rows('facts')[0]['elapsed_seconds'] == 5
    assert len(model.rows('facts', include_history=True)[0]['history']) == 2
    assert 'run-1' in model.details('facts') and 'run-2' in model.details('facts')


def test_finished_run_clock_stays_frozen_when_replayed(monkeypatch):
    model = ProgressModel()
    event(model, 'root', kind='run', state='started', at='2026-12-05T00:00:00+00:00')
    event(model, 'root', kind='run', state='completed', at='2026-12-05T00:00:45+00:00')
    monkeypatch.setattr('manimind.progress_model.timestamp', lambda:'2026-12-06T00:00:00+00:00')
    model.reconcile({'action':'audio'})
    assert model.run_seconds() == 45


def test_stage_attempt_clock_uses_its_own_start_and_end():
    model = ProgressModel()
    event(model, 'root', kind='run', at='2026-12-05T00:00:00+00:00')
    event(model, 'phase', kind='phase', part='audio', stage_run_id='audio-attempt',
          at='2026-12-05T00:00:30+00:00')
    event(model, 'phase', kind='phase', part='audio', stage_run_id='audio-attempt', state='completed',
          at='2026-12-05T00:00:40+00:00')
    assert next(row for row in model.stages() if row['key']=='audio')['elapsed_seconds'] == 10


def test_partial_shot_approval_does_not_approve_the_whole_visual_stage():
    model = ProgressModel()
    shots = [{'shot_id':'S010'},{'shot_id':'S020'}]
    model.reconcile({'action':'batch','shots':shots,'ready_shots':shots,
        'approvals':[{'checkpoint':'batch','targets':['S010']}]})
    assert next(row for row in model.stages() if row['key']=='batch')['status'] != '已批准'
    model.snapshot['approvals'].append({'checkpoint':'batch','targets':['S020']})
    assert next(row for row in model.stages() if row['key']=='batch')['status'] == '已批准'
    model.snapshot['ready_shots'] = shots[:1]
    assert next(row for row in model.stages() if row['key']=='batch')['status'] != '已批准'
