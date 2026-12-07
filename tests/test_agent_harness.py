"""Real LangChain work loops, SQLite recovery, and candidate evidence contracts."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import Field
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from test_execution_control import plan, config, Response
from test_agent_work_references import work_state
from manimind import agent_harness as harness
from manimind import production_control as control
from manimind.execution_control import RequestBlocked, request_task, ledger_summary


def sha(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def call(name, args=None, identity=None):
    return AIMessage(content='', tool_calls=[{'id': identity or name, 'name': name, 'args': args or {}}],
                     response_metadata={'route': 'worker', 'request': {'request_id': identity or name}})


class ScriptedModel(BaseChatModel):
    replies: list[Any]
    seen: list[Any] = Field(default_factory=list)
    cursor: int = 0

    @property
    def _llm_type(self):
        return 'offline-harness-fixture'

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.seen.append(list(messages))
        if self.cursor >= len(self.replies):
            raise AssertionError('unexpected additional model request')
        reply = self.replies[self.cursor]
        self.cursor += 1
        if isinstance(reply, BaseException):
            raise reply
        return ChatResult(generations=[ChatGeneration(message=reply)])


@pytest.fixture
def worker(plan):
    folder = Path(plan.runtime_layout.output_dir) / 'manim' / 's2'
    folder.mkdir(parents=True)
    source, media, report, frame = [folder / name for name in ('scene.py', 'scene.mp4', 'scene.visual-quality.json', 'frame.png')]
    checked, renders = {}, []

    def validate(text):
        renders.append(text)
        source.write_text(text, encoding='utf-8')
        media.write_bytes(('video:' + text).encode())
        frame.write_bytes(('frame:' + text).encode())
        quality = {'status': 'pass', 'report_path': str(report), 'issues': [],
                   'samples': [{'path': str(frame), 'time_seconds': 0}],
                   'video_sha256': hashlib.sha256(media.read_bytes()).hexdigest()}
        report.write_text(json.dumps(quality), encoding='utf-8')
        checked.update(attempts=len(renders), quality=quality)

    return {'plan': plan, 'validate': validate, 'checked': checked, 'renders': renders,
            'artifacts': lambda: [str(source), str(media), str(report), str(frame)],
            'source': source, 'media': media, 'report': report, 'frame': frame}


def run(worker, *, session='origin', validate=None, source_check=None, limit=None, visual_checkpoint=False,
        initial_source=None, cfg=None, programmatic=None, parent=None, require_frame_reads=False,
        role='manim_worker'):
    plan = worker['plan']
    with request_task(plan, session, task_id='render.s2.manim', stage='dispatch', profile='manim',
                      target='s2', dependencies='fixed-input', recipe='render'):
        if visual_checkpoint:
            from manimind.execution_control import current_task
            current_task()['work'] = {'visual_checkpoint':{'enabled':True, 'require_frame_reads':require_frame_reads}}
        if programmatic is not None:
            from manimind.execution_control import current_task
            current_task()['programmatic_source'] = programmatic
        if parent is not None:
            from manimind.execution_control import current_task
            parent_path = Path(plan.runtime_layout.session_context_root)/'frozen-parent.txt'
            parent_path.parent.mkdir(parents=True, exist_ok=True)
            parent_path.write_bytes(parent.encode('utf-8'))
            current_task()['parent_source'] = {'source_artifact':str(parent_path), 'parent_source_sha256':sha(parent)}
        return harness.run_worker_agent(cfg=cfg or (None if programmatic is not None else config()), role_id=role, instructions='fixed rules',
            prompt='fixed task', validate=validate or worker['validate'],
            validation=lambda: dict(worker['checked']), artifacts=worker['artifacts'],
            repairable=(ValueError,), source_check=source_check, max_repair_rounds=limit,
            initial_source=initial_source)


def install(monkeypatch, replies):
    model = ScriptedModel(replies=replies)
    monkeypatch.setattr(harness, 'ControlledChatModel', lambda **kwargs: model)
    return model


def test_programmatic_candidate_uses_the_same_validation_without_model(worker, monkeypatch):
    model = install(monkeypatch, [])
    text, meta = run(worker, programmatic='unchanged slots', visual_checkpoint=True, require_frame_reads=True)
    assert text=='unchanged slots' and not model.seen and worker['renders']==[text]
    assert meta['execution_kind']=='title_only' and meta['request']['new_sends']==0
    run(worker, programmatic=text, visual_checkpoint=True, require_frame_reads=True)
    assert worker['renders']==[text] and not model.seen


def test_repair_starts_with_complete_long_parent_and_can_read_its_tail(worker, monkeypatch):
    parent = 'prefix\n'+'x'*26000+'\ndef tail():\n    return "old"\n'
    updated = parent.replace('return "old"', 'return "new"')
    model = install(monkeypatch, [call('read_source', {'offset':0}),
        call('read_source', {'offset':12000}, 'middle'), call('read_source', {'offset':24000}, 'tail'),
        call('patch_source', {'expected_sha256':sha(parent), 'old':'return "old"', 'new':'return "new"'}),
        call('render_candidate', {'source_sha256':sha(updated)}),
        call('submit_candidate', {'source_sha256':sha(updated)})])
    text, meta = run(worker, parent=parent)
    pages = [json.loads(m.content) for m in model.seen[-1] if isinstance(m,ToolMessage) and m.name=='read_source']
    assert ''.join(page['source'] for page in pages)==parent and pages[-1]['next_offset'] is None
    assert all(page['source_sha256']==sha(parent) for page in pages)
    assert text==updated and worker['renders']==[updated]


@pytest.mark.parametrize('bom', [False, True])
@pytest.mark.parametrize('unknown_render', [False, True])
def test_parent_file_recovery_accepts_a_verified_redundant_legacy_source_hash(worker, monkeypatch, bom, unknown_render):
    initial = 'original\r\n'
    parent = ('\ufeff' if bom else '')+initial
    corrected = 'corrected\r\n'
    patch = call('patch_source', {'expected_sha256':sha(initial), 'old':'original', 'new':'corrected'})
    def validate(text):
        if unknown_render:
            worker['renders'].append(text)
            raise RequestBlocked('fixture interrupted render')
        worker['validate'](text)
    install(monkeypatch, [patch, call('render_candidate', {'source_sha256':sha(corrected)})]
            if unknown_render else [patch, RuntimeError('fixture stopped after patch')])
    with pytest.raises((RequestBlocked, RuntimeError), match='fixture'):
        run(worker, parent=parent, initial_source=initial, validate=validate)
    model = install(monkeypatch, [] if unknown_render else [call('read_source'),
        call('render_candidate', {'source_sha256':sha(corrected)}),
        call('submit_candidate', {'source_sha256':sha(corrected)})])
    if unknown_render:
        with pytest.raises(RequestBlocked, match='tool_result_unknown:render_candidate'):
            run(worker, session='reopened', parent=parent)
        assert model.cursor==0 and worker['renders']==[corrected]
    else:
        text, _ = run(worker, session='reopened', parent=parent)
        assert text==corrected and worker['renders']==[corrected]
        assert json.loads(model.seen[1][-1].content)['source']==corrected


def test_parent_file_recovery_rejects_a_changed_redundant_legacy_source_hash(worker, monkeypatch):
    install(monkeypatch, [call('patch_source', {'expected_sha256':sha('original'), 'old':'original', 'new':'corrected'}),
                           RuntimeError('fixture stopped after patch')])
    with pytest.raises(RuntimeError, match='fixture'):
        run(worker, parent='original', initial_source='original')
    old = next(Path(worker['plan'].runtime_layout.session_context_root).glob('origin/agent-work/*/binding.json'))
    binding = json.loads(old.read_text(encoding='utf-8'))
    binding['initial_source_sha256'] = sha('another original')
    old.write_text(json.dumps(binding),encoding='utf-8')
    model = install(monkeypatch, [])
    with pytest.raises(RequestBlocked, match='agent_initial_source_changed'):
        run(worker, session='reopened', parent='original')
    assert model.cursor==0 and worker['renders']==[]


def test_late_render_cannot_validate_or_submit_a_changed_source(worker, monkeypatch):
    from manimind.execution_control import current_task
    def late(text):
        worker['validate'](text)
        (current_task()['agent_work_dir']/'candidate.txt').write_bytes(b'new source')
    install(monkeypatch, happy()[:3])
    with pytest.raises(harness.CandidateRejected):
        run(worker, validate=late, limit=0)
    folders = Path(worker['plan'].runtime_layout.session_context_root)/'origin/agent-work'
    work = next(folders.iterdir())
    assert (work/'candidate.txt').read_bytes()==b'new source'
    assert not (work/'validation.json').exists() and not (work/'submission.json').exists()


def happy(text='good', expected_sha256=''):
    digest = sha(text)
    return [call('write_source', {'content': text, 'expected_sha256':expected_sha256}, 'write'),
            call('check_source', {'source_sha256': digest}, 'check'),
            call('render_candidate', {'source_sha256': digest}, 'render'),
            call('submit_candidate', {'source_sha256': digest}, 'submit')]


def test_real_loop_requires_validated_submission_and_preserves_history(worker, monkeypatch):
    model = install(monkeypatch, happy())
    checked = []
    text, meta = run(worker, source_check=lambda value: checked.append(value))
    assert text == 'good' and checked == ['good'] and worker['renders'] == ['good']
    assert meta['worker_validation']['quality']['status'] == 'pass'
    folder = Path(meta['agent_work_dir'])
    assert folder.is_relative_to(Path(worker['plan'].runtime_layout.session_context_root))
    assert (folder / 'checkpoints.sqlite3').is_file() and (folder / 'submission.json').is_file()
    assert model.cursor == 4
    assert any(isinstance(message, ToolMessage) and message.name == 'check_source' for message in model.seen[-1])
    assert not (Path(worker['plan'].runtime_layout.project_context_dir) / 'production-state.sqlite3').exists()
    events = Path(worker['plan'].runtime_layout.project_context_dir) / 'events.jsonl'
    progress = [json.loads(line) for line in events.read_text(encoding='utf-8').splitlines()]
    assert any(row['payload'].get('kind') == 'tool_started' for row in progress)
    assert any(row['payload'].get('kind') == 'candidate_submitted' for row in progress)


def test_initial_rework_source_needs_a_current_render_before_submission(worker, monkeypatch):
    model = install(monkeypatch, [call('read_source'),
        call('submit_candidate', {'source_sha256':sha('original')}, 'premature'),
        call('render_candidate', {'source_sha256':sha('original')}),
        call('submit_candidate', {'source_sha256':sha('original')}, 'verified')])
    text, _ = run(worker, initial_source='original')
    assert text == 'original' and worker['renders'] == ['original']
    assert model.seen[0][-2].content == 'fixed task'
    assert json.loads(model.seen[1][-1].content)['source'] == 'original'
    assert 'render_and_quality_required_before_submission' in model.seen[2][-1].content


def test_interrupted_rework_initialization_does_not_expose_a_partial_candidate(worker, monkeypatch):
    replace = harness.os.replace
    def fail_publish(source, target):
        if Path(target).name == 'candidate.txt':
            raise OSError('fixture stopped before candidate publication')
        return replace(source, target)
    model = install(monkeypatch, [])
    monkeypatch.setattr(harness.os, 'replace', fail_publish)
    with pytest.raises(OSError, match='fixture stopped before candidate publication'):
        run(worker, initial_source='original')
    root = Path(worker['plan'].runtime_layout.session_context_root)
    assert not list(root.glob('origin/agent-work/*/candidate.txt')) and model.cursor == 0
    monkeypatch.setattr(harness.os, 'replace', replace)
    model = install(monkeypatch, [call('read_source'),
        call('render_candidate', {'source_sha256':sha('original')}),
        call('submit_candidate', {'source_sha256':sha('original')})])
    text, _ = run(worker, initial_source='original')
    assert text == 'original' and worker['renders'] == ['original']
    assert json.loads(model.seen[1][-1].content)['source'] == 'original'


def test_reopening_rework_keeps_the_newer_patch_instead_of_resetting_to_original(worker, monkeypatch):
    install(monkeypatch, [call('patch_source', {'expected_sha256':sha('original'), 'old':'original', 'new':'corrected'}),
                         RuntimeError('fixture stopped after patch')])
    with pytest.raises(RuntimeError, match='fixture stopped after patch'):
        run(worker, initial_source='original')
    model = install(monkeypatch, [call('read_source'),
        call('render_candidate', {'source_sha256':sha('corrected')}),
        call('submit_candidate', {'source_sha256':sha('corrected')})])
    text, _ = run(worker, session='reopened', initial_source='original')
    assert text == 'corrected' and worker['renders'] == ['corrected']
    assert json.loads(model.seen[1][-1].content)['source'] == 'corrected'


def test_changed_initial_rework_source_does_not_reuse_another_original(worker, monkeypatch):
    for original in ('first', 'second'):
        model = install(monkeypatch, [call('read_source'),
            call('render_candidate', {'source_sha256':sha(original)}),
            call('submit_candidate', {'source_sha256':sha(original)})])
        text, _ = run(worker, initial_source=original)
        assert text == original
        assert json.loads(model.seen[1][-1].content)['source'] == original
    assert worker['renders'] == ['first', 'second']


@pytest.mark.parametrize('unknown_render', [False, True])
def test_legacy_rework_recovers_source_but_never_repeats_an_unknown_render(worker, monkeypatch, unknown_render):
    def validate(text):
        if unknown_render:
            raise RequestBlocked('fixture interrupted render')
        return worker['validate'](text)
    install(monkeypatch, [*happy('corrected')[:3], RuntimeError('fixture stopped after render')])
    with pytest.raises((RequestBlocked, RuntimeError), match='fixture'):
        run(worker, validate=validate)
    old = next(Path(worker['plan'].runtime_layout.session_context_root).glob('origin/agent-work/*/binding.json'))
    (old.parent.parent/'initial-source.json').write_text(json.dumps({'source':'original'}), encoding='utf-8')
    model = install(monkeypatch, [] if unknown_render else [call('read_source'),
        call('render_candidate', {'source_sha256':sha('corrected')}),
        call('submit_candidate', {'source_sha256':sha('corrected')})])
    if unknown_render:
        with pytest.raises(RequestBlocked, match='tool_result_unknown:render_candidate'):
            run(worker, initial_source='original')
        assert model.cursor == 0
    else:
        text, meta = run(worker, initial_source='original')
        assert text == 'corrected' and worker['renders'] == ['corrected', 'corrected']
        assert Path(meta['agent_work_dir']) != old.parent
        assert json.loads(model.seen[1][-1].content)['source'] == 'corrected'


@pytest.mark.parametrize('frozen_source', [None, 'a different original'])
def test_legacy_rework_requires_proof_of_the_same_original_before_resuming(worker, monkeypatch, frozen_source):
    install(monkeypatch, happy('corrected'))
    run(worker)
    old = next(Path(worker['plan'].runtime_layout.session_context_root).glob('origin/agent-work/*/binding.json'))
    if frozen_source is not None:
        (old.parent.parent/'initial-source.json').write_text(json.dumps({'source':frozen_source}), encoding='utf-8')
    model = install(monkeypatch, [])
    with pytest.raises(RequestBlocked, match='agent_initial_source_'):
        run(worker, initial_source='original')
    assert model.cursor == 0 and worker['renders'] == ['corrected']


def test_render_receipt_supplies_the_current_technical_checkpoint(worker, monkeypatch):
    replies = happy()
    model = install(monkeypatch, replies)
    text, meta = run(worker, visual_checkpoint=True)
    assert text == 'good' and model.cursor == 4
    checkpoint = json.loads((Path(meta['agent_work_dir'])/'visual-checkpoint.json').read_text(encoding='utf-8'))
    assert checkpoint['source_sha256'] == sha('good')


def test_cli_submits_a_new_candidate_after_verified_frame_inspection_without_an_extra_model_turn(worker,monkeypatch):
    from dataclasses import replace
    from manimind.llm_client import LLMRuntimeConfig
    from test_worker_frames import renderer
    route=replace(config().worker,wire_api='codex_cli',supports_images=True)
    inspection=call('inspect_candidate',{'source_sha256':sha('good')},'inspect-after-frames')
    inspection.response_metadata={'request':{'image_count':1,'attempt_id':1}}
    model=install(monkeypatch,[*happy()[:3],
        call('inspect_candidate',{'source_sha256':sha('good')},'too-early'),
        call('read_frame',{'source_sha256':sha('good'),'frame_index':0}),inspection])
    text,meta=run(worker,cfg=LLMRuntimeConfig(route,route,route),validate=renderer(worker),
                  visual_checkpoint=True,require_frame_reads=True)
    assert text=='good' and model.cursor==6 and worker['renders']==['good']
    assert any(isinstance(m,ToolMessage) and m.name=='inspect_candidate' and
               'pending_frame_reads' in str(m.content) for m in model.seen[-1])
    submission=json.loads((Path(meta['agent_work_dir'])/'submission.json').read_text(encoding='utf-8'))
    assert submission['source_sha256']==sha('good') and 'approve' not in submission


def test_cli_explicit_repair_can_inspect_before_editing_without_automatic_submission(worker,monkeypatch):
    from dataclasses import replace
    from manimind.llm_client import LLMRuntimeConfig
    route=replace(config().worker,wire_api='codex_cli',supports_images=False)
    model=install(monkeypatch,[*happy()[:3],call('inspect_candidate',{'source_sha256':sha('good')},'before-repair'),
        call('patch_source',{'expected_sha256':sha('good'),'old':'good','new':'requested repair'}),
        call('render_candidate',{'source_sha256':sha('requested repair')}),
        call('inspect_candidate',{'source_sha256':sha('requested repair')},'after-repair'),
        call('submit_candidate',{'source_sha256':sha('requested repair')})])
    text,_=run(worker,parent='good',cfg=LLMRuntimeConfig(route,route,route),visual_checkpoint=True)
    assert text=='requested repair' and model.cursor==8


def test_cli_timing_repair_submits_after_measured_duration_and_required_frames(worker,monkeypatch):
    from dataclasses import replace
    from manimind.llm_client import LLMRuntimeConfig
    from test_worker_frames import renderer
    repair={'kind':'timing_only','shot_id':'s2','reason':'Only repair timing; preserve content.'}
    monkeypatch.setattr(control,'active_feedback',lambda _: [{'repairs':[repair]}])
    control._write(worker['plan'],'storyboard.master',{'shots':[{'shot_id':'s2','renderer':'manim'}]})
    monkeypatch.setattr('manimind.production_assets.shot_view',lambda _plan,shots: [{**shots[0],'duration_seconds':5.0}])
    render=renderer(worker)
    def validate(text):
        render(text)
        worker['checked']['quality']['duration_seconds']=5.0
        worker['report'].write_text(json.dumps(worker['checked']['quality']),encoding='utf-8')
    route=replace(config().worker,wire_api='codex_cli',supports_images=True)
    inspected=call('inspect_candidate',{'source_sha256':sha('repaired')},'inspect-after-frames')
    inspected.response_metadata={'request':{'image_count':1,'attempt_id':1}}
    model=install(monkeypatch,[
        call('patch_source',{'expected_sha256':sha('original'),'old':'original','new':'repaired'}),
        call('render_candidate',{'source_sha256':sha('repaired')}),
        call('inspect_candidate',{'source_sha256':sha('repaired')},'too-early'),
        call('read_frame',{'source_sha256':sha('repaired'),'frame_index':0}),inspected])
    text,meta=run(worker,parent='original',cfg=LLMRuntimeConfig(route,route,route),
                  validate=validate,visual_checkpoint=True,require_frame_reads=True)
    assert text=='repaired' and model.cursor==5 and worker['renders']==['repaired']
    submission=json.loads((Path(meta['agent_work_dir'])/'submission.json').read_text(encoding='utf-8'))
    assert submission['source_sha256']==sha('repaired') and 'approve' not in submission


@pytest.mark.parametrize('duration',[None,0.0,7.0,float('nan')])
def test_timing_repair_cannot_submit_without_matching_measured_duration(worker,monkeypatch,duration):
    repair={'kind':'timing_only','shot_id':'s2','reason':'Repair timing.'}
    monkeypatch.setattr(control,'active_feedback',lambda _: [{'repairs':[repair]}])
    control._write(worker['plan'],'storyboard.master',{'shots':[{'shot_id':'s2','renderer':'manim'}]})
    monkeypatch.setattr('manimind.production_assets.shot_view',lambda _plan,shots: [{**shots[0],'duration_seconds':5.0}])
    def validate(text):
        worker['validate'](text)
        worker['checked']['quality']['duration_seconds']=duration
        worker['report'].write_text(json.dumps(worker['checked']['quality']),encoding='utf-8')
    install(monkeypatch,[call('render_candidate',{'source_sha256':sha('original')}),
                        call('submit_candidate',{'source_sha256':sha('original')})])
    with pytest.raises(harness.CandidateRejected,match='timing_repair_duration_mismatch'):
        run(worker,parent='original',validate=validate,visual_checkpoint=True,limit=0)
    assert not list(Path(worker['plan'].runtime_layout.session_context_root).glob('*/agent-work/*/submission.json'))


def test_cli_automatic_submission_rechecks_media_after_inspection(worker,monkeypatch):
    from dataclasses import replace
    from manimind.llm_client import LLMRuntimeConfig
    route=replace(config().worker,wire_api='codex_cli',supports_images=False)
    write=harness._write_json
    def change_after_inspection(path,value):
        write(path,value)
        if Path(path).name=='visual-checkpoint.json' and value.get('writer')=='inspect_candidate':
            worker['media'].write_bytes(b'changed after inspection')
    monkeypatch.setattr(harness,'_write_json',change_after_inspection)
    install(monkeypatch,[*happy()[:3],call('inspect_candidate',{'source_sha256':sha('good')})])
    with pytest.raises(harness.CandidateRejected,match='candidate_media_or_quality_changed'):
        run(worker,cfg=LLMRuntimeConfig(route,route,route),visual_checkpoint=True,limit=0)
    assert not list(Path(worker['plan'].runtime_layout.session_context_root).glob('*/agent-work/*/submission.json'))


@pytest.mark.parametrize('parent', [None, 'original'])
def test_passed_new_candidate_stops_autonomous_visual_edits_but_explicit_repair_can_continue(worker, monkeypatch, parent):
    initial='original' if parent else 'good'
    replies=[call('write_source',{'content':initial,'expected_sha256':sha(initial) if parent else ''}),
             call('render_candidate',{'source_sha256':sha(initial)}),
             call('patch_source',{'expected_sha256':sha(initial),'old':initial,'new':'polished'})]
    expected='polished' if parent else initial
    if parent:
        replies.append(call('render_candidate',{'source_sha256':sha(expected)}))
    replies.extend([call('inspect_candidate',{'source_sha256':sha(expected)}),
                    call('submit_candidate',{'source_sha256':sha(expected)})])
    model=install(monkeypatch,replies)
    text,meta=run(worker,parent=parent,visual_checkpoint=True)
    assert text==expected
    assert worker['renders']==([initial,expected] if parent else [initial])
    assert meta['correction_rounds']==0
    if not parent:
        assert 'validated_candidate_read_only' in model.seen[3][-1].content


def test_visual_checkpoint_does_not_accept_an_inspection_of_previous_source(worker,monkeypatch):
    replies=happy()[:3]+[call('inspect_candidate',{'source_sha256':sha('good')},'inspect-old')]
    replacement=happy('new')
    replacement[0].tool_calls[0]['args']['expected_sha256']=sha('good')
    replies+=replacement+[call('inspect_candidate',{'source_sha256':sha('new')},'inspect-new'),
                           call('submit_candidate',{'source_sha256':sha('new')},'submit-new')]
    model=install(monkeypatch,replies)
    text,meta=run(worker,visual_checkpoint=True,parent='good')
    assert text=='new' and model.cursor==8
    checkpoint=json.loads((Path(meta['agent_work_dir'])/'visual-checkpoint.json').read_text(encoding='utf-8'))
    assert checkpoint['source_sha256']==sha('new')


def test_repeated_call_id_in_new_model_turn_counts_as_new_failure(worker, monkeypatch):
    model = install(monkeypatch, [call('check_source', {'source_sha256': 'missing'}, 'same-error')
                                 for _ in range(5)] + happy())
    with pytest.raises(harness.CandidateRejected, match='agent_source_conflict_limit'):
        run(worker, limit=1)
    assert model.cursor == 2
    assert worker['renders'] == []


def test_render_failure_feedback_is_seen_then_source_is_patched(worker, monkeypatch):
    def reject_bad(text):
        if text == 'bad':
            error = ValueError('visual_quality_failed:paper_fraction')
            error.quality_diagnostic = {'stage': 'visual_quality', 'issues': [
                {'metric': 'paper_fraction', 'actual': .149, 'threshold': .30}]}
            raise error
        worker['validate'](text)

    model = install(monkeypatch, [call('write_source', {'content': 'bad'}, 'write-bad'),
        call('render_candidate', {'source_sha256': sha('bad')}, 'render-bad'),
        call('patch_source', {'expected_sha256': sha('bad'), 'old': 'bad', 'new': 'good'}, 'patch'),
        call('render_candidate', {'source_sha256': sha('good')}, 'render-good'),
        call('submit_candidate', {'source_sha256': sha('good')}, 'submit')])
    text, meta = run(worker, validate=reject_bad)
    assert text == 'good' and meta['correction_rounds'] == 1
    feedback = [message for message in model.seen[2] if isinstance(message, ToolMessage)][-1]
    assert feedback.status == 'error'
    diagnostic = json.loads(feedback.content)['quality_diagnostics'][0]
    assert diagnostic['issues'][0] == {'metric': 'paper_fraction', 'actual': .149, 'threshold': .30}


def test_exhausted_render_keeps_measurements_and_report_for_the_console(worker,monkeypatch):
    from manimind.failure import failure_summary
    def reject(text):
        error=ValueError('visual_quality_failed:measured_frame')
        error.quality_diagnostic={'stage':'visual_quality','report_path':'F:/diagnostic/current.json',
            'issues':[{'time_seconds':1.25,'metrics':[{'metric':'text_units','actual':104,'threshold':70,'comparison':'<='}]}]}
        raise error
    install(monkeypatch,[call('write_source',{'content':'bad'},'write'),
                         call('render_candidate',{'source_sha256':sha('bad')},'render')])
    with pytest.raises(harness.CandidateRejected,match='agent_content_repair_limit') as caught:
        run(worker,validate=reject,limit=0)
    summary=failure_summary(caught.value)
    assert summary['category']=='html_render_failed'
    assert summary['checks'][0]['metrics'][0]['actual']==104
    assert 'F:/diagnostic/current.json' in summary['reports']


def test_stale_source_sha_returns_error_without_running_source_check(worker, monkeypatch):
    checked = []
    model = install(monkeypatch, [call('write_source', {'content': 'good'}, 'write'),
        call('check_source', {'source_sha256': 'stale'}, 'stale-check'),
        *happy()[1:]])
    run(worker, source_check=lambda value: checked.append(value))
    assert checked == ['good']
    assert 'candidate_source_changed_or_missing' in model.seen[2][-1].content


@pytest.mark.parametrize('bad_call', [call('missing_tool', {}, 'unknown'),
    call('write_source', {'content': 7}, 'wrong-type')])
def test_framework_tool_errors_respect_zero_correction_limit(worker, monkeypatch, bad_call):
    model = install(monkeypatch, [bad_call])
    with pytest.raises(harness.CandidateRejected, match='agent_content_repair_limit'):
        run(worker, limit=0)
    assert model.cursor == 1 and worker['renders'] == []


@pytest.mark.parametrize('reply', [AIMessage(content='finished'), AIMessage(content='', invalid_tool_calls=[
    {'id': 'broken', 'name': 'write_source', 'args': '{broken', 'error': 'bad JSON', 'type': 'invalid_tool_call'}])])
def test_text_or_invalid_tool_arguments_cannot_replace_submission(worker, monkeypatch, reply):
    model = install(monkeypatch, [reply, *happy()])
    text, meta = run(worker)
    assert text == 'good' and meta['correction_rounds'] == 1
    assert model.cursor == 5
    assert any('工具协议未通过' in str(message.content) for message in model.seen[1])


def test_submission_before_render_is_rejected_and_does_not_approve(worker, monkeypatch):
    model = install(monkeypatch, [call('write_source', {'content': 'good'}, 'write'),
        call('submit_candidate', {'source_sha256': sha('good')}, 'early-submit'),
        call('render_candidate', {'source_sha256': sha('good')}, 'render'),
        call('submit_candidate', {'source_sha256': sha('good')}, 'submit')])
    text, meta = run(worker)
    assert text == 'good'
    assert 'render_and_quality_required_before_submission' in model.seen[2][-1].content
    assert 'approve' not in json.loads((Path(meta['agent_work_dir']) / 'submission.json').read_text())


def test_submission_must_be_alone_in_a_tool_batch(worker, monkeypatch):
    mixed = AIMessage(content='', tool_calls=[
        {'id': 'mixed-submit', 'name': 'submit_candidate', 'args': {'source_sha256': sha('good')}},
        {'id': 'mixed-write', 'name': 'write_source', 'args': {'content': 'better', 'expected_sha256': sha('good')}}])
    model = install(monkeypatch, [*happy()[:3], mixed,
        call('render_candidate', {'source_sha256': sha('better')}, 'render-better'),
        call('submit_candidate', {'source_sha256': sha('better')}, 'submit-better')])
    text, _ = run(worker,parent='good')
    assert text == 'better' and worker['renders'] == ['good', 'better']
    errors = [message for message in model.seen[-1]
              if isinstance(message, ToolMessage) and message.tool_call_id == 'mixed-submit']
    assert errors and errors[0].status == 'error'


def test_completed_submission_reuses_only_hash_bound_artifacts(worker, monkeypatch):
    install(monkeypatch, happy())
    first, meta = run(worker)
    monkeypatch.setattr(harness, 'ControlledChatModel', lambda **kwargs: (_ for _ in ()).throw(AssertionError('must not call model')))
    second, reused = run(worker)
    assert first == second and worker['renders'] == ['good']
    assert reused['request']['cache_hit'] and reused['request']['new_sends'] == 0
    worker['media'].write_bytes(b'tampered')
    install(monkeypatch, [call('render_candidate', {'source_sha256': sha('good')}, 'repair-render'),
                         call('submit_candidate', {'source_sha256': sha('good')}, 'repair-submit')])
    repaired, _ = run(worker)
    assert repaired == 'good' and worker['renders'] == ['good', 'good']


@pytest.mark.parametrize('tamper', [False, True])
def test_completed_tool_receipt_recovery_checks_message_identity(worker, monkeypatch, tamper):
    write = harness._write_json
    recorded = []

    def crash_after_receipt(path, value):
        write(path, value)
        if (not recorded and Path(path).parent.name == 'tools' and value.get('status') == 'completed'
                and value.get('call', {}).get('name') == 'render_candidate'):
            recorded.append(Path(path))
            raise RuntimeError('fixture exit after durable render receipt')

    monkeypatch.setattr(harness, '_write_json', crash_after_receipt)
    install(monkeypatch, happy())
    with pytest.raises(RuntimeError, match='fixture exit after durable render receipt'):
        run(worker)
    assert worker['renders'] == ['good']
    monkeypatch.setattr(harness, '_write_json', write)
    if tamper:
        receipt = json.loads(recorded[0].read_text(encoding='utf-8'))
        receipt['message']['tool_call_id'] = 'different-call'
        write(recorded[0], receipt)
        install(monkeypatch, [])
        with pytest.raises(RequestBlocked, match='tool_receipt'):
            run(worker)
    else:
        install(monkeypatch, [happy()[-1]])
        text, _ = run(worker)
        assert text == 'good' and worker['renders'] == ['good']


def test_new_console_resumes_original_short_term_work_without_repeating_render(worker, monkeypatch):
    plan = worker['plan']
    state = work_state(plan)
    control.prepare_agent_work_refs(plan, state)
    plan.production_context = state
    first_model = install(monkeypatch, [*happy()[:3], RuntimeError('fixture request failed after render')])
    try:
        with pytest.raises(RuntimeError, match='fixture request failed'):
            run(worker)
        assert worker['renders'] == ['good'] and first_model.cursor == 4
        refs = deepcopy(state['agent_work_refs'])
        state['session_id'] = 'reopened'
        control.prepare_agent_work_refs(plan, state)
        second_model = install(monkeypatch, [happy()[-1]])
        text, meta = run(worker, session='reopened')
        assert text == 'good' and worker['renders'] == ['good']
        assert state['agent_work_refs'] == refs
        assert 'origin' in Path(meta['agent_work_dir']).parts
        assert second_model.cursor == 1
    finally:
        plan.production_context = None


@pytest.mark.parametrize('rework', [False, True])
def test_real_worker_prompt_resumes_after_progress_and_rework_source_changes(worker, monkeypatch, rework):
    from manimind.models import PipelineStage, TaskStatus
    from manimind.prompt_system import build_prompt_bundle, manim_generate_recipe
    from manimind.worker_adapters import ManimWorkerAdapter, WorkerRunResult, _controlled_worker

    plan = worker['plan']
    task = next(item for item in plan.execution_tasks if item.id == 'render.s2.manim')
    segment = next(item for item in plan.segments if item.id == 's2')
    adapter = ManimWorkerAdapter()
    state = work_state(plan)
    if rework:
        state['revisions']['s2'] = 1
        worker['source'].write_text('old approved source', encoding='utf-8')
    control.prepare_agent_work_refs(plan, state)
    plan.production_context = state
    prompts, previous_sources = [], []
    monkeypatch.setattr('manimind.production_quality.require_media_quality', lambda evidence: None)

    @_controlled_worker
    def actual_worker(*, plan, segment, task, session_id, shared_context):
        payload = adapter._scene_payload(plan=plan, segment=segment, task=task,
                                         scene_class='SegmentS2Scene', shared_context=shared_context)
        previous_sources.append(payload['current_source'])
        bundle = build_prompt_bundle(plan=plan, session_id=session_id, role_id=task.owner_role,
            stage=PipelineStage.DISPATCH, recipe=manim_generate_recipe(backend=adapter.backend), payload=payload)
        prompts.append(bundle.user_prompt)
        text, meta = harness.run_worker_agent(cfg=config(), role_id=task.owner_role,
            instructions=bundle.system_prompt, prompt=bundle.user_prompt,
            validate=worker['validate'], validation=lambda: dict(worker['checked']),
            artifacts=worker['artifacts'], repairable=(ValueError,))
        return WorkerRunResult(task.owner_role, segment.id, text, worker['artifacts'](), meta)

    try:
        install(monkeypatch, [*happy(expected_sha256=sha('old approved source') if rework else '')[:3],
                              RuntimeError('fixture rejected after durable render')])
        with pytest.raises(RuntimeError, match='fixture rejected'):
            actual_worker(plan=plan, segment=segment, task=task, session_id='origin', shared_context={})
        task.status, task.blocked_reason, task.blocked_at = TaskStatus.IN_PROGRESS, 'fixture failure', 'later'
        state['session_id'] = 'reopened'
        control.prepare_agent_work_refs(plan, state)
        model = install(monkeypatch, [happy()[-1]])
        result = actual_worker(plan=plan, segment=segment, task=task, session_id='reopened', shared_context={})
        assert result.summary == 'good' and worker['renders'] == ['good'] and model.cursor == 1
        assert prompts[0] == prompts[1]
        assert previous_sources[0]==previous_sources[1]
        assert previous_sources[0]['source_exists'] is rework
        if rework:
            assert previous_sources[0]['parent_source_sha256']==sha('old approved source')
        assert 'origin' in Path(result.metadata['agent_work_dir']).parts
        assert any(isinstance(message, ToolMessage) and message.name == 'render_candidate'
                   for message in model.seen[0])
    finally:
        plan.production_context = None


def test_started_render_without_durable_result_is_not_blindly_repeated(worker, monkeypatch):
    effects = []

    def uncertain(text):
        effects.append(text)
        raise RequestBlocked('fixture interrupted tool')

    install(monkeypatch, happy()[:3])
    with pytest.raises(RequestBlocked, match='fixture interrupted tool'):
        run(worker, validate=uncertain)
    install(monkeypatch, [])
    with pytest.raises(RequestBlocked, match='tool_result_unknown'):
        run(worker, validate=uncertain)
    assert effects == ['good']


def test_stop_request_prevents_tool_side_effect(worker, monkeypatch):
    stop = Path(worker['plan'].runtime_layout.project_context_dir) / 'stop-requested'

    class StopBeforeTool(ScriptedModel):
        def _generate(self, messages, **kwargs):
            stop.parent.mkdir(parents=True, exist_ok=True)
            stop.write_text('stop', encoding='utf-8')
            return super()._generate(messages, **kwargs)

    model = StopBeforeTool(replies=happy())
    monkeypatch.setattr(harness, 'ControlledChatModel', lambda **kwargs: model)
    with pytest.raises(RequestBlocked, match='execution_stop_requested'):
        run(worker)
    assert worker['renders'] == [] and not worker['source'].exists()


def test_evidence_reader_cannot_read_an_unrelated_file(worker, monkeypatch, tmp_path):
    private = tmp_path / 'unrelated.json'
    private.write_text('{"private":"not-for-model"}', encoding='utf-8')
    model = install(monkeypatch, [call('read_evidence', {'path': str(private)}, 'bad-read'), *happy()])
    run(worker)
    feedback = model.seen[1][-1]
    assert feedback.status == 'error' and 'evidence_path_not_allowed' in feedback.content
    assert 'not-for-model' not in feedback.content


def test_real_transport_requests_are_ledgered_and_have_noncredential_evidence(worker, monkeypatch):
    captures = []
    steps = [happy()[0], happy()[2], happy()[3]]

    def send(req, timeout):
        captures.append(json.loads(req.data))
        reply = steps[len(captures) - 1].tool_calls[0]
        return Response({'id': 'request-' + str(len(captures)), 'choices': [{'message': {'content': '',
            'tool_calls': [{'id': reply['id'], 'type': 'function', 'function': {'name': reply['name'],
                'arguments': json.dumps(reply['args'])}}]}}], 'usage': {'prompt_tokens': 10, 'completion_tokens': 4}})

    monkeypatch.setattr('manimind.llm_client._open_model_http', send)
    text, meta = run(worker)
    assert text == 'good' and len(captures) == 3
    assert ledger_summary(Path(worker['plan'].runtime_layout.project_context_dir))['sends'] == 3
    assert meta['token_usage']['input_tokens'] == 30
    assert meta['token_usage']['output_tokens'] == 12
    assert meta['request']['new_sends'] == 3 and len(meta['request']['attempt_ids']) == 3
    events = [json.loads(line) for line in (Path(meta['agent_work_dir'])/'events.jsonl').read_text(encoding='utf-8').splitlines()]
    starts = [row for row in events if row['kind']=='tool_started']
    ends = [row for row in events if row['kind']=='tool_completed']
    assert len(starts) == len(ends) == 3
    for start, end in zip(starts, ends):
        for key in ('work_id','invocation_id','parent_message_id','model_attempt_id','receipt_key','tool_execution_id'):
            assert start[key] == end[key] and start[key] is not None
        assert start['response_origin'] == 'network' and end['elapsed_seconds'] >= 0
    records = sorted((Path(meta['agent_work_dir']) / 'requests').glob('*.json'))
    assert len(records) == 3
    for path in records:
        data = json.loads(path.read_text(encoding='utf-8'))
        assert data['payload']['messages'] and data['payload']['tools']
        assert 'Authorization' not in path.read_text(encoding='utf-8')
        assert config().worker.api_key not in path.read_text(encoding='utf-8')
    _, cached = run(worker)
    assert cached['request']['new_sends'] == 0 and cached['token_usage'] == meta['token_usage']
    assert len(captures) == 3


def test_manual_edit_after_exhausted_repair_requires_fresh_validation_before_submission(worker,monkeypatch):
    def reject_bad(text):
        if text=='bad':
            raise ValueError('too_much_screen_text')
        worker['validate'](text)
    install(monkeypatch,[call('write_source',{'content':'bad'},'write-bad'),
                         call('render_candidate',{'source_sha256':sha('bad')},'render-bad')])
    with pytest.raises(harness.CandidateRejected,match='agent_content_repair_limit') as caught:
        run(worker,validate=reject_bad,limit=0)
    folder=Path(caught.value.metadata['agent_work_dir'])
    assert not (folder/'submission.json').exists()
    (folder/'candidate.txt').write_text('good',encoding='utf-8')
    model=install(monkeypatch,[call('read_source',{},'read-edited'),
                              call('render_candidate',{'source_sha256':sha('good')},'render-edited'),
                              call('submit_candidate',{'source_sha256':sha('good')},'submit-edited')])
    text,meta=run(worker,validate=reject_bad)
    assert text=='good' and worker['renders']==['good']
    assert Path(meta['agent_work_dir'])==folder
    assert any(isinstance(message,ToolMessage) and message.name=='read_source'
               and json.loads(message.content).get('source_sha256')==sha('good')
               for messages in model.seen for message in messages)
    saved=json.loads((folder/'submission.json').read_text(encoding='utf-8'))
    assert saved['source_sha256']==sha('good') and saved['checked']['quality']['status']=='pass'


def test_source_version_conflict_does_not_consume_quality_repair_allowance(worker,monkeypatch):
    def reject_bad(text):
        if text=='bad':raise ValueError('visual_quality_failed')
        worker['validate'](text)
    model=install(monkeypatch,[call('write_source',{'content':'bad'},'write-bad'),
        call('render_candidate',{'source_sha256':sha('bad')},'bad-render'),
        call('patch_source',{'expected_sha256':'stale','old':'bad','new':'good'},'stale-patch'),
        call('read_source',{},'read-current'),
        call('patch_source',{'expected_sha256':sha('bad'),'old':'bad','new':'good'},'patch'),
        call('render_candidate',{'source_sha256':sha('good')},'render'),
        call('submit_candidate',{'source_sha256':sha('good')},'submit')])
    text,meta=run(worker,validate=reject_bad,limit=1)
    assert text=='good' and meta['correction_rounds']==1 and meta['source_conflicts']==1
    assert worker['renders']==['good']


def test_multiple_source_edits_in_one_batch_are_rejected_before_any_write(worker,monkeypatch):
    batch=AIMessage(content='',tool_calls=[
        {'id':'p1','name':'patch_source','args':{'expected_sha256':sha('bad'),'old':'bad','new':'first'}},
        {'id':'p2','name':'patch_source','args':{'expected_sha256':sha('bad'),'old':'bad','new':'second'}}])
    model=install(monkeypatch,[call('write_source',{'content':'bad'},'write'),batch,
        call('read_source',{},'read'),call('patch_source',{'expected_sha256':sha('bad'),'old':'bad','new':'good'},'patch'),
        call('render_candidate',{'source_sha256':sha('good')},'render'),
        call('submit_candidate',{'source_sha256':sha('good')},'submit')])
    text,meta=run(worker,limit=1)
    assert text=='good' and meta['source_conflicts']==1 and meta['correction_rounds']==0
    read=next(message for message in model.seen[3] if isinstance(message,ToolMessage) and message.name=='read_source')
    assert json.loads(read.content)['source']=='bad'


def test_repeated_source_conflicts_are_still_bounded(worker,monkeypatch):
    install(monkeypatch,[call('write_source',{'content':'good'},'write'),
        call('check_source',{'source_sha256':'stale'},'stale-1'),
        call('check_source',{'source_sha256':'stale'},'stale-2')])
    with pytest.raises(harness.CandidateRejected,match='agent_source_conflict_limit'):
        run(worker,limit=1)
    assert worker['renders']==[]


def test_infrastructure_retry_does_not_consume_source_correction_budget(worker,monkeypatch):
    attempts=[]
    def validate(text):
        attempts.append(text)
        if len(attempts)<=2:
            error=ValueError('TypeError: invalid scene argument' if len(attempts)==1 else 'BrokenPipeError: encoder stopped')
            error.quality_diagnostic={'stage':'manim_render' if len(attempts)==1 else 'encoding'}
            raise error
        worker['validate'](text)
    install(monkeypatch,[call('write_source',{'content':'bad'},'write-bad'),
        call('render_candidate',{'source_sha256':sha('bad')},'source-error'),
        call('write_source',{'content':'good','expected_sha256':sha('bad')},'write-good'),
        call('render_candidate',{'source_sha256':sha('good')},'environment-error'),
        call('render_candidate',{'source_sha256':sha('good')},'environment-retry'),
        call('submit_candidate',{'source_sha256':sha('good')},'submit')])
    text,meta=run(worker,validate=validate,limit=1)
    assert text=='good' and meta['correction_rounds']==1
    state=json.loads((Path(meta['agent_work_dir'])/'work-status.json').read_text(encoding='utf-8'))
    assert state['error_counts']['infrastructure']==1 and state['error_counts']['source_repair']==1


def test_exhausted_infrastructure_recovery_keeps_the_correct_owner(worker,monkeypatch):
    from manimind.failure import failure_summary
    def fail(text):
        error=ValueError('BrokenPipeError: encoder stopped')
        error.quality_diagnostic={'stage':'encoding'}
        raise error
    install(monkeypatch,[call('write_source',{'content':'good'},'write'),
        call('render_candidate',{'source_sha256':sha('good')},'env-1'),
        call('render_candidate',{'source_sha256':sha('good')},'env-2')])
    with pytest.raises(harness.CandidateRejected,match='agent_infrastructure_repair_limit') as caught:
        run(worker,validate=fail,limit=1)
    summary=failure_summary(caught.value)
    assert summary['recovery_owner']=='harness' and summary['human_action_required'] is False
    state=json.loads((Path(caught.value.metadata['agent_work_dir'])/'work-status.json').read_text(encoding='utf-8'))
    assert state['failures']==0 and state['error_counts']['infrastructure']==2


def test_replaying_a_prior_environment_error_does_not_recount_or_consume_source_budget(worker,monkeypatch):
    attempts=[]
    def validate(text):
        attempts.append(text)
        if len(attempts)==1:
            error=ValueError('BrokenPipeError: stopped')
            error.quality_diagnostic={'stage':'encoding'}
            raise error
        worker['validate'](text)
    install(monkeypatch,[call('write_source',{'content':'good'},'write'),
        call('render_candidate',{'source_sha256':sha('good')},'failed'),RuntimeError('fixture interruption')])
    with pytest.raises(RuntimeError,match='fixture interruption'):run(worker,validate=validate,limit=1)
    install(monkeypatch,[call('render_candidate',{'source_sha256':sha('good')},'retry'),
        call('submit_candidate',{'source_sha256':sha('good')},'submit')])
    _,meta=run(worker,validate=validate,limit=1)
    state=json.loads((Path(meta['agent_work_dir'])/'work-status.json').read_text(encoding='utf-8'))
    assert state['failures']==0 and state['error_counts']['infrastructure']==1


@pytest.mark.parametrize('detail',['NameError: missing_point','TypeError: invalid color','LaTeX Error: Undefined control sequence'])
def test_manim_source_and_tex_errors_are_not_environment_failures(worker,monkeypatch,detail):
    def fail(text):
        error=ValueError(detail)
        error.quality_diagnostic={'stage':'manim_render','stderr_tail':detail}
        raise error
    install(monkeypatch,[call('write_source',{'content':'bad'},'write'),
        call('render_candidate',{'source_sha256':sha('bad')},'render')])
    with pytest.raises(harness.CandidateRejected,match='agent_content_repair_limit') as caught:
        run(worker,validate=fail,limit=0)
    from manimind.failure import failure_summary
    summary=failure_summary(caught.value)
    assert summary['recovery_owner']=='worker' and summary['human_action_required'] is False
    state=json.loads((Path(caught.value.metadata['agent_work_dir'])/'work-status.json').read_text(encoding='utf-8'))
    assert state['error_counts']['source_repair']==1 and not state['error_counts'].get('infrastructure')


def test_checkpoint_reclamation_releases_disk_but_keeps_latest_state_and_pending_writes(tmp_path):
    import sqlite3
    from langgraph.checkpoint.sqlite import SqliteSaver
    path=tmp_path/'checkpoints.sqlite3'
    with SqliteSaver.from_conn_string(str(path)) as saver:
        saver.setup()
        for index in range(6):
            ident=f'{index:03d}'
            saver.conn.execute('INSERT INTO checkpoints VALUES (?,?,?,?,?,?,?)',
                ('thread','',ident,f'{index-1:03d}' if index else None,'json',b'x'*(2*1024**2),b'{}'))
            saver.conn.execute('INSERT INTO writes(thread_id,checkpoint_ns,checkpoint_id,task_id,task_path,idx,channel,type,value) '
                               'VALUES (?,?,?,?,?,?,?,?,?)',('thread','',ident,'pending','',0,'messages','json',b'current tool write'))
        saver.conn.commit()
        latest=saver.conn.execute('SELECT * FROM checkpoints ORDER BY checkpoint_id DESC LIMIT 1').fetchone()
        latest_write=saver.conn.execute("SELECT * FROM writes WHERE checkpoint_id='005'").fetchone()
    before=path.stat().st_size
    result=harness._reclaim_checkpoints(tmp_path)
    db=sqlite3.connect(path)
    try:
        assert db.execute('SELECT checkpoint_id FROM checkpoints ORDER BY checkpoint_id').fetchall()==[('003',),('004',),('005',)]
        assert db.execute('SELECT * FROM checkpoints ORDER BY checkpoint_id DESC LIMIT 1').fetchone()==latest
        assert db.execute("SELECT * FROM writes WHERE checkpoint_id='005'").fetchone()==latest_write
        assert db.execute('SELECT count(*) FROM writes').fetchone()[0]==3
        assert db.execute("SELECT parent_checkpoint_id FROM checkpoints WHERE checkpoint_id='003'").fetchone()[0] is None
    finally:
        db.close()
    assert result['deleted_checkpoints']==3 and result['reclaimed_bytes']>4*1024**2
    assert path.stat().st_size<before


def test_checkpoint_cleanup_failure_preserves_the_original_file(tmp_path):
    path=tmp_path/'checkpoints.sqlite3'
    path.write_bytes(b'not a valid SQLite database')
    before=path.read_bytes()
    result=harness._reclaim_checkpoints(tmp_path)
    assert result['status']=='deferred' and path.read_bytes()==before


@pytest.mark.parametrize('old_passed',[False,True])
def test_validator_change_rebuilds_slot_but_recovers_corrected_source_not_old_calls_or_evidence(worker,monkeypatch,old_passed):
    plan=worker['plan']
    state=work_state(plan)
    validator=Path(plan.runtime_layout.project_context_dir)/'validator.py'
    validator.parent.mkdir(parents=True,exist_ok=True)
    validator.write_text('first validator',encoding='utf-8')
    state['active_work']['bindings'][str(validator)]=hashlib.sha256(validator.read_bytes()).hexdigest()
    control.prepare_agent_work_refs(plan,state)
    plan.production_context=state
    def validate(text):
        if not old_passed and text=='old':
            raise ValueError('old candidate rejected')
        worker['validate'](text)
    install(monkeypatch,[call('write_source',{'content':'old'},'write-old'),
                         call('render_candidate',{'source_sha256':sha('old')},'render-old'),
                         RuntimeError('fixture stopped before submission')])
    real_scope=harness.current_task
    def earlier_prompt_file_version():
        scope=dict(real_scope())
        scope['identity']={**scope['identity'],'prompt_version':'old-whole-file-version'}
        return scope
    monkeypatch.setattr(harness,'current_task',earlier_prompt_file_version)
    try:
        with pytest.raises((harness.CandidateRejected,RuntimeError)):
            run(worker,validate=validate,limit=0)
        monkeypatch.setattr(harness,'current_task',real_scope)
        old_folder=next(Path(plan.runtime_layout.session_context_root).glob('origin/agent-work/*/*/candidate.txt')).parent
        (old_folder/'candidate.txt').write_text('corrected',encoding='utf-8')
        old_refs=deepcopy(state['agent_work_refs'])
        validator.write_text('second validator',encoding='utf-8')
        state['active_work']['bindings'][str(validator)]=hashlib.sha256(validator.read_bytes()).hexdigest()
        state['session_id']='reopened'
        control.prepare_agent_work_refs(plan,state)
        assert state['agent_work_refs']!=old_refs
        model=install(monkeypatch,[call('read_source',{},'read-recovered'),
                                  call('render_candidate',{'source_sha256':sha('corrected')},'render-current'),
                                  call('submit_candidate',{'source_sha256':sha('corrected')},'submit-current')])
        text,meta=run(worker,session='reopened',validate=validate)
        folder=Path(meta['agent_work_dir'])
        assert folder!=old_folder and text=='corrected'
        assert worker['renders']==(['old'] if old_passed else [])+['corrected']
        assert '已恢复未提交候选' in model.seen[0][-1].content
        assert sha('corrected') in model.seen[0][-1].content
        assert json.loads(model.seen[1][-1].content)['source']=='corrected'
        events=[json.loads(line) for line in (folder/'events.jsonl').read_text(encoding='utf-8').splitlines()]
        recovered=next(row for row in events if row['kind']=='candidate_recovered')
        assert recovered['source_path']==str(old_folder/'candidate.txt') and recovered['status']=='unverified'
        assert (old_folder/'candidate.txt').read_text(encoding='utf-8')=='corrected'
    finally:
        plan.production_context=None


@pytest.mark.parametrize('change',['prompt','dependencies'])
def test_changed_input_does_not_recover_a_candidate_from_another_task_version(worker,monkeypatch,change):
    install(monkeypatch,happy('old'))
    run(worker)
    model=install(monkeypatch,[call('read_source',{},'read-new'),*happy('fresh')])
    plan=worker['plan']
    with request_task(plan,'new-prompt',task_id='render.s2.manim',stage='dispatch',profile='manim',
                      target='s2',dependencies='changed-input' if change=='dependencies' else 'fixed-input',recipe='render'):
        text,_=harness.run_worker_agent(cfg=config(),role_id='manim_worker',instructions='changed rules' if change=='prompt' else 'fixed rules',
            prompt='changed task' if change=='prompt' else 'fixed task',validate=worker['validate'],validation=lambda:dict(worker['checked']),
            artifacts=worker['artifacts'],repairable=(ValueError,))
    assert text=='fresh'
    assert json.loads(model.seen[1][-1].content)['source']==''
    assert '已恢复未提交候选' not in model.seen[0][-1].content


def test_recovering_source_in_new_slot_does_not_bypass_an_unknown_render(worker,monkeypatch):
    plan=worker['plan']
    state=work_state(plan)
    control.prepare_agent_work_refs(plan,state)
    plan.production_context=state
    effects=[]
    def uncertain(text):
        effects.append(text)
        raise RequestBlocked('fixture interrupted tool')
    install(monkeypatch,happy()[:3])
    try:
        with pytest.raises(RequestBlocked,match='fixture interrupted tool'):
            run(worker,validate=uncertain)
        validator=Path(plan.runtime_layout.project_context_dir)/'new-validator.py'
        validator.write_text('new checks',encoding='utf-8')
        state['active_work']['bindings'][str(validator)]=hashlib.sha256(validator.read_bytes()).hexdigest()
        control.prepare_agent_work_refs(plan,state)
        model=install(monkeypatch,[])
        with pytest.raises(RequestBlocked,match='tool_result_unknown:render_candidate'):
            run(worker,validate=uncertain)
        assert model.cursor==0 and effects==['good']
    finally:
        plan.production_context=None


def test_three_tool_path_inlines_static_check_and_returns_a_submittable_receipt(worker, monkeypatch):
    model = install(monkeypatch, [happy()[0], *happy()[2:]])
    checks = []
    run(worker, source_check=checks.append)
    assert model.cursor == 3 and checks == ['good']
    written = json.loads(model.seen[1][-1].content)
    assert written['source_check']['status'] == 'pass' and written['can_render']
    rendered = json.loads(model.seen[2][-1].content)
    assert rendered['can_submit'] and rendered['quality']['status'] == 'pass'
    assert rendered['render_outcome']=='rendered'
    assert rendered['validation_id'] and rendered['render_key'] and rendered['evidence'][0]['exists']


def test_failed_inline_check_keeps_the_saved_sha_for_a_local_patch(worker, monkeypatch):
    model = install(monkeypatch, [call('write_source', {'content':'bad !'}, 'bad'),
        call('patch_source', {'expected_sha256':sha('bad !'), 'old':'bad !', 'new':'good'}, 'fix'),
        *happy()[2:]])
    _, meta = run(worker, source_check=lambda text: compile(text, 'candidate.py', 'exec'))
    failure = json.loads(model.seen[1][-1].content)
    assert failure['source_sha256'] == sha('bad !') and failure['stage'] == 'source_check'
    assert failure['quality_diagnostics'][0]['line'] == 1
    assert worker['renders'] == ['good'] and meta['error_counts']['source_repair'] == 1


@pytest.mark.parametrize('ensure_ascii,indent,large_feedback', [(False,2,False), (True,2,False), (True,None,False), (False,2,True)])
def test_semantic_check_locates_escaped_markup_and_rechecks_each_exact_patch(worker, monkeypatch, ensure_ascii, indent, large_feedback):
    from manimind.swiss_production import compose_shot
    from production_fixtures import swiss_slots, shot_plan_reply
    slots = swiss_slots()
    slots['css'] += '\n/* '+('unrelated CSS '*100)+' */'
    slots['markup'] = '中文😀\n'+slots['markup'].replace('id="head"','id="shot-head"').replace('id="chart"','id="shot-chart"')
    slots.update(head=1,chart=1)
    original = json.dumps(slots,ensure_ascii=ensure_ascii,indent=indent)
    shot = shot_plan_reply([{'segment_id':'test','narration':'测试原稿','duration_seconds':18}])['swiss_shots'][0]

    class PreciseRepair(ScriptedModel):
        source: str = original
        diagnostics: list = Field(default_factory=list)

        def _generate(self, messages, **kwargs):
            if self.cursor in (1,2):
                feedback = json.loads(messages[-1].content)
                diagnostic = feedback['quality_diagnostics'][0]
                self.diagnostics.append(diagnostic)
                assert feedback['source_sha256']==sha(self.source)
                assert diagnostic['field']=='markup' and diagnostic['line']>0
                assert diagnostic['missing_ids']==(['head','chart'] if self.cursor==1 else ['chart'])
                if large_feedback:
                    assert feedback['details_truncated'] is True
                issue = diagnostic['issues'][0]
                start, end = issue['source_offset'], issue['source_end_offset']
                old = self.source[start:end]
                assert json.loads('"'+old+'"')==issue['element']
                assert 'shot-'+issue['expected'] in issue['source_excerpt']
                assert issue['line']==self.source.count('\n',0,start)+1
                assert issue['column']==start-self.source.rfind('\n',0,start)
                new = old.replace('shot-'+issue['expected'],issue['expected'])
                self.replies[self.cursor] = call('patch_source',{'expected_sha256':sha(self.source),'old':old,'new':new},'fix-'+issue['expected'])
                self.source = self.source.replace(old,new,1)
                if self.cursor==2:
                    self.replies[3:] = happy(self.source)[2:]
            return super()._generate(messages,**kwargs)

    model = PreciseRepair(replies=[call('write_source',{'content':original},'write'),call('patch_source'),call('patch_source')])
    monkeypatch.setattr(harness,'ControlledChatModel',lambda **kwargs:model)
    def check(text):
        try:
            compose_shot(json.loads(text),shot)
        except ValueError as exc:
            if large_feedback:
                exc.quality_diagnostic['context'] = {str(index):'x'*2000 for index in range(12)}
            raise
    text, meta = run(worker,source_check=check)
    assert json.loads(text)['head']==1 and json.loads(text)['chart']==1
    assert worker['renders']==[text] and meta['error_counts']['source_repair']==2
    assert len(model.diagnostics)==2


def test_semantic_check_without_a_location_does_not_blame_the_first_lines(worker, monkeypatch):
    install(monkeypatch,[call('write_source',{'content':'irrelevant first line\ninvalid tail'},'write'),RuntimeError('fixture done')])
    def check(text):
        raise ValueError('semantic_check_failed')
    with pytest.raises(RuntimeError,match='fixture done'):
        run(worker,source_check=check)
    diagnostic = json.loads(next((Path(worker['plan'].runtime_layout.session_context_root)/'origin/agent-work').glob('**/diagnostics/*.json')).read_text(encoding='utf-8'))['quality_diagnostics'][0]
    assert diagnostic['line'] is None and diagnostic['source_excerpt']==''


def test_html_slots_and_decoded_field_patches_do_not_require_json_escaping(worker, monkeypatch):
    from manimind.swiss_production import compose_shot
    from production_fixtures import swiss_slots, shot_plan_reply
    slots=swiss_slots()
    slots['markup']=slots['markup'].replace('id="head"','id="old-head"')
    source=json.dumps(slots,ensure_ascii=False,indent=2)
    corrected=source.replace('id=\\"old-head\\"','id=\\"head\\"')
    shot=shot_plan_reply([{'segment_id':'test','narration':'测试原稿','duration_seconds':18}])['swiss_shots'][0]
    model=install(monkeypatch,[call('write_slots',slots,'slots'),call('read_source',{'field':'markup'},'read-markup'),
        call('patch_source',{'expected_sha256':sha(source),'field':'markup','old':'id="old-head"','new':'id="head"'},'patch'),
        *happy(corrected)[2:]])
    text,meta=run(worker,role='html_worker',source_check=lambda value:compose_shot(json.loads(value),shot))
    assert text==corrected and worker['renders']==[corrected]
    assert json.loads(model.seen[2][-1].content)['source']==slots['markup']
    assert json.loads(text)['css']==slots['css'] and json.loads(text)['cue_code']==slots['cue_code']
    assert meta['error_counts']['source_repair']==1


def test_javascript_property_error_during_export_repairs_source_instead_of_repeating_render(worker, monkeypatch):
    good='const progress=$(".path-progress");progress.style.width="1%";'
    bad=good.replace('$("','$$("')
    def validate(text):
        if text==bad:
            error=ValueError('Capture failed: Cannot set properties of undefined (setting width)')
            error.quality_diagnostic={'stage':'frame_export','issues':[str(error)]}
            raise error
        worker['validate'](text)
    model=install(monkeypatch,[call('write_source',{'content':bad},'write'),
        call('render_candidate',{'source_sha256':sha(bad)},'failed'),
        call('patch_source',{'expected_sha256':sha(bad),'old':'$$("','new':'$("'},'fix'),
        *happy(good)[2:]])
    text,meta=run(worker,validate=validate)
    feedback=json.loads(model.seen[2][-1].content)
    assert feedback['category']=='source_repair' and feedback['recovery_owner']=='worker'
    assert text==good and worker['renders']==[good]
    assert meta['error_counts'].get('infrastructure',0)==0


@pytest.mark.parametrize('kind',['stale','ambiguous'])
def test_decoded_field_patch_keeps_sha_and_unique_match_guards(worker, monkeypatch, kind):
    source=json.dumps({'markup':'<i></i><i></i>','css':'unchanged','cue_code':'unchanged'})
    install(monkeypatch,[call('write_source',{'content':source},'write'),
        call('patch_source',{'expected_sha256':sha(source) if kind=='ambiguous' else 'stale','field':'markup',
                             'old':'<i>','new':'<b>'},'bad-patch'),RuntimeError('fixture done')])
    with pytest.raises(RuntimeError,match='fixture done'):
        run(worker,role='html_worker')
    candidate=next((Path(worker['plan'].runtime_layout.session_context_root)/'origin/agent-work').glob('**/candidate.txt'))
    assert candidate.read_text(encoding='utf-8')==source and not worker['renders']


def test_registered_evidence_pages_use_the_frozen_report_and_invalid_reads_do_not_spend_quality_repairs(worker, monkeypatch):
    class EvidenceReader(ScriptedModel):
        def _generate(self, messages, **kwargs):
            if self.cursor == 4:
                page = json.loads(messages[-1].content)
                self.replies[self.cursor] = call('read_evidence', {'cursor':page['next_cursor'],'length':20}, 'page2')
                worker['report'].write_text('changed mutable output',encoding='utf-8')
            return super()._generate(messages, **kwargs)
    model = EvidenceReader(replies=[call('read_evidence', {'evidence_id':'missing'}, 'bad-read'),
        happy()[0], happy()[2], call('read_evidence', {'evidence_id':'qa.current','length':20}, 'page1'),
        call('read_evidence'), RuntimeError('stop after reading')])
    monkeypatch.setattr(harness, 'ControlledChatModel', lambda **kwargs:model)
    with pytest.raises(RuntimeError,match='stop after reading'):
        run(worker, limit=0)
    first, second = [json.loads(model.seen[index][-1].content) for index in (4,5)]
    assert first['sha256'] == second['sha256'] and second['offset'] == 20
    assert second['text'] != 'changed mutable output'


def test_design_diagnostics_do_not_reject_or_rerender_a_valid_candidate(worker, monkeypatch):
    model = install(monkeypatch, happy())
    def validate(text):
        worker['validate'](text)
        quality = worker['checked']['quality']
        quality.update(status='warn', technical_status='pass',
                       issues=[{'reason':'too_many_small_labels'}])
        worker['report'].write_text(json.dumps(quality), encoding='utf-8')
    text, meta = run(worker, validate=validate)
    assert text == 'good' and worker['renders'] == ['good']
    assert model.cursor == 4
    assert meta['worker_validation']['quality']['status'] == 'warn'
    assert Path(meta['agent_work_dir'], 'submission.json').is_file()
