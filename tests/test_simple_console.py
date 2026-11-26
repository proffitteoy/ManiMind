import json
from pathlib import Path

import pytest

from test_execution_control import plan
from test_production_control import write
from manimind import simple_console as ui
from manimind.production_control import advance, load_control, state_path
from manimind.runtime_store import _write_json


def mount(plan, tmp_path, monkeypatch):
    manifest = tmp_path/'manifest.json'
    manifest.write_text('{}', encoding='utf-8')
    monkeypatch.setattr(ui, '_build_plan_model_from_manifest', lambda path: plan)
    return manifest


def test_wait_exit_and_reopen_never_start_production(plan, tmp_path, monkeypatch):
    from test_executor_review_flow import _install_executor_stubs
    _install_executor_stubs(monkeypatch)
    manifest = mount(plan, tmp_path, monkeypatch)
    for key in ('research.summary','formula.catalog','glossary'):
        write(plan, key, {'summary':'可复查的事实。'})
    advance(plan, 'one', str(manifest))
    before = state_path(plan).read_bytes()
    opened = []
    for _ in range(2):
        ui.run_console(manifest, 'one', read=lambda _: '退出', open_file=opened.append,
                       run_part=lambda *args: pytest.fail('waiting/exit must not execute'))
    assert state_path(plan).read_bytes() == before
    assert len(opened) == 2
    assert '<article' in Path(opened[0]).read_text(encoding='utf-8')


def test_continue_stops_after_exactly_one_part_and_next_input_can_exit(plan, tmp_path, monkeypatch):
    from test_executor_review_flow import _install_executor_stubs
    _install_executor_stubs(monkeypatch)
    manifest = mount(plan, tmp_path, monkeypatch)
    for key in ('research.summary','formula.catalog','glossary'):
        write(plan, key, {'summary':'已有事实。'})
    calls = []
    answers = iter(['继续','退出'])
    def run(p, path, session, command):
        calls.append(command)
        advance(p, session, str(path))
    ui.run_console(manifest, 'one', read=lambda _: next(answers), open_file=lambda _:None, run_part=run)
    assert calls == ['run-to-review']
    assert load_control(plan)['checkpoint'] == 'script'
    assert not load_control(plan)['approvals']


def test_natural_feedback_targets_one_segment_and_preserves_upstream_approvals(plan, tmp_path, monkeypatch):
    manifest = mount(plan, tmp_path, monkeypatch)
    state = load_control(plan)
    state.update(status='waiting_for_human', checkpoint='batch', action='batch', next_action='batch',
                 targets=['s1','s2'], binding='fixture',
                 approvals=[{'checkpoint':'facts','binding':'facts'}, {'checkpoint':'script','binding':'script'},
                            {'checkpoint':'audio','binding':'audio'}, {'checkpoint':'storyboard','binding':'visual'}])
    _write_json(state_path(plan),state)
    answers = iter(['第二段标签太小，其余保留','退出'])
    calls = []
    ui.run_console(manifest,'one',read=lambda _:next(answers),open_file=lambda _:None,
                   run_part=lambda *args:calls.append(args[-1]))
    result = load_control(plan)
    assert calls == ['run-to-review']
    assert result['action'] == 'repair' and result['targets'] == ['s2']
    assert len(result['approvals']) == 4
    feedback = json.loads(Path(result['feedback'][0]['path']).read_text(encoding='utf-8'))
    assert feedback['reason'] == '第二段标签太小，其余保留'


def test_ambiguous_multi_segment_feedback_does_not_start_rework(plan, tmp_path, monkeypatch):
    manifest = mount(plan, tmp_path, monkeypatch)
    state = load_control(plan)
    state.update(status='waiting_for_human',checkpoint='batch',action='batch',next_action='batch',targets=['s1','s2'])
    _write_json(state_path(plan),state)
    answers = iter(['标签太小','退出'])
    ui.run_console(manifest,'one',read=lambda _:next(answers),open_file=lambda _:None,
                   run_part=lambda *args:pytest.fail('ambiguous scope must not execute'))
    assert not load_control(plan)['feedback']


def test_real_tts_boundaries_map_pronunciation_and_punctuation_without_guessing(tmp_path):
    path = tmp_path/'voice.wav'
    path.with_suffix('.receipt.json').write_text(json.dumps({'inputs':{'pronunciations':{'TopNN':'拓扑网络'}}}),encoding='utf-8')
    span = {'audio_path':str(path),'narration':'TopNN，补充信息。','sample_rate':100,
            'chunks':[{'text':'拓扑网络,','start_sample':0,'end_sample':125},
                      {'text':'补充信息。','start_sample':125,'end_sample':450}]}
    marks = ui._measured_spans(span)
    assert [(s['text'],s['start_seconds'],s['end_seconds']) for s in marks] == [
        ('TopNN，',0,1.25), ('补充信息。',1.25,4.5)]
    span['chunks'][0]['text'] = '不同的文字'
    assert ui._measured_spans(span) == []


def test_missing_or_changed_audio_never_acquires_approval(plan, tmp_path, monkeypatch):
    from manimind.audio_timeline import timeline_path, narration_identity
    from manimind.production_control import checkpoint_binding
    from production_fixtures import write_voice
    script = {'script_outline':[{'segment_id':'s1','narration':'可信事实。','formulas':[]}], 'narrative_contract':{}}
    write(plan,'narration.script',script)
    timeline = {'narration_sha256':narration_identity(script),'segments':{'s1':{
        'audio_path':write_voice(tmp_path/'voice.wav','可信事实。',duration=1.25),
        'sentences':[], 'bookmarks':[], 'narration':'可信事实。', 'duration_seconds':1.25, 'confirmed':False}}}
    import hashlib
    span = timeline['segments']['s1']
    span['wav_sha256'] = hashlib.sha256(Path(span['audio_path']).read_bytes()).hexdigest()
    _write_json(timeline_path(plan),timeline)
    state = load_control(plan)
    state.update(status='waiting_for_human',checkpoint='audio',action='audio',next_action='storyboard')
    state['binding'] = checkpoint_binding(plan,'audio')
    _write_json(state_path(plan),state)
    with pytest.raises(ValueError,match='没有可信时间范围'):
        ui._confirm_audio(plan,state['binding'])
    assert not load_control(plan)['approvals']
    span['sentences'] = [{'text':'可信事实。','start_seconds':0,'end_seconds':1.25,'source':'tts_chunk'}]
    _write_json(timeline_path(plan),timeline)
    state['binding'] = checkpoint_binding(plan,'audio')
    _write_json(state_path(plan),state)
    before = state['binding']
    new_binding = ui._confirm_audio(plan,before)
    assert new_binding != before
    assert json.loads(timeline_path(plan).read_text(encoding='utf-8'))['segments']['s1']['confirmed']
    with pytest.raises(ValueError,match='成果已改变'):
        ui._confirm_audio(plan,before)
    assert not load_control(plan)['approvals']  # explicit decide still required


@pytest.mark.parametrize('written,spoken',[('1.5。','15。'),('-1。','1。')])
def test_punctuation_matching_cannot_change_numbers_or_signs(tmp_path,written,spoken):
    span = {'audio_path':str(tmp_path/'voice.wav'),'narration':written,'sample_rate':100,
            'chunks':[{'text':spoken,'start_sample':0,'end_sample':100}]}
    assert ui._measured_spans(span) == []


def test_review_reader_escapes_source_html_and_has_no_remote_resources(plan):
    write(plan,'research.summary',{'summary':'<script>bad()</script>'})
    path = ui.review_page(plan,{'action':'facts','checkpoint':'facts','targets':[]})
    text = path.read_text(encoding='utf-8')
    assert '&lt;script&gt;' in text and '<script>' not in text
    assert 'https://' not in text and 'http://' not in text


def test_unavailable_audio_actions_cannot_jump_a_new_project_past_research(plan):
    from manimind.production_control import decide
    with pytest.raises(ValueError,match='checkpoint_not_available'):
        decide(plan,'one',decision='return',checkpoint='audio',timing_only=True,reason='修正时间')
    assert not state_path(plan).exists()
    assert not list(Path(plan.runtime_layout.session_context_root).rglob('feedback-*.json'))


def test_unchanged_truncated_work_stops_before_child_or_model_load(plan,tmp_path,monkeypatch):
    from manimind.production_control import work_list
    manifest=mount(plan,tmp_path,monkeypatch)
    state=load_control(plan)
    failure=tmp_path/'failure.json'
    _write_json(failure,{'work':work_list(plan)})
    state.update(status='blocked',error='LLMRequestError:output_truncated',error_ref=str(failure))
    _write_json(state_path(plan),state)
    before=state_path(plan).read_bytes()
    monkeypatch.setattr('manimind.executor.load_llm_runtime_config',lambda:pytest.fail('must stop before loading model'))
    with pytest.raises(RuntimeError,match='原样继续已拦截'):
        advance(plan,'one',str(manifest))
    answers=iter(['继续','退出'])
    ui.run_console(manifest,'one',read=lambda _:next(answers),open_file=lambda _:None,
                   run_part=lambda *args:pytest.fail('must not start child'))
    assert state_path(plan).read_bytes()==before


def test_blocked_script_reader_shows_matching_draft_and_language_feedback(plan,tmp_path,monkeypatch):
    from production_fixtures import coordinator_reply,audit_reply
    from manimind.production_quality import script_content
    manifest=mount(plan,tmp_path,monkeypatch)
    draft=coordinator_reply({'script_outline':[{'segment_id':s.id,'narration':s.narration,'formulas':s.formulas}
                                              for s in plan.segments]}, {})
    from manimind.executor import _normalize_storyboard_outline
    draft['script_outline']=_normalize_storyboard_outline(plan,draft['script_outline'])
    audit=audit_reply(script_content(draft['script_outline'],draft['narrative_contract']))
    audit['evidence_checks'][3].update(status='block',evidence='不能把制作指令读进旁白。')
    folder=Path(plan.runtime_layout.session_context_root)/'one/script-preparation'
    _write_json(folder/'candidate.json',{'recipe':'script-repair','response':draft})
    _write_json(folder/'audit.json',{'recipe':'script-preflight','response':audit})
    state=load_control(plan)
    state.update(status='blocked',action='script',checkpoint='facts',session_id='one',error='ValueError:mathematical_audit')
    _write_json(state_path(plan),state)
    opened=[]
    ui.run_console(manifest,'one',read=lambda _:'退出',open_file=opened.append,
                   run_part=lambda *args:pytest.fail('reading feedback must not execute'))
    assert len(opened)==1
    text=Path(opened[0]).read_text(encoding='utf-8')
    assert '不能把制作指令读进旁白' in text and plan.segments[0].narration in text
    assert '尚未通过完整审核' in text
    assert not load_control(plan)['approvals']


def test_editor_reader_matches_final_audit_after_restoring_tex_spacing(plan,tmp_path):
    import copy
    from production_fixtures import coordinator_reply,audit_reply
    from manimind.executor import _normalize_storyboard_outline
    from manimind.production_quality import script_content
    plan.segments[0].formulas=[r'x+y']
    baseline=coordinator_reply({'script_outline':[{'segment_id':s.id,'narration':s.narration,'formulas':s.formulas}
                                                  for s in plan.segments]}, {})
    baseline['script_outline']=_normalize_storyboard_outline(plan,baseline['script_outline'])
    editor=copy.deepcopy(baseline)
    editor['script_outline'][0]['formulas']=[r'x\;+\ y']
    audit=audit_reply(script_content(baseline['script_outline'],baseline['narrative_contract']))
    folder=Path(plan.runtime_layout.session_context_root)/'one/script-preparation'
    for name,recipe,payload in [('01','script-repair',baseline),('02','humanizer-editorial',editor),('03','script-preflight',audit)]:
        _write_json(folder/(name+'.json'),{'recipe':recipe,'response':payload})
    restored,matched=ui._pending_script(plan,{'session_id':'one'})
    assert restored['script_outline'][0]['formulas']==[r'x+y']
    assert matched['candidate_sha256']==audit['candidate_sha256']


def test_script_reader_separates_current_request_failure_from_old_visual_feedback(plan):
    from production_fixtures import coordinator_reply,audit_reply
    from manimind.executor import _normalize_storyboard_outline
    from manimind.production_quality import script_content
    draft=coordinator_reply({'script_outline':[{'segment_id':s.id,'narration':s.narration,'formulas':s.formulas}
                                              for s in plan.segments]}, {})
    draft['script_outline']=_normalize_storyboard_outline(plan,draft['script_outline'])
    audit=audit_reply(script_content(draft['script_outline'],draft['narrative_contract']))
    audit['summary']='旧审核的长篇诊断，只应保留在详情中。'
    next(c for c in audit['evidence_checks'] if c['name']=='visual_load').update(
        status='block',evidence='旧契约错误要求正文阶段补齐正式分镜。')
    session=Path(plan.runtime_layout.session_context_root)/'one'
    _write_json(session/'script-preparation/draft.json',{'recipe':'script-repair','response':draft})
    _write_json(session/'script-preparation/audit.json',{'recipe':'script-preflight','response':audit})
    failure=session/'failures/request.json'
    _write_json(failure,{'detail':'request_resource_limit'})
    state=load_control(plan)
    state.update(status='blocked',action='script',session_id='one',
                 error='RequestBlocked:request_resource_limit',error_ref=str(failure))
    _write_json(state_path(plan),state)
    before=state_path(plan).read_bytes()
    page=ui.review_page(plan,state).read_text(encoding='utf-8')
    main,_,details=page.partition('<details>')
    assert '输入容量超限' in main and '分镜将在正文确认、配音锁定后制作' in main
    assert draft['full_narration'] in main and page.count(draft['full_narration'])==1
    assert audit['summary'] not in main and audit['summary'] in details
    assert '旧契约错误要求正文阶段补齐正式分镜' in details
    assert 'request_resource_limit' in details and state_path(plan).read_bytes()==before


def test_editor_reader_does_not_hide_real_math_change_behind_an_older_draft(plan,tmp_path):
    import copy
    from production_fixtures import coordinator_reply
    from manimind.executor import _normalize_storyboard_outline
    plan.segments[0].formulas=['x^2']
    baseline=coordinator_reply({'script_outline':[{'segment_id':s.id,'narration':s.narration,'formulas':s.formulas}
                                                  for s in plan.segments]}, {})
    baseline['script_outline']=_normalize_storyboard_outline(plan,baseline['script_outline'])
    editor=copy.deepcopy(baseline);editor['script_outline'][0]['formulas']=['x^3']
    folder=Path(plan.runtime_layout.session_context_root)/'one/script-preparation'
    _write_json(folder/'01.json',{'recipe':'script-repair','response':baseline})
    _write_json(folder/'02.json',{'recipe':'humanizer-editorial','response':editor})
    candidate,diagnostic=ui._pending_script(plan,{'session_id':'one'})
    assert candidate['script_outline'][0]['formulas']==['x^3']
    assert '本地公式保护' in diagnostic['summary']
    assert diagnostic['evidence_checks'][0]['status']=='block'


@pytest.mark.parametrize('historical',[False,True])
def test_blocked_audio_reader_needs_no_timeline_and_preserves_approvals(plan,tmp_path,monkeypatch,historical,capsys):
    manifest=mount(plan,tmp_path,monkeypatch)
    log=Path(plan.runtime_layout.output_dir)/'audio/pocket-tts/test.generation.log'
    log.parent.mkdir(parents=True,exist_ok=True)
    row={'chunk':1,'text':'画出来是一条一维曲线。','seed':1729,
         'quality':{'status':'block','issues':['adjacent_loudness_drift'],
                    'previous_delivery_check':{'loudness_db':8.7}}}
    log.write_text(json.dumps(row,ensure_ascii=False),encoding='utf-8')
    failure=tmp_path/'failure.json'
    diagnostic={'chunk_index':1,'text':row['text'],'issues':row['quality']['issues'],
                'quality':row['quality'],'segment_id':'s1','log_path':str(log)}
    _write_json(failure,{'detail':'pocket_tts_failed:RuntimeError',
                         **({} if historical else {'audio_diagnostic':diagnostic})})
    state=load_control(plan)
    state.update(status='blocked',action='audio',checkpoint='script',session_id='one',
                 approvals=[{'checkpoint':'facts','binding':'facts'},{'checkpoint':'script','binding':'script'}],
                 error='RuntimeError:pocket_tts_failed',error_ref=str(failure))
    _write_json(state_path(plan),state)
    before=state_path(plan).read_bytes()
    opened=[]
    ui.run_console(manifest,'one',read=lambda _:'退出',open_file=opened.append,
                   run_part=lambda *args:pytest.fail('viewing failure cannot run TTS'))
    assert len(opened)==1
    page=Path(opened[0]).read_text(encoding='utf-8')
    assert row['text'] in page and '响度差超过6 dB' in page and '8.70 dB' in page
    assert '配音未完成，不能批准' in page and '第2个配音块' in page
    assert state_path(plan).read_bytes()==before
    assert '目标句：'+row['text'] in capsys.readouterr().out


def test_audio_failure_reader_does_not_trust_changed_log(plan,tmp_path):
    import hashlib
    log=tmp_path/'generation.log';log.write_bytes(b'original')
    failure=tmp_path/'failure.json'
    _write_json(failure,{'audio_diagnostic':{'text':'旧测量。','issues':['adjacent_pitch_drift'],
        'log_path':str(log),'log_sha256':hashlib.sha256(log.read_bytes()).hexdigest()}})
    log.write_bytes(b'changed')
    diagnostic=ui._audio_diagnostic(plan,{'error_ref':str(failure)})
    assert '已缺失或改变' in diagnostic['detail'] and 'text' not in diagnostic


@pytest.fixture
def legacy_audio_review(plan, tmp_path, monkeypatch):
    """Old waiting/audio receipt: WAV intact, script approved, old failure retained."""
    from manimind import production_control as control
    from manimind.audio_timeline import narration_identity, timeline_path
    from production_fixtures import write_voice
    manifest = mount(plan, tmp_path, monkeypatch)
    script = {'script_outline':[{'segment_id':s.id,'narration':s.narration,'formulas':[]} for s in plan.segments],
              'narrative_contract':{}}
    write(plan, 'narration.script', script)
    audio = Path(write_voice(tmp_path/'master.wav', '可信事实。继续解释。', duration=2.5))
    timeline = {'narration_sha256':narration_identity(script), 'segments':{s.id:{
        'audio_path':str(audio), 'narration':s.narration, 'sentences':[], 'bookmarks':[],
        'duration_seconds':2.5, 'confirmed':False} for s in plan.segments}}
    _write_json(timeline_path(plan), timeline)
    failure = tmp_path/'old-failure.json'
    _write_json(failure, {'audio_diagnostic':{'detail':'历史Pocket失败，不是本次原因'}})
    state = load_control(plan)
    state.update(status='waiting_for_human', action='audio', checkpoint='audio', next_action='storyboard',
                 redo_audio=False, audio_master=str(audio), error_ref=str(failure),
                 approvals=[{'checkpoint':'script','binding':control.checkpoint_binding(plan,'script')}])
    # Reproduce the prior binding algorithm, before spoken_narration_sha256 was
    # added. An unchanged WAV must not be diagnosed as corrupt or reapproved.
    digest = control.digest
    with monkeypatch.context() as old_rules:
        old_rules.setattr(control, 'digest', lambda value: digest({k:v for k,v in value.items()
                                                                 if k != 'spoken_narration_sha256'}))
        state['binding'] = control.checkpoint_binding(plan, 'audio', control=state)
    _write_json(state_path(plan), state)
    assert state['binding'] != control.checkpoint_binding(plan, 'audio')
    return manifest, audio


@pytest.mark.parametrize('change', ['rules', 'missing_timeline', 'changed_timeline', 'invalid_timeline',
                                  'missing_audio', 'invalid_reading'])
def test_stale_audio_can_reopen_and_reject_continue_without_rebinding(
        plan, tmp_path, monkeypatch, legacy_audio_review, capsys, change):
    from manimind.audio_timeline import timeline_path
    manifest, audio = legacy_audio_review
    if change == 'missing_timeline':
        timeline_path(plan).unlink()
    elif change == 'changed_timeline':
        timeline = json.loads(timeline_path(plan).read_text(encoding='utf-8'))
        timeline['segments']['s1']['duration_seconds'] = 3
        _write_json(timeline_path(plan), timeline)
    elif change == 'invalid_timeline':
        timeline_path(plan).write_text('{', encoding='utf-8')
    elif change == 'missing_audio':
        audio.unlink()
    elif change == 'invalid_reading':
        (Path(plan.runtime_layout.project_context_dir)/'spoken-narration.json').write_text('{', encoding='utf-8')
    before = state_path(plan).read_bytes()
    wave_before = audio.read_bytes() if audio.exists() else None
    timeline_before = timeline_path(plan).read_bytes() if timeline_path(plan).exists() else None
    opened = []
    for _ in range(2):
        answers = iter(['继续', '第1段 时间：0-2.5', '退出'])
        ui.run_console(manifest, 'reopened', read=lambda _:next(answers), open_file=opened.append,
                       run_part=lambda *args:pytest.fail('stale review must not execute'))
    assert len(opened) == 2
    page = Path(opened[0]).read_text(encoding='utf-8')
    assert '音频审核依据已失效，不能批准' in page
    assert '历史Pocket失败' not in page and '输入“继续”即确认' not in page
    if wave_before:
        assert audio.read_bytes() == wave_before and audio.resolve().as_uri() in page
    assert state_path(plan).read_bytes() == before
    assert (timeline_path(plan).read_bytes() if timeline_path(plan).exists() else None) == timeline_before
    output = capsys.readouterr().out
    assert '旧音频不能批准或继续制作' in output and '不能只修改时间范围' in output


@pytest.mark.parametrize('feedback,target', [('第1段公式重复，请整句读清楚', 's1'),
                                          ('全片配音的公式重复，讲解太赶，请按整稿重录', None)])
def test_stale_audio_accepts_return_and_preserves_script_and_wave(
        plan, legacy_audio_review, feedback, target):
    manifest, audio = legacy_audio_review
    before = load_control(plan)
    wave_before = audio.read_bytes()
    calls = []
    answers = iter([feedback, '退出'])
    ui.run_console(manifest, 'reopened', read=lambda _:next(answers), open_file=lambda _:None,
                   run_part=lambda *args:calls.append(args[-1]))
    result = load_control(plan)
    assert calls == ['run-to-review']
    assert result['status'] == 'ready' and result['action'] == 'audio' and result['redo_audio']
    assert result['targets'] == ([target] if target else [])
    assert result['approvals'] == before['approvals']
    assert result['binding'] == before['binding']  # return does not migrate the old receipt
    assert audio.read_bytes() == wave_before
    record = json.loads(Path(result['feedback'][-1]['path']).read_text(encoding='utf-8'))
    assert record['checkpoint'] == 'audio' and record['reason'] == feedback and record['segment_id'] == target
