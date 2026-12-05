"""Dense mathematical manuscripts through real source, speech and timing gates."""
import json
from copy import deepcopy
from pathlib import Path

import pytest

from test_execution_control import plan
from manimind import humanizer, manuscript
from manimind.execution_control import digest
from manimind.ingest import extract_formulas
from manimind.prompt_system import spoken_reading_input
from manimind.stages.audio import prepare_spoken_narration


def test_formula_catalog_covers_mixed_dense_math_and_skips_code_and_escapes():
    text = r'文字 $x_1$，展示 $$y^2$$，以及 \(z\) 与 \[a+b\]。'
    text += '\n\n'+r'`$code$`，\$价格，'+'\n```tex\n$ignored$\n```\n'
    text += '\n'.join(f'$$x_{{{i}}}$$' for i in range(25))
    assert extract_formulas(text) == ['x_1','y^2','z','a+b',*[f'x_{{{i}}}' for i in range(25)]]
    for span in manuscript.math_spans(text):
        assert text[span['start_char']:span['end_char']] == span['written']


def test_markdown_views_keep_original_formula_and_prose_without_reading_markup():
    text = '# 标题\n\n- **先看** [定义](https://example.org/a_(b))，再看 $x_1 * x_2$。\n'
    before = text
    derived = manuscript.markdown_text(text)
    assert derived == '标题\n\n先看 定义，再看 $x_1 * x_2$。\n'
    runs = manuscript.written_runs(text)
    assert ''.join(run['text'] for run in runs) == derived
    assert [run['formula'] for run in runs if 'formula' in run] == ['x_1 * x_2']
    assert text == before


def test_adjacent_inline_math_is_two_atoms():
    assert extract_formulas('$a$$b$') == ['a','b']


@pytest.mark.parametrize('text,expected', [('**$x_i$**','$x_i$'),('*$x_i$*','$x_i$'),('**`code`**','code')])
def test_emphasis_around_math_or_code_does_not_leak_into_derived_text(text,expected):
    assert manuscript.markdown_text(text) == expected


def test_links_and_escaped_presentation_syntax_do_not_become_formula_or_emphasis():
    text = r'\*字面星号\*，**强调**，[$x$](https://example.org/$path$)。'
    assert extract_formulas(text) == ['x']
    assert manuscript.markdown_text(text) == '*字面星号*，强调，$x$。'


def test_reading_parser_changes_invalidate_spoken_reading_identity(plan, monkeypatch):
    rows = [{'segment_id':'s1','narration':'**考虑** $x$。'}]
    before = spoken_reading_input(plan,rows)['manuscript_parser_sha256']
    original = manuscript.math_spans
    def changed(text, **kwargs):
        return original(text,**kwargs)
    monkeypatch.setattr(manuscript,'math_spans',changed)
    assert spoken_reading_input(plan,rows)['manuscript_parser_sha256'] != before


@pytest.mark.parametrize('newline', ['\n', '\r\n'])
def test_paragraph_offsets_do_not_split_display_math_or_code(newline):
    text = newline.join(['','## 标题','','考虑 $x$。','','$$',r'\begin{aligned}',
        r'x &= 1 \\', '', r'y &= 2',r'\end{aligned}','$$','','结论。'])
    rows = humanizer.text_outline(text, {'central_question':'问题','throughline':'推导','ending_answer':'结论'})
    assert len(rows) == 3
    assert ''.join(row['narration'] for row in rows) == text
    for row in rows:
        assert text[row['start_char']:row['end_char']] == row['narration']
    formula = manuscript.math_spans(text)[1]
    assert any(row['start_char'] <= formula['start_char'] < formula['end_char'] <= row['end_char'] for row in rows)


@pytest.mark.parametrize('text', ['文字 $$x+y', r'文字 \[x+y', '文字 $x+y'])
def test_unclosed_math_has_actionable_source_offset(text):
    with pytest.raises(ValueError, match='manuscript_unclosed_math:3:'):
        humanizer.text_outline(text, {})


def install_markdown_reading(monkeypatch, formula, *, missing=False, split=False, tamper=False):
    calls = []
    def generate(**kwargs):
        payload = json.loads(kwargs['prompt'])
        calls.append(payload)
        if kwargs['role_id'] == 'reviewer':
            return kwargs['validate']({'candidate_sha256': payload['candidate_sha256'], 'status':'pass',
                'checks':[{'name':name,'status':'pass','evidence':'本次完整公式与原稿范围匹配。'}
                          for name in ('mathematics','english','coverage','repetition')]}), {}
        span = next(span for span in payload['source_spans'] if span['written'] == formula)
        replacement = {**span,'spoken':'点 x 等于一，点 y 等于二','kind':'mathematics'}
        if split:
            replacement.update(start_char=span['start_char']+2,written=span['written'][2:])
        replacements = [] if missing else [replacement]
        all_edits = sorted([*replacements,*payload['markup_replacements']],key=lambda r:r['start_char'])
        spoken = payload['full_narration']
        for item in reversed(all_edits):
            spoken = spoken[:item['start_char']]+item['spoken']+spoken[item['end_char']:]
        value = {'source_sha256':payload['source_sha256'],'replacements':replacements,
                 'full_spoken_text':spoken.replace('结论','删除正文') if tamper else spoken}
        return kwargs['validate'](value), {}
    monkeypatch.setattr('manimind.stages.audio.generate_json_for_role',generate)
    return calls


def test_multiline_chinese_formula_is_one_audited_reading_with_exact_markup_mapping(plan, monkeypatch):
    plan.speech_policy = {'math_language':'zh-CN'}
    formula = '$$\n'+r'\begin{aligned} x&=1\\'+ '\n\n'+r'y&=2\quad\text{单位：米}\end{aligned}'+'\n$$'
    text = '# 标题\n\n**考虑** '+formula+'，得到结论。'
    rows = humanizer.text_outline(text, {'throughline':'推导'})
    source = deepcopy(rows)
    payload = spoken_reading_input(plan, rows)
    assert [s['written'] for s in payload['source_spans']] == [formula]
    calls = install_markdown_reading(monkeypatch, formula)
    spoken = prepare_spoken_narration(plan, 'markdown', rows, object())
    assert ''.join(row['spoken_text'] for row in spoken) == '标题\n\n考虑 点 x 等于一，点 y 等于二，得到结论。'
    assert rows == source
    record = json.loads((Path(plan.runtime_layout.project_context_dir)/'spoken-narration.json').read_text(encoding='utf-8'))
    assert record['candidate_sha256'] == digest(record['candidate']) == record['audit']['candidate_sha256']
    assert any(item['kind']=='markdown' and item['spoken']=='' for item in record['candidate']['replacements'])
    assert prepare_spoken_narration(plan, 'cached', rows, object()) == spoken
    assert len(calls) == 2


@pytest.mark.parametrize('options,error', [({'missing':True},'unconverted_notation'),
    ({'split':True},'invalid_source_span'), ({'tamper':True},'reconstruction_mismatch')])
def test_markdown_reading_cannot_drop_or_split_formula_or_rewrite_prose(plan, monkeypatch, options, error):
    plan.speech_policy = {'math_language':'zh-CN'}
    install_markdown_reading(monkeypatch, '$$x=1$$', **options)
    with pytest.raises(ValueError, match=error):
        prepare_spoken_narration(plan, 'invalid-markdown', [{'segment_id':'s1','narration':'**考虑** $$x=1$$，结论。'}], object())


def test_written_formula_catalog_does_not_mutate_source_evidence(plan):
    from manimind.artifact_store import write_project_output, read_project_output
    from manimind.production_assets import script_formula_catalog
    source = {'items':[{'id':'source-one','formula':'x=1','explanation':'原文定义'}]}
    write_project_output(plan, 'formula.catalog', source)
    text = '$x=1$，$$y=2$$，再用 $y=2$。'
    script = {'full_narration':text}
    catalog = script_formula_catalog(plan, script)
    assert len(catalog) == 2 and catalog[0]['id'] == 'source-one'
    assert len(catalog[1]['manuscript_spans']) == 2
    assert catalog[1]['formula'] == 'y=2' and catalog[1]['source'] == 'approved_manuscript'
    assert read_project_output(plan, 'formula.catalog') == source


def test_shot_ranges_cannot_cut_inside_a_written_formula():
    from manimind.models import ShotSpec
    text = '推导 $$x^2+y^2=1$$，结论。'
    shot = ShotSpec('one',[{'start_char':0,'end_char':len(text)}],0,100,'manim')
    shot.validate(text,100)
    shot.text_spans[0]['end_char'] = text.index('y^2')
    with pytest.raises(ValueError,match='shot_text_splits_formula:one'):
        shot.validate(text,100)


@pytest.mark.parametrize('valid', [True,False])
def test_imported_markdown_keeps_human_authority_and_rejects_unclosed_math_before_writes(plan, monkeypatch, valid):
    from test_executor_review_flow import _install_executor_stubs
    from test_production_graph import send
    from manimind import production_control as control
    from manimind.production_graph import snapshot
    from manimind.production_quality import fingerprint, script_content, require_preproduction
    _install_executor_stubs(monkeypatch)
    send(plan,'continue')
    script = control._read(plan,'narration.script')
    before = snapshot(plan).config, deepcopy(control.load_control(plan)), deepcopy(script)
    base = fingerprint(script_content(script['script_outline'],script['narrative_contract']))
    text = '# 用户定稿\n\n考虑 $x$。\n\n$$\nx^2\n\n+y^2=1\n'+('$$' if valid else '')
    monkeypatch.setattr('manimind.role_executor.call_json_role',lambda **_:pytest.fail('human manuscript needs no model content approval'))
    if not valid:
        with pytest.raises(ValueError,match='manuscript_unclosed_math'):
            send(plan,'import_script',base_sha256=base,text=text)
        assert (snapshot(plan).config,control.load_control(plan),control._read(plan,'narration.script')) == before
    else:
        send(plan,'import_script',base_sha256=base,text=text)
        assert send(plan,'continue')['checkpoint'] == 'script'
        imported = control._read(plan,'narration.script')
        assert imported['full_narration'] == text
        assert ''.join(row['narration'] for row in imported['script_outline']) == text
        require_preproduction(imported,plan)
