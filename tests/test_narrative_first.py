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


@pytest.mark.parametrize('action', ['facts','narrative','script'])
def test_humanizer_inputs_follow_runtime_and_project_evidence(plan, action):
    from manimind import humanizer
    evidence = Path(plan.runtime_layout.project_context_dir)/'humanizer-evidence.json'
    evidence.write_text('{}', encoding='utf-8')
    before = control._work_bindings(plan, action)
    assert str(humanizer.RESOURCES/'SOURCE.json') in before
    assert str(Path(humanizer.__file__).resolve()) in before
    evidence.write_text('{"changed":true}', encoding='utf-8')
    assert (before != control._work_bindings(plan, action)) == (action != 'facts')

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
        'measured_feedback': {'status': 'measured', 'measurement': {'words': 4}, 'source_index': marker,
            'detail': 'summary', 'presentation': {'display_math_blocks': 2},
            'diagnostics': {'repeated_prose_line_count': 3},
            'capabilities': {'semantic_coherence': 'content_review_required'}}},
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
    sent=json.loads(bundle.user_prompt.split('输入载荷（JSON）：\n',1)[1])
    for key in ('detail','presentation','diagnostics','capabilities'):
        assert sent['humanizer_task']['measured_feedback'][key]==payload['humanizer_task']['measured_feedback'][key]
    assert not bundle.packet['context_specs']
    reviewer = prompt_system.build_prompt_bundle(plan=plan, session_id='reopened', role_id='reviewer',
        stage=PipelineStage.PLAN, recipe=prompt_system.script_audit_recipe(narration_only=True), payload=payload)
    assert marker in reviewer.user_prompt


@pytest.mark.parametrize('recipe_name', ['continuous_script_recipe', 'humanizer_edit_recipe', 'script_repair_recipe'])
def test_user_guide_reaches_planner_and_every_writer_without_reference_branches(narrative_plan,tmp_path,monkeypatch,recipe_name):
    from manimind import prompt_system, role_executor
    from manimind.models import InputDocument, PipelineStage
    plan,_,_=narrative_plan
    guide=tmp_path/'note.md'
    text='用户主线：Laplace 局部平衡 → Fourier 演化 → Hodge 全局障碍 → 持续性。'
    guide.write_text(text,encoding='utf-8')
    reference=tmp_path/'reference.md'
    reference.write_text('REFERENCE_BRANCH_MUST_NOT_BECOME_THE_SCRIPT',encoding='utf-8')
    plan.source_bundle.documents=[InputDocument(plan.source_bundle.paper_path),
        InputDocument(str(guide),role='arrangement_guide'),InputDocument(str(reference),role='reference')]
    planner_inputs=[]
    original=role_executor.call_json_role
    def call(**kwargs):
        if kwargs['recipe'].name=='narrative-options':
            planner_inputs.extend(kwargs['payload']['production_brief'])
        return original(**kwargs)
    monkeypatch.setattr(role_executor,'call_json_role',call)
    send(plan,'continue');send(plan,'approve',route_id='A')
    assert [(r['role'],r['text']) for r in planner_inputs]==[('arrangement_guide',text)]
    bundle=prompt_system.build_prompt_bundle(plan=plan,session_id='guide',role_id='coordinator',
        stage=PipelineStage.PLAN,recipe=getattr(prompt_system,recipe_name)(),
        payload={'production_brief':[{'text':'UNTRUSTED_PAYLOAD_BRIEF'}],
                 'documents':[{'excerpt':reference.read_text(encoding='utf-8')}]})
    assert text in bundle.user_prompt
    assert 'REFERENCE_BRANCH_MUST_NOT_BECOME_THE_SCRIPT' not in bundle.user_prompt
    assert 'UNTRUSTED_PAYLOAD_BRIEF' not in bundle.user_prompt
    assert 'arrangement_guide 决定主线与解释顺序' in bundle.system_prompt
    assert guide.read_text(encoding='utf-8')==text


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


@pytest.mark.parametrize('recipe_name', ['continuous_script_recipe', 'humanizer_edit_recipe', 'script_repair_recipe'])
def test_writing_requests_preserve_human_revision_instructions(narrative_plan, recipe_name):
    from manimind import prompt_system
    from manimind.models import PipelineStage
    plan, _, _ = narrative_plan
    send(plan, 'continue'); send(plan, 'approve', route_id='A'); send(plan, 'continue')
    reason = '开头不要预设观众读过论文，减少不推进主线的技术细节。'
    send(plan, 'return', checkpoint='script', reason=reason)
    bundle = prompt_system.build_prompt_bundle(plan=plan, session_id='offline-resume', role_id='coordinator',
        stage=PipelineStage.PLAN, recipe=getattr(prompt_system, recipe_name)(), payload={'full_narration': '当前改稿'})
    assert bundle.packet['human_feedback']['reason'] == reason
    assert reason in bundle.system_prompt
    assert '可信事实。' in bundle.user_prompt


@pytest.mark.parametrize(('route_id', 'answer'), [
    ('B', 'B'), ('B', '选择路线 B'), ('B', '选择路线B'),
    ('R2', 'R2'), ('R2', '选择路线 R2'), ('R2', '选择路线R2'),
    ('R2_parameters_decide', 'R2'), ('R2_parameters_decide', '选择路线 R2'),
    ('R2_parameters_decide', 'R2_parameters_decide')])
def test_narrative_terminal_requires_selection_and_can_continue_with_chosen_route(narrative_plan, tmp_path, monkeypatch, route_id, answer):
    from manimind import simple_console as ui
    from manimind.context_assembly import approved_narrative
    plan, calls, options = narrative_plan
    options['routes'][1]['id'] = route_id
    send(plan, 'continue')
    manifest = tmp_path / 'manifest.json'
    manifest.write_text('{}', encoding='utf-8')
    monkeypatch.setattr(ui, 'load_project_plan', lambda path: plan)
    answers, runs = iter(['继续', 'R9', answer, '退出']), []
    def run(p, manifest, session, command):
        runs.append(command)
        control.advance(p, session, str(manifest))
    ui.run_console(manifest, 'offline-resume', read=lambda _: next(answers), open_file=lambda _: None, run_part=run)
    assert runs == ['run-to-review']
    assert control.load_control(plan)['checkpoint'] == 'script'
    assert approved_narrative(plan)['route']['id'] == route_id
    assert calls.count('narrative-options') == 1
    assert not control.load_control(plan)['feedback']


def test_narrative_terminal_rejects_ambiguous_short_id(narrative_plan, tmp_path, monkeypatch, capsys):
    from manimind import simple_console as ui
    plan, calls, options = narrative_plan
    options['routes'][1]['id'] = 'R2_first'
    options['routes'].append({**deepcopy(options['routes'][1]), 'id': 'R2_second'})
    send(plan, 'continue')
    manifest = tmp_path / 'manifest.json'
    manifest.write_text('{}', encoding='utf-8')
    monkeypatch.setattr(ui, 'load_project_plan', lambda path: plan)
    answers = iter(['R2', '退出'])
    ui.run_console(manifest, 'offline-resume', read=lambda _: next(answers), open_file=lambda _: None,
        run_part=lambda *args: pytest.fail('ambiguous choices must not execute work'))
    assert '路线 ID 不唯一' in capsys.readouterr().out
    assert control.load_control(plan)['checkpoint'] == 'narrative'
    assert not control.load_control(plan)['approvals'] and not control.load_control(plan)['feedback']
    assert calls.count('narrative-options') == 1


def test_narrative_terminal_preserves_natural_language_feedback(narrative_plan, tmp_path, monkeypatch):
    from manimind import simple_console as ui
    plan, calls, _ = narrative_plan
    send(plan, 'continue')
    manifest = tmp_path / 'manifest.json'
    manifest.write_text('{}', encoding='utf-8')
    monkeypatch.setattr(ui, 'load_project_plan', lambda path: plan)
    feedback = '改成从实验结果切入'
    answers = iter(['修改 ' + feedback, '退出'])
    def run(p, manifest, session, command):
        control.advance(p, session, str(manifest))
    ui.run_console(manifest, 'offline-resume', read=lambda _: next(answers), open_file=lambda _: None, run_part=run)
    state = control.load_control(plan)
    assert state['checkpoint'] == 'narrative' and state['revisions']['narrative'] == 1
    assert json.loads(Path(state['feedback'][0]['path']).read_text(encoding='utf-8'))['reason'] == feedback
    assert calls.count('narrative-options') == 2


@pytest.mark.parametrize('newline',['\n','\r\n'])
def test_user_file_starts_at_script_confirmation_without_routes_or_models(narrative_plan,tmp_path,monkeypatch,newline):
    import hashlib
    from manimind import role_executor
    from manimind.console_controller import editable_script
    from manimind.production_quality import require_preproduction,fingerprint,script_content
    plan,_,_=narrative_plan
    source=tmp_path/'我的讲稿.md'
    text=f'我的原稿，从这里开始。{newline}{newline}公式 $L=D-A$ 保持原样。'
    source.write_bytes(text.encode('utf-8'))
    with monkeypatch.context() as isolated:
        isolated.setattr(role_executor,'call_json_role',lambda **_:pytest.fail('human entry must not call models'))
        isolated.setattr(role_executor,'load_llm_runtime_config',lambda:pytest.fail('human entry needs no models'))
        current=send(plan,'use_script',path=str(source),sha256=hashlib.sha256(source.read_bytes()).hexdigest())
    assert current['status']=='waiting_for_human' and current['checkpoint']=='script'
    assert not current['approvals'] and not control._read(plan,'narrative.options')
    script=control._read(plan,'narration.script')
    assert script['full_narration']==text and source.read_bytes().decode('utf-8')==text
    assert editable_script(plan,current)[0]==source
    assert all(t['status']=='pending' for t in current['task_results'] if t['stage']=='summarize')
    require_preproduction(script,plan)
    with pytest.raises(RuntimeError,match='production_checkpoints_required'):
        control.require_delivery_approval(plan)
    edited=text+'\n\n这一段由我修改。'
    source.write_bytes(edited.encode('utf-8'))
    base=fingerprint(script_content(script['script_outline'],script['narrative_contract']))
    send(plan,'import_script',base_sha256=base,text=edited)
    current=send(plan,'continue')
    assert current['checkpoint']=='script' and not current['approvals']
    assert control._read(plan,'narration.script')['full_narration']==edited
    assert editable_script(plan,current)[0]==source
    assert send(plan,'approve')['action']=='audio'


@pytest.mark.parametrize('after_approval',[False,True])
def test_changed_saved_manuscript_cannot_approve_or_start_old_audio(narrative_plan,tmp_path,after_approval):
    import hashlib
    plan,_,_=narrative_plan
    source=tmp_path/'我的讲稿.md'
    source.write_bytes('原先保存的讲稿。'.encode('utf-8'))
    send(plan,'use_script',path=str(source),sha256=hashlib.sha256(source.read_bytes()).hexdigest())
    if after_approval:
        send(plan,'approve')
    source.write_bytes('新版以古诗收束。\n天地从来无空地，新芽尽发旧坟茔。'.encode('utf-8'))
    before=deepcopy(control.load_control(plan))
    with pytest.raises(ValueError,match='manuscript_not_imported'):
        if after_approval:
            control.begin_stage(plan,control.load_control(plan))
        else:
            send(plan,'approve')
    assert control.load_control(plan)==before


def test_user_file_entry_keeps_listening_and_final_gates_through_delivery(narrative_plan,tmp_path,monkeypatch):
    import hashlib
    plan,_,_=narrative_plan
    install_media_tools(monkeypatch)
    monkeypatch.setattr('manimind.post_produce.export_batch_preview',lambda p,s,t:{'video':'fixture.mp4'})
    monkeypatch.setattr('manimind.post_produce.export_review_video',lambda p,s:{'video':'fixture-final.mp4'})
    source=tmp_path/'manual.md';source.write_bytes('用户完整讲稿。\n\n第二段继续解释。'.encode())
    current=send(plan,'use_script',path=str(source),sha256=hashlib.sha256(source.read_bytes()).hexdigest())
    seen=[]
    for _ in range(10):
        assert current['status']=='waiting_for_human'
        checkpoint=current['checkpoint'];seen.append(checkpoint)
        if checkpoint=='audio':confirm_sentences(plan)
        if checkpoint=='storyboard':control.samples(plan,'offline-resume','fixture')
        send(plan,'approve',listening_checks={'whole_recording':True} if checkpoint=='audio' else None)
        current=send(plan,'continue')
        if current['status']=='complete':break
    control.require_delivery_approval(plan)
    assert seen[:2]==['script','audio'] and seen[-1]=='final' and 'narrative' not in seen
    assert control._read(plan,'narration.script')['full_narration']==source.read_bytes().decode()


def test_user_file_entry_rejects_a_changed_file_before_altering_state(narrative_plan,tmp_path):
    import hashlib
    plan,_,_=narrative_plan
    source=tmp_path/'draft.md';source.write_text('原稿。',encoding='utf-8')
    sha=hashlib.sha256(source.read_bytes()).hexdigest()
    before=deepcopy(control.load_control(plan))
    source.write_text('刚刚又改了。',encoding='utf-8')
    with pytest.raises(ValueError,match='human_manuscript_source_changed'):
        send(plan,'use_script',path=str(source),sha256=sha)
    assert control.load_control(plan)==before
    assert not control._read(plan,'narration.script')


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


def test_narrative_pdf_quote_recovers_original_line_wrapping(narrative_plan, monkeypatch, tmp_path):
    from manimind.context_assembly import validate_narrative_options
    from manimind.ingest import SourceDocument
    plan, _, options = narrative_plan
    path = str(tmp_path / 'paper.pdf')
    quote = ('since the dimension cannot exceed the length, otherwise it would '
             'render the resulting point cloud literally pointless.')
    original = quote.replace('exceed the', 'exceed\nthe').replace('point cloud', 'point\ncloud')
    source = 'Context. ' + original + ' More context.'
    monkeypatch.setattr('manimind.ingest.load_source_context',
        lambda _: {'docs': [SourceDocument(path, 'pdf', source)]})
    options = deepcopy(options)
    options['content_selection'][0]['sources'] = [{'path': path, 'quote': quote}]

    checked = validate_narrative_options(plan, options)
    anchor = checked['content_selection'][0]['sources'][0]
    assert anchor == {'path': path, 'start_char': 9, 'end_char': 9 + len(original), 'quote': original}
    assert source[anchor['start_char']:anchor['end_char']] == anchor['quote']
    assert validate_narrative_options(plan, checked) == checked


@pytest.mark.parametrize('change', ['duplicate', 'number', 'meaning', 'markdown', 'offset'])
def test_narrative_quote_recovery_preserves_evidence_checks(narrative_plan, monkeypatch, tmp_path, change):
    from manimind.context_assembly import validate_narrative_options
    from manimind.ingest import SourceDocument
    plan, _, options = narrative_plan
    quote = 'The embedding dimension cannot exceed 100 samples in this example.'
    source = quote.replace('cannot exceed', 'cannot\nexceed')
    suffix = '.pdf'
    offsets = {}
    if change == 'duplicate': source += '\n' + source
    if change == 'number': quote = quote.replace('100', '1000')
    if change == 'meaning': quote = quote.replace('cannot', 'can')
    if change == 'markdown': suffix = '.md'
    if change == 'offset': offsets = {'start_char': 0, 'end_char': len(source)}
    path = str(tmp_path / ('paper' + suffix))
    monkeypatch.setattr('manimind.ingest.load_source_context',
        lambda _: {'docs': [SourceDocument(path, 'pdf' if suffix == '.pdf' else 'markdown', source)]})
    options = deepcopy(options)
    options['content_selection'][0]['sources'] = [{'path': path, 'quote': quote, **offsets}]

    with pytest.raises(ValueError, match='narrative_source_quote_') as raised:
        validate_narrative_options(plan, options)
    assert 'core' in str(raised.value)
    assert path in str(raised.value)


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
