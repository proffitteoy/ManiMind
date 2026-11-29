"""Narrative choices, input boundaries and default entry points on the real Graph."""
from copy import deepcopy
import json
from pathlib import Path
import pytest
from production_fixtures import install_media_tools
from test_execution_control import plan
from test_executor_review_flow import _install_executor_stubs
from test_production_graph import send, confirm_sentences
from manimind import production_control as control
from manimind.production_graph import database_path, snapshot, update


@pytest.fixture
def narrative_plan(plan, monkeypatch):
    from manimind import role_executor as executor
    from production_fixtures import NARRATIVE
    _install_executor_stubs(monkeypatch)
    control.state_path(plan).unlink()  # This fixture exercises a newly created project.
    plan.source_bundle.creative_brief = {'central_question': NARRATIVE['central_question'],
        'communication_goal': '理解给定构造的意义', 'default_exclusions': ['不推进问题的实现细节']}
    original = executor.call_json_role
    calls = []
    options = {'content_selection': [
        {'id': 'core', 'title': '核心构造', 'decision': 'KEEP', 'reason': '回答核心问题',
         'explanation': '可信事实。', 'required_conditions': ['保持原结论范围'],
         'sources': [{'path': plan.source_bundle.paper_path, 'quote': '可信事实。'}]},
        {'id': 'branch', 'title': '实现支线', 'decision': 'OMIT', 'reason': '不推进核心问题',
         'explanation': 'OMITTED_TECHNICAL_BRANCH', 'required_conditions': [], 'sources': []}],
        'routes': [{'id': name, 'title': title, 'rationale': '从具体问题推进', **NARRATIVE,
                    'content_ids': ['core'], 'narrative_arc': ['建立问题', '观察构造', '回答问题']}
                   for name, title in [('A', '直观实验'), ('B', '数学问题驱动')]]}
    def call(**kwargs):
        calls.append(kwargs['recipe'].name)
        if kwargs['recipe'].name == 'narrative-options':
            return deepcopy(options), {'model': 'offline-planner'}
        result, meta = original(**kwargs)
        if kwargs['recipe'].name == 'script-preflight':
            result['evidence_checks'].extend({'name': name, 'status': 'ok', 'evidence': '具体构造逐步回答核心问题'}
                for name in ('mainline_relevance', 'abstraction_level', 'cognitive_continuity'))
        return result, meta
    monkeypatch.setattr(executor, 'call_json_role', call)
    return plan, calls, options


def test_narrative_graph_stops_before_writing_and_resumes_across_sessions(narrative_plan):
    from manimind.context_assembly import approved_narrative
    plan, calls, _ = narrative_plan
    current = send(plan, 'continue')
    assert current['narrative_first_required'] is True
    assert current['narrative_options']['routes'][0]['id'] == 'A'
    assert current['checkpoint'] == 'narrative' and current['status'] == 'waiting_for_human'
    assert not control._read(plan, 'narration.script')
    assert 'continuous-script' not in calls
    assert [r['recipes'] for r in current['work_list']['allowed'] if r['task_id'] == 'plan.storyboard']
    before = snapshot(plan).config, deepcopy(control.load_control(plan))
    with pytest.raises(ValueError, match='narrative_route_choice_required'):
        send(plan, 'approve')
    assert (snapshot(plan).config, control.load_control(plan)) == before
    approved_state = send(plan, 'approve', route_id='B')
    assert approved_state['action'] == 'script' and approved_state['narrative_options'] is None
    reopened = deepcopy(plan)
    assert approved_narrative(reopened)['route']['id'] == 'B'
    current = send(reopened, 'continue')
    assert current['checkpoint'] == 'script'
    assert calls.count('narrative-options') == 1 and 'planner-brief' not in calls
    assert control._read(reopened, 'narration.script')['production_quality']['narrative_decision_sha256']


def test_new_project_cannot_start_without_human_creative_brief(plan, monkeypatch):
    from manimind import role_executor as executor
    control.state_path(plan).unlink()
    _install_executor_stubs(monkeypatch)
    monkeypatch.setattr(__import__('manimind.ingest', fromlist=['run_ingest_stage']), 'run_ingest_stage', lambda **_: pytest.fail('missing brief must precede research'))
    assert control.status(plan)['narrative_first_required'] is True
    with pytest.raises(ValueError, match='creative_brief_required_for_new_project'):
        send(plan, 'continue')
    assert not database_path(plan).exists() and not control.state_path(plan).exists()
    control.ensure_control(plan)
    before = snapshot(plan).config, control.load_control(plan)
    with pytest.raises(ValueError, match='creative_brief_required_for_new_project'):
        send(plan, 'continue')
    assert (snapshot(plan).config, control.load_control(plan)) == before


def test_existing_project_keeps_its_original_flow_without_a_brief(plan, monkeypatch):
    _install_executor_stubs(monkeypatch)
    assert not control.status(plan).get('narrative_first_required')
    assert not plan.source_bundle.creative_brief
    assert send(plan, 'continue')['checkpoint'] == 'script'


def test_narrative_project_retains_all_downstream_gates_through_delivery(narrative_plan, monkeypatch):
    plan, _, _ = narrative_plan
    install_media_tools(monkeypatch)
    monkeypatch.setattr('manimind.post_produce.export_batch_preview', lambda p, s, t: {'video': 'fixture.mp4'})
    monkeypatch.setattr('manimind.post_produce.export_review_video', lambda p, s: {'video': 'fixture-final.mp4'})
    seen, recording = [], None
    for _ in range(10):
        current = send(plan, 'continue')
        if current['status'] == 'complete': break
        assert current['status'] == 'waiting_for_human'
        checkpoint = current['checkpoint']
        seen.append(checkpoint)
        if checkpoint == 'narrative':
            send(plan, 'approve', route_id='A')
            continue
        if checkpoint == 'audio':
            confirm_sentences(plan)
            recording = Path(control.status(plan)['audio_master']).read_bytes()
        if checkpoint == 'storyboard': control.samples(plan, 'offline-resume', 'fixture')
        send(plan, 'approve', listening_checks={'whole_recording': True} if checkpoint == 'audio' else None)
    control.require_delivery_approval(plan)
    assert control.status(plan)['status'] == 'complete'
    assert seen[:3] == ['narrative', 'script', 'audio'] and seen[-1] == 'final'
    assert Path(control.status(plan)['audio_master']).read_bytes() == recording


@pytest.mark.parametrize('recipe_name', ['continuous_script_recipe', 'humanizer_edit_recipe', 'script_repair_recipe'])
def test_all_writing_requests_filter_omitted_research_but_reviewer_keeps_it(narrative_plan, recipe_name):
    from manimind import prompt_system
    from manimind.models import PipelineStage
    plan, _, _ = narrative_plan
    send(plan, 'continue'); send(plan, 'approve', route_id='A')
    marker = 'OMITTED_TECHNICAL_BRANCH'
    payload = {key: marker for key in ('research_summary', 'glossary_terms', 'formula_catalog', 'story_beats',
        'source_highlights', 'segments', 'seed_storyboard_outline', 'production_brief')}
    payload.update(documents=[{'excerpt': marker}], humanizer_task={'reconstruction': marker,
        'measured_feedback': {'status': 'pass', 'measurement': {'words': 4}, 'source_index': marker}},
        mathematical_audit={'status': 'pass', 'audit': marker},
        local_validation_error={'error_type': 'ValueError', 'message': '补全已选条件', 'traceback': marker},
        full_narration='当前稿件', candidate={'segments': [], 'narrative_contract': {}},
        audit={'humanizer_review': {'checks': [{'status': 'fail', 'quote': '当前稿件',
            'reason': '补全已选结论条件', 'evidence': marker}]}})
    bundle = prompt_system.build_prompt_bundle(plan=plan, session_id='reopened', role_id='coordinator',
        stage=PipelineStage.PLAN, recipe=getattr(prompt_system, recipe_name)(), payload=payload)
    assert marker not in bundle.user_prompt + bundle.system_prompt
    assert '保持原结论范围' in bundle.user_prompt and '可信事实。' in bundle.user_prompt
    assert 'measurement' in bundle.user_prompt
    assert not bundle.packet['context_specs']
    reviewer = prompt_system.build_prompt_bundle(plan=plan, session_id='reopened', role_id='reviewer',
        stage=PipelineStage.PLAN, recipe=prompt_system.script_audit_recipe(narration_only=True), payload=payload)
    assert marker in reviewer.user_prompt


def test_human_can_edit_route_and_selection_without_rerunning_research(narrative_plan):
    from manimind.context_assembly import approved_narrative
    plan, calls, options = narrative_plan
    send(plan, 'continue')
    state = control.load_control(plan)
    state.update(reaudit_script=True, script_draft='obsolete-draft.json')
    with control.project_lock(plan): update(plan, state)
    route = {**options['routes'][0], 'throughline': '用户亲自指定的解释顺序'}
    selection = deepcopy(options['content_selection'])
    selection[0]['required_conditions'].append('用户要求保留的条件')
    send(plan, 'approve', route=route, content_selection=selection)
    assert approved_narrative(plan)['route']['throughline'] == route['throughline']
    assert '用户要求保留的条件' in approved_narrative(plan)['selected_content'][0]['required_conditions']
    assert not control.load_control(plan)['reaudit_script'] and 'script_draft' not in control.load_control(plan)
    assert calls.count('narrative-options') == 1


def test_narrative_terminal_requires_selection_and_can_continue_with_chosen_route(narrative_plan, tmp_path, monkeypatch):
    from manimind import simple_console as ui
    plan, _, _ = narrative_plan
    send(plan, 'continue')
    manifest = tmp_path / 'manifest.json'
    manifest.write_text('{}', encoding='utf-8')
    monkeypatch.setattr(ui, 'load_project_plan', lambda path: plan)
    answers, runs = iter(['继续', '选择路线 B', '退出']), []
    def run(p, manifest, session, command):
        runs.append(command)
        control.advance(p, session, str(manifest))
    ui.run_console(manifest, 'offline-resume', read=lambda _: next(answers), open_file=lambda _: None, run_part=run)
    assert runs == ['run-to-review']
    assert control.load_control(plan)['checkpoint'] == 'script'


def test_direct_script_adapter_cannot_bypass_narrative_approval(narrative_plan, monkeypatch):
    from manimind import role_executor as executor
    from manimind.context_assembly import PromptSectionCache
    plan, _, _ = narrative_plan
    monkeypatch.setattr(executor, 'call_json_role', lambda **kwargs: pytest.fail('approval must precede model calls'))
    with pytest.raises(ValueError, match='narrative_approval_required'):
        from manimind.stages.plan import run_script_stage
        run_script_stage(plan=plan, session_id='bypass', cfg=None, prompt_cache=PromptSectionCache())


def test_legacy_storyboard_recipe_cannot_bypass_narrative_filter(narrative_plan):
    from manimind.prompt_system import build_prompt_bundle, coordinator_recipe
    from manimind.models import PipelineStage
    plan, _, _ = narrative_plan
    with pytest.raises(ValueError, match='narrative_first_requires_continuous_script'):
        build_prompt_bundle(plan=plan, session_id='bypass', role_id='coordinator',
            stage=PipelineStage.PLAN, recipe=coordinator_recipe(), payload={'research_summary': 'unfiltered'})


@pytest.mark.parametrize('change', ['options', 'brief', 'source', 'version'])
def test_changed_narrative_inputs_or_immutable_version_cannot_write(narrative_plan, monkeypatch, change):
    from manimind import role_executor as executor
    from manimind.context_assembly import approved_narrative
    plan, _, _ = narrative_plan
    send(plan, 'continue'); send(plan, 'approve', route_id='A')
    if change == 'options':
        options = control._read(plan, 'narrative.options')
        options['routes'][0]['throughline'] = '偷偷替换路线'
        control._write(plan, 'narrative.options', options)
    elif change == 'brief':
        plan.source_bundle.creative_brief['communication_goal'] = '更换传播目标'
    elif change == 'source':
        Path(plan.source_bundle.paper_path).write_text('已变化的事实。', encoding='utf-8')
    else:
        Path(control.load_control(plan)['versions']['narrative']['path']).write_text('{}', encoding='utf-8')
    monkeypatch.setattr(executor, 'call_json_role', lambda **kwargs: pytest.fail('stale narrative cannot send'))
    with pytest.raises((ValueError, RuntimeError)):
        approved_narrative(plan)
    with pytest.raises((ValueError, RuntimeError)):
        send(plan, 'continue')


def test_returning_narrative_revokes_downstream_approval_and_keeps_research(narrative_plan):
    plan, calls, _ = narrative_plan
    send(plan, 'continue'); send(plan, 'approve', route_id='A'); send(plan, 'continue'); send(plan, 'approve')
    research = deepcopy(control._read(plan, 'research.summary'))
    send(plan, 'return', checkpoint='narrative', reason='改从数学问题切入')
    assert not control.load_control(plan)['approvals']
    assert 'narrative' not in control.load_control(plan)['versions']
    assert send(plan, 'continue')['checkpoint'] == 'narrative'
    assert control._read(plan, 'research.summary') == research
    assert calls.count('narrative-options') == 2 and calls.count('lead-summary') == 1


@pytest.mark.parametrize('change', ['omitted', 'missing_keep', 'quote', 'one_route', 'duplicate_id'])
def test_invalid_narrative_choices_are_rejected(narrative_plan, change):
    from manimind.context_assembly import validate_narrative_options
    plan, _, options = narrative_plan
    options = deepcopy(options)
    if change == 'omitted': options['routes'][0]['content_ids'].append('branch')
    if change == 'missing_keep': options['routes'][0]['content_ids'] = ['branch']
    if change == 'quote': options['content_selection'][0]['sources'][0]['quote'] = '捏造的引文'
    if change == 'one_route': options['routes'].pop()
    if change == 'duplicate_id': options['routes'][1]['id'] = 'A'
    with pytest.raises(ValueError): validate_narrative_options(plan, options)


def test_narrative_failure_needs_a_location_and_actionable_suggestion(narrative_plan):
    from manimind.context_assembly import narrative_decision
    from manimind.production_quality import require_narrative_audit
    plan, _, options = narrative_plan
    send(plan, 'continue')
    approved = narrative_decision(plan, options, route_id='A')
    candidate = {'narrative_contract': {key: approved['route'][key] for key in
        ('central_question', 'throughline', 'ending_answer')}, 'segments': [{'segment_id': 's1', 'narration': '跑偏支线。'}]}
    audit = {'evidence_checks': [{'name': 'mainline_relevance', 'status': 'block', 'evidence': '没有推进核心问题'}]}
    with pytest.raises(ValueError, match='narrative_audit_location_required'):
        require_narrative_audit(audit, candidate, approved)
    audit['evidence_checks'][0]['findings'] = [{'segment_id': 's1', 'quote': '跑偏支线。',
        'reason': '没有推进核心问题', 'suggestion': '删除支线，接着解释核心构造'}]
    with pytest.raises(ValueError, match='narrative_audit_blocked'):
        require_narrative_audit(audit, candidate, approved)
