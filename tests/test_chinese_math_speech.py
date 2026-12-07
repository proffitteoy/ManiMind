"""Fixed mathematical expectations plus real orchestration/version boundaries.

Model replies here are fixtures, not evidence that an LLM understands arbitrary
mathematics. Live conversion/audit and human listening are reported separately.
"""
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from test_execution_control import plan
from manimind.stages import audio as audio_stage
from manimind.artifact_store import write_project_output, write_json
from manimind.execution_control import digest
from manimind.prompt_system import spoken_reading_input
from manimind.production_quality import require_audio_timing, source_fingerprint

CASES = json.loads((Path(__file__).parent/'fixtures/chinese_math_speech.json').read_text(encoding='utf-8'))


def install_readings(monkeypatch, readings, *, audit_status='pass'):
    calls = []
    def generate(**kwargs):
        payload = json.loads(kwargs['prompt'])
        calls.append((kwargs['role_id'], payload))
        if kwargs['role_id'] == 'coordinator':
            replacements = [{**span, 'spoken': readings[span['written']], 'kind': 'mathematics'}
                            for span in payload['source_spans'] if span['written'] in readings]
            parts, cursor = [], 0
            for item in replacements:
                parts.extend([payload['full_narration'][cursor:item['start_char']], item['spoken']])
                cursor = item['end_char']
            parts.append(payload['full_narration'][cursor:])
            result = {'source_sha256': payload['source_sha256'], 'replacements': replacements,
                      'full_spoken_text': ''.join(parts)}
        else:
            result = {'candidate_sha256': payload['candidate_sha256'], 'status': audit_status,
                'checks': [{'name': name, 'status': audit_status, 'evidence': 'Fixed semantic expectation, current candidate only.'}
                           for name in ('mathematics', 'english', 'coverage', 'repetition')]}
        return kwargs['validate'](result), {'route': 'offline_fixture'}
    monkeypatch.setattr(audio_stage, 'generate_json_for_role', generate)
    return calls


def test_corpus_has_all_28_categories_and_distinct_scope_expectations():
    assert len(CASES) == 64 and {c['category'] for c in CASES} == set(range(1, 29))
    assert all(sum(c['category'] == category for c in CASES) >= 2 for category in range(1, 29))
    by_id = {c['id']: c for c in CASES}
    for first, second in [('trig-1', 'trig-2'), ('numerator-1', 'denominator-1'),
                          ('subscript-1', 'subscript-2'), ('application-1', 'application-2'),
                          ('space-1', 'space-2'), ('pair-1', 'pair-2'), ('homology-1', 'homology-2')]:
        assert set(by_id[first]['readings'].values()).isdisjoint(by_id[second]['readings'].values())


@pytest.mark.parametrize('case', CASES, ids=lambda c: c['id'])
def test_fixed_chinese_readings_use_complete_spans_and_reconstruct_source(plan, monkeypatch, case):
    plan.speech_policy = {'math_language': 'zh-CN'}
    rows = [{'segment_id': case['id'], 'narration': case['narration']}]
    inputs = spoken_reading_input(plan, rows)
    assert set(case['readings']).issubset({s['written'] for s in inputs['source_spans']})
    calls = install_readings(monkeypatch, case['readings'])
    result = audio_stage.prepare_spoken_narration(plan, 'fixed-corpus', rows, object())
    assert [role for role, _ in calls] == ['coordinator', 'reviewer']
    assert calls[0][1]['speech_policy'] == calls[1][1]['speech_policy'] == plan.speech_policy
    assert calls[0][1]['math_context'] == calls[1][1]['math_context']
    assert result[0]['narration'] == case['narration']
    reading = json.loads((Path(plan.runtime_layout.project_context_dir)/'spoken-narration.json').read_text(encoding='utf-8'))
    candidate = reading['candidate']
    assert reading['context_sha256'] == digest(inputs['math_context'])
    cursor, parts = 0, []
    for item in candidate['replacements']:
        a, b = item['start_char'], item['end_char']
        assert case['narration'][a:b] == item['written']
        parts.extend([case['narration'][cursor:a], item['spoken']]); cursor = b
    parts.append(case['narration'][cursor:])
    assert ''.join(parts) == result[0]['spoken_text'] == candidate['full_spoken_text']
    assert audio_stage.prepare_spoken_narration(plan, 'cache', rows, object()) == result
    assert len(calls) == 2


@pytest.mark.parametrize('written', ['|x|', '∥x−1∥', 'n!', 'ｘ＝－２', 'x-1', 'x−1', 'x‐1', '(b,d)', 'x(t)'])
def test_unconverted_bars_factorial_minus_and_grouping_cannot_pass(plan, monkeypatch, written):
    plan.speech_policy = {'math_language': 'zh-CN'}
    install_readings(monkeypatch, {})
    with pytest.raises(ValueError, match='unconverted_notation'):
        audio_stage.prepare_spoken_narration(plan, 'residual', [{'segment_id': 's1', 'narration': '考察 '+written+'。'}], object())


def test_chinese_target_rejects_english_math_without_requesting_an_audit(plan, monkeypatch):
    plan.speech_policy = {'math_language': 'zh-CN'}
    calls = install_readings(monkeypatch, {'x²': 'x squared'})
    with pytest.raises(ValueError, match='chinese_required'):
        audio_stage.prepare_spoken_narration(plan, 'wrong-language', [{'segment_id': 's1', 'narration': '考察 x²。'}], object())
    assert len(calls) == 1


@pytest.mark.parametrize('written', ['$k$', '$ k $', '$$k$$', '$$\n k \n$$', r'\(k\)', r'\[k\]'])
def test_chinese_math_preserves_single_variable_inside_markdown_delimiters(plan,monkeypatch,written):
    plan.speech_policy={'math_language':'zh-CN'}
    text='变量 '+written+' 表示维数。'
    calls=install_readings(monkeypatch,{written:'k'})
    result=audio_stage.prepare_spoken_narration(plan,'single-variable',[{'segment_id':'s1','narration':text}],object())
    assert result[0]['spoken_text']=='变量 k 表示维数。'
    assert result[0]['narration']==text
    assert [role for role,_ in calls]==['coordinator','reviewer']


@pytest.mark.parametrize('written,spoken',[('$k$','x'),('$xy$','xy'),('$k^2$','k squared'),(r'$\operatorname{rank}$','rank')])
def test_markdown_variable_exception_keeps_identity_and_chinese_operation_checks(plan,monkeypatch,written,spoken):
    plan.speech_policy={'math_language':'zh-CN'}
    calls=install_readings(monkeypatch,{written:spoken})
    with pytest.raises(ValueError,match='chinese_required'):
        audio_stage.prepare_spoken_narration(plan,'invalid-variable',[{'segment_id':'s1','narration':'考察 '+written+'。'}],object())
    assert len(calls)==1


def test_independent_semantic_block_is_not_overridden_by_structural_validity(plan, monkeypatch):
    plan.speech_policy = {'math_language': 'zh-CN'}
    calls = install_readings(monkeypatch, {r'\sin(t^2)': 't 的正弦值的平方'}, audit_status='block')
    with pytest.raises(ValueError, match='audit_blocked'):
        audio_stage.prepare_spoken_narration(plan, 'wrong-scope', [{'segment_id': 's1', 'narration': r'考察 \sin(t^2)。'}], object())
    assert [role for role, _ in calls] == ['coordinator', 'reviewer'] * 4
    assert not (Path(plan.runtime_layout.project_context_dir)/'spoken-narration.json').exists()


def test_identical_written_notation_uses_paragraph_specific_context(plan, monkeypatch):
    plan.speech_policy = {'math_language': 'zh-CN'}
    cases = [next(c for c in CASES if c['id'] == name) for name in ('pair-1', 'pair-2')]
    rows = [{'segment_id': c['id'], 'narration': c['narration']} for c in cases]
    calls = install_readings(monkeypatch, {})
    wrapped = audio_stage.generate_json_for_role
    def generate(**kwargs):
        data = json.loads(kwargs['prompt'])
        if kwargs['role_id'] != 'coordinator':
            return wrapped(**kwargs)
        spans = [s for s in data['source_spans'] if s['written'] == '(b,d)']
        replacements = [{**span, 'spoken': c['readings']['(b,d)'], 'kind': 'mathematics'} for span, c in zip(spans, cases)]
        text = data['full_narration']; cursor = 0; parts = []
        for item in replacements:
            parts.extend([text[cursor:item['start_char']], item['spoken']]); cursor = item['end_char']
        parts.append(text[cursor:])
        return kwargs['validate']({'source_sha256': data['source_sha256'], 'replacements': replacements,
                                  'full_spoken_text': ''.join(parts)}), {}
    monkeypatch.setattr(audio_stage, 'generate_json_for_role', generate)
    result = audio_stage.prepare_spoken_narration(plan, 'context-pairs', rows, object())
    assert '开区间' in result[0]['spoken_text'] and '有序对' in result[1]['spoken_text']
    assert len(calls) == 1  # The wrapped call is the independent audit.


def test_definition_changes_invalidate_reading_cache(plan, monkeypatch):
    plan.speech_policy = {'math_language': 'zh-CN'}
    rows = [{'segment_id': 's1', 'narration': '考察 x(t+τ)。'}]
    calls = install_readings(monkeypatch, {'x(t+τ)': '信号 x 在 t 加陶这一时刻的值'})
    write_project_output(plan, 'formula.catalog', {'formulas': [{'formula': 'x(t+τ)', 'explanation': 'x为时间信号', 'usage': '函数应用'}]})
    audio_stage.prepare_spoken_narration(plan, 'definitions-1', rows, object())
    first = calls[0][1]['math_context']
    write_project_output(plan, 'formula.catalog', {'formulas': [{'formula': 'x(t+τ)', 'explanation': 'x为时间信号', 'usage': '延迟采样；已补充定义'}]})
    audio_stage.prepare_spoken_narration(plan, 'definitions-2', rows, object())
    assert len(calls) == 4 and calls[2][1]['math_context'] != first


def test_language_changes_do_not_invalidate_research_or_manuscript_identity(plan):
    from manimind.production_assets import checkpoint_identity
    for name in ('research.summary', 'glossary', 'formula.catalog'):
        write_project_output(plan, name, {})
    source = source_fingerprint(plan)
    script = checkpoint_identity(plan, 'script', {})
    audio = checkpoint_identity(plan, 'audio', {})
    plan.speech_policy = {'math_language': 'zh-CN'}
    assert source_fingerprint(plan) == source
    assert checkpoint_identity(plan, 'script', {}) == script
    assert checkpoint_identity(plan, 'audio', {}) != audio


@pytest.mark.parametrize('historical', [False, True])
def test_legacy_recording_cannot_satisfy_chinese_target(plan, monkeypatch, historical):
    from production_fixtures import install_voice
    from manimind.production_control import load_control
    install_voice(monkeypatch)
    rows = [{'segment_id': 's1', 'narration': '同一个完整句子。'}]
    timing = audio_stage.synthesize_and_build_timing(plan=plan, session_id='old-take', storyboard_outline=rows, handoff_notes={}, cfg=None)
    script = {'script_outline': rows, 'narrative_contract': {}}
    require_audio_timing(plan, script)
    root = Path(plan.runtime_layout.project_context_dir)
    original = (root/'spoken-narration.json').read_bytes()
    state = load_control(plan)
    state['legacy_recording'] = {'wav_sha256': timing['complete_audio_sha256'], 'spoken_sha256': hashlib.sha256(original).hexdigest(),
        'text_sha256': hashlib.sha256(rows[0]['narration'].encode()).hexdigest()}
    plan.production_context = state
    plan.speech_policy = {'math_language': 'zh-CN'}
    try:
        with pytest.raises(ValueError, match='policy_changed:math_language'):
            require_audio_timing(plan, script, allow_historical_spoken=historical)
    finally:
        plan.production_context = None
    assert (root/'spoken-narration.json').read_bytes() == original


def test_chinese_candidate_survives_tts_failure_and_old_versions_remain_viewable(plan, monkeypatch):
    from production_fixtures import install_voice
    from manimind.production_control import status
    prepare = audio_stage.prepare_spoken_narration
    install_voice(monkeypatch)
    rows = [{'segment_id': 's1', 'narration': '同一个完整句子。'}]
    script = {'script_outline': rows, 'narrative_contract': {}}
    write_project_output(plan, 'narration.script', script)
    old = audio_stage.synthesize_and_build_timing(plan=plan, session_id='old', storyboard_outline=rows, handoff_notes={}, cfg=None)
    wav = Path(old['complete_audio_path']); original = wav.read_bytes()
    root = Path(plan.runtime_layout.project_context_dir)
    write_json(root/'audio-timeline.json', {'complete_audio_sha256': old['complete_audio_sha256'], 'segments': {}})
    plan.speech_policy = {'math_language': 'zh-CN'}
    monkeypatch.setattr(audio_stage, 'prepare_spoken_narration', prepare)
    install_readings(monkeypatch, {})
    def fail(_job):
        raise RuntimeError('fixture synthesis failed')
    monkeypatch.setattr('manimind.tts.build_tts_adapter', lambda _: SimpleNamespace(synthesize=fail))
    with pytest.raises(RuntimeError, match='fixture synthesis failed'):
        audio_stage.synthesize_and_build_timing(plan=plan, session_id='new', storyboard_outline=rows, handoff_notes={}, cfg=object())
    reading = json.loads((root/'spoken-narration.json').read_text(encoding='utf-8'))
    assert reading['status'] == 'pass' and reading['speech_policy'] == plan.speech_policy
    with pytest.raises(ValueError, match='spoken_narration_changed'):
        require_audio_timing(plan, script)
    assert status(plan)['audio_status']['status'] == 'unavailable'
    assert wav.read_bytes() == original
    assert all(list((root/'versions'/kind).glob('*.json')) for kind in ('spoken', 'audio', 'alignment'))


def test_analysis_policy_change_reuses_the_existing_take(plan, monkeypatch):
    from test_production_graph import prepare_audio
    from manimind.production_control import load_control
    from manimind.audio_quality import COMPLETE_TAKE_POLICY
    prepare_audio(plan, monkeypatch)
    root = Path(plan.runtime_layout.project_context_dir)
    timing = json.loads((root/'timing_manifest.json').read_text(encoding='utf-8'))
    timing['audio_quality']['complete_take_review']['policy'] = {'version': 0}
    write_json(root/'timing_manifest.json', timing)
    wav = Path(timing['complete_audio_path']); original = wav.read_bytes(); calls = []
    def analyze(*args, **kwargs):
        calls.append(kwargs['timing']['complete_audio_sha256'])
        updated = kwargs['timing']
        updated['audio_quality']['complete_take_review']['policy'] = dict(COMPLETE_TAKE_POLICY)
        write_json(root/'timing_manifest.json', updated)
        return updated
    monkeypatch.setattr(audio_stage, 'analyze_complete_audio', analyze)
    monkeypatch.setattr(audio_stage, 'synthesize_and_build_timing', lambda **_: pytest.fail('analysis must not synthesize'))
    state = load_control(plan)
    state.update(status='ready', action='audio', redo_audio=False)
    plan.production_context = state
    try:
        audio_stage.run_audio_action(plan, state)
    finally:
        plan.production_context = None
    assert calls == [timing['complete_audio_sha256']] and wav.read_bytes() == original


@pytest.mark.parametrize('tokens', [
    'capital N is greater than or equal to x'.split(),
    list('大写')+['N']+list('不小于')+['x'],
])
def test_formula_rate_counts_latin_words_and_han_glyphs_consistently(tmp_path, monkeypatch, tokens):
    from production_fixtures import write_voice
    from manimind.audio_quality import check_complete_take
    separator = ' ' if tokens[0] == 'capital' else ''
    reading = separator.join(tokens)
    path = Path(write_voice(tmp_path/'rate.wav', reading, duration=len(tokens)*.5))
    words = [{'text': token+separator, 'start_seconds': i*.5, 'end_seconds': (i+1)*.5} for i, token in enumerate(tokens)]
    transcript = {'source':'asr', 'wav_sha256':hashlib.sha256(path.read_bytes()).hexdigest(), 'words':words}
    monkeypatch.setattr('manimind.audio_quality.measure_loudness', lambda *a, **k: {'integrated_lufs':-18., 'true_peak_dbtp':-3.})
    report = check_complete_take(path, reading, transcript=transcript, formula_readings=[reading])
    assert 'dense_formula_pace' not in report['issues']
