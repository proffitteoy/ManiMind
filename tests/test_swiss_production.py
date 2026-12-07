"""唯一卡片墙接入的合同反例和可选真实渲染检查。"""
import copy
import json
import os
from pathlib import Path

import pytest

from manimind.swiss_production import (SKILL, compose_shot, skill_context, validate_shot_plan,
    require_swiss_evidence, require_swiss_review, shot_review_evidence)
from production_fixtures import shot_plan_reply, swiss_slots


def entry(duration=90):
    return {'segment_id':'test', 'narration':'同一个点沿着轴线移动。观察它经过的路径，再比较起点与终点。',
            'duration_seconds':duration}


@pytest.mark.parametrize('composition,body', [
    ('workbench', '<div class="mini on">波形</div>'),
    ('filter', '<div class="mini on">样本</div><aside class="tpl-filter in"><button class="fbtn pressed">尺度</button></aside>'),
    ('document', '<article class="tpl-doc in"><div class="oli wrt">延迟嵌入</div></article>'),
    ('wall', '<div class="tpl-wall show"><div class="slot on"><div class="sc">窗口</div></div></div>'),
])
def test_component_scenes_do_not_require_a_full_screen_card(composition,body):
    slots=swiss_slots()
    slots['markup']='<div id="head"><div class="h1">语音的形状</div></div><div id="chart">'+body+'</div>'
    shot=shot_plan_reply([entry(6)])['swiss_shots'][0]
    shot['composition']=composition
    page=compose_shot(slots,shot)
    assert body in page and '语音的形状' in page
    assert '#shot-content .tpl-filter.in' in page
    assert '#shot-content .tpl-doc .dh' in page
    assert '#shot-content .tpl-wall.show .slot::before' in page


@pytest.mark.parametrize('heading', [
    '<div class="title" style="color:#211F1C">旧标题</div>',
    '<div class="h1"><span style="opacity:0">隐藏的标题</span></div>',
    '直接写在标题框里的旧文字',
])
def test_main_heading_is_owned_by_the_composer_for_all_worker_formats(heading):
    from html.parser import HTMLParser
    slots=swiss_slots()
    slots['markup']=slots['markup'].replace('<div class="h1">语音的形状</div>',heading)
    # Fixture titles can vary; replace the entire original head content.
    import re
    slots['markup']=re.sub(r'<div id="head">.*?</div>\s*</div>', '<div id="head">'+heading+'</div>', slots['markup'], count=1, flags=re.S)
    shot=shot_plan_reply([entry(6)])['swiss_shots'][0]
    shot['title']='两个采样值 → 同一个点'
    page=compose_shot(slots,shot)
    assert 'data-manimind-title' in page and '两个采样值 → 同一个点' in page
    assert ':not([data-manimind-title])' in page
    assert 'opacity:1!important' in page


def test_planned_filter_scene_cannot_silently_become_another_card():
    shot=shot_plan_reply([entry(6)])['swiss_shots'][0]
    shot['composition']='filter'
    with pytest.raises(ValueError,match='composition_components_required'):
        compose_shot(swiss_slots(),shot)


def test_missing_composition_components_are_all_reported_in_the_markup_field():
    shot=shot_plan_reply([entry(6)])['swiss_shots'][0]
    shot['composition']='wall'
    with pytest.raises(ValueError,match='composition_components_required:wall') as caught:
        compose_shot(swiss_slots(),shot)
    diagnostic=caught.value.quality_diagnostic
    assert diagnostic['field']=='markup' and diagnostic['json_path']=='$.markup'
    assert diagnostic['missing_classes']==['sc','slot','tpl-wall']
    assert set(diagnostic['issues'][0]['expected'])=={'tpl-wall','slot','sc'}


def test_required_ids_report_the_markup_elements_instead_of_top_level_keys():
    slots = swiss_slots()
    slots['markup'] = slots['markup'].replace('id="head"', 'id="shot-head"').replace('id="chart"', 'id="shot-chart"')
    slots.update(head=1, chart=1)
    with pytest.raises(ValueError, match='swiss_head_and_chart_required') as caught:
        compose_shot(slots, shot_plan_reply([entry(18)])['swiss_shots'][0])
    diagnostic = caught.value.quality_diagnostic
    assert diagnostic['json_path']=='$.markup' and diagnostic['missing_ids']==['head','chart']
    assert diagnostic['misplaced_top_level_fields']==['head','chart']
    for issue, expected in zip(diagnostic['issues'], ('head','chart')):
        assert issue['field']=='markup' and issue['attribute']=='id'
        assert issue['actual']=='shot-'+expected and issue['expected']==expected
        assert slots['markup'][issue['field_offset']:issue['field_end_offset']]==issue['element']


def test_css_scope_diagnostic_locates_every_unscoped_selector_without_editing_it():
    slots=swiss_slots()
    slots['css']+='\n.left,.right {opacity:1}\n#shot-content .good{opacity:1}\n.tail{opacity:1}'
    before=copy.deepcopy(slots)
    with pytest.raises(ValueError,match='swiss_css_must_be_scoped') as caught:
        compose_shot(slots,shot_plan_reply([entry(18)])['swiss_shots'][0])
    diagnostic=caught.value.quality_diagnostic
    assert diagnostic['field']=='css' and diagnostic['json_path']=='$.css'
    assert [issue['actual'] for issue in diagnostic['issues']]==['.left','.right','.tail']
    for issue in diagnostic['issues']:
        assert slots['css'][issue['field_offset']:issue['field_end_offset']]==issue['actual']
        assert issue['expected']=='#shot-content '+issue['actual']
    assert slots==before


@pytest.mark.parametrize('fake', ['<!-- <div id="head"></div> -->', '<div data-id="head"></div>'])
def test_required_ids_must_belong_to_real_html_elements(fake):
    slots = swiss_slots()
    slots['markup'] = slots['markup'].replace('id="head"', 'id="other"')+fake
    with pytest.raises(ValueError, match='swiss_head_and_chart_required') as caught:
        compose_shot(slots, shot_plan_reply([entry(18)])['swiss_shots'][0])
    assert caught.value.quality_diagnostic['missing_ids']==['head']


def test_required_element_locations_survive_comments_and_attribute_whitespace():
    slots = swiss_slots()
    slots['markup'] = '<!-- title -->\n'+slots['markup'].replace('id="head"', 'id = "head"').replace('id="chart"', "id = 'chart'")
    page = compose_shot(slots, shot_plan_reply([entry(18)])['swiss_shots'][0])
    assert 'data-manimind-title' in page


@pytest.mark.parametrize('attribute', ['class = "{value}"', "class = '{value}'", 'class={value}'])
def test_component_classes_are_read_as_html_attributes(attribute):
    slots=swiss_slots()
    for name in ('cardFrame','cardInner'):
        slots['markup']=slots['markup'].replace('class="'+name+'"',attribute.format(value=name))
    assert 'data-manimind-title' in compose_shot(slots,shot_plan_reply([entry(18)])['swiss_shots'][0])


def test_composition_components_must_be_inside_the_chart():
    slots=swiss_slots()
    slots['markup']='<div id="head" class="mini">标题</div><div id="chart">图形</div>'
    shot=shot_plan_reply([entry(18)])['swiss_shots'][0]
    shot['composition']='workbench'
    with pytest.raises(ValueError,match='swiss_composition_components_required:workbench'):
        compose_shot(slots,shot)


@pytest.mark.parametrize('selector', [
    '#shot-content\n.cardFrame',
    '#shot-content\t.cardFrame',
    '#shot-content :is(.a,.b)',
    '#shot-content :not(:is(.a,.b),.c)',
    '#shot-content [data-label="a,b"]',
    '#shot-content/* scope */ .a, #shot-content\n.b',
])
def test_css_functions_attribute_commas_and_descendant_whitespace_are_valid(selector):
    slots=swiss_slots()
    slots['css']+='\n'+selector+' { opacity: 1; }'
    assert selector in compose_shot(slots,shot_plan_reply([entry(18)])['swiss_shots'][0])


@pytest.mark.parametrize('css,reason', [
    ('#shot-content + .outside {opacity:1}','swiss_css_must_be_scoped'),
    ('#shot-content ~ .outside {opacity:1}','swiss_css_must_be_scoped'),
    ('#shot-content :is(.a,.b), .outside {opacity:1}','swiss_css_must_be_scoped'),
    ('#shot-content .a {background:u\\72l(https://example.test/p.png)}','swiss_css_changes_chassis'),
    ('#shot-content .a { @import "elsewhere.css"; }','swiss_css_invalid'),
    ('#shot-content .a {broken declaration}','swiss_css_invalid'),
    ('#shot-content #st\\61ge {opacity:1}','swiss_css_changes_chassis'),
])
def test_parsed_css_still_rejects_escape_from_the_editable_layer(css,reason):
    slots=swiss_slots()
    slots['css']=css
    with pytest.raises(ValueError,match=reason):
        compose_shot(slots,shot_plan_reply([entry(18)])['swiss_shots'][0])


def test_scope_diagnostics_keep_exact_source_offsets_after_function_commas_and_comments():
    slots=swiss_slots()
    slots['css']='/* comma , */\n#shot-content :is(.a,.b),\n.outside[data-x="a,b"] {opacity:1}'
    with pytest.raises(ValueError,match='swiss_css_must_be_scoped') as caught:
        compose_shot(slots,shot_plan_reply([entry(18)])['swiss_shots'][0])
    issues=caught.value.quality_diagnostic['issues']
    assert len(issues)==1 and issues[0]['actual']=='.outside[data-x="a,b"]'
    issue=issues[0]
    assert slots['css'][issue['field_offset']:issue['field_end_offset']]==issue['actual']
    assert issue['field_line']==3


def test_reserved_id_checks_use_dom_attributes_not_equal_sign_spelling():
    slots=swiss_slots()
    slots['markup']+='<div id = "stage">错误底盘</div>'
    with pytest.raises(ValueError,match='swiss_reserved_id'):
        compose_shot(slots,shot_plan_reply([entry(18)])['swiss_shots'][0])


def test_shot_plan_requires_an_explicit_composition():
    row=entry(6)
    shots=shot_plan_reply([row])['swiss_shots']
    shots[0].pop('composition',None)
    with pytest.raises(ValueError,match='composition_required'):
        validate_shot_plan(shots,[row])


def test_shot_plan_failure_lists_all_missing_fields_and_the_complete_output_contract():
    row=entry(90)
    shots=shot_plan_reply([row])['swiss_shots']
    for shot in shots:
        for field in ('page_class','selection_reason','source','narration_quote','visual_action'):
            shot.pop(field)
    before=copy.deepcopy(shots)
    with pytest.raises(ValueError,match='swiss_chart_selection_required') as caught:
        validate_shot_plan(shots,[row])
    detail=json.loads(str(caught.value).split(':',1)[1])
    missing=detail['missing_fields_by_shot']
    assert len(missing)==len(shots)
    assert all(set(item['fields'])=={'page_class','selection_reason','source','narration_quote','visual_action'} for item in missing)
    schema=detail['output_contract']['properties']['swiss_shots']['items']
    assert {'segment_id','page_class','selection_reason','source','narration_quote','visual_action'}<=set(schema['required'])
    assert schema['properties']['page_class']['enum']==['A','B']
    assert shots==before


def test_skill_loads_full_workflow_and_selected_type_without_reading_gallery():
    context = skill_context('builtin:flow')
    assert 'skill' not in context
    assert 'adaptation' not in context
    css = context['references']['component_css']
    assert '.mini.dim{' in css and '.attr.fill{' in css and '.ctag.stick{' in css
    assert '.attr{' in css and '.cardFrame{' in css and '.slot{' in css
    for component in ('notebook','note','station-label','stamp','folder','dossier','postcard','balance','gears','progress'):
        assert f'#shot-content .lib-{component}' in css
    assert '#stage{' not in css and '<script>' not in css
    assert context['source']['style_id'] == 'ai-animation-card-wall-v1'
    assert 'id="head"' in context['slot_contract']['required_markup']
    assert 'id="chart"' in context['slot_contract']['required_markup']
    assert 'write_slots' in context['slot_contract']['tools']
    assert context['source']['template_sha256'] == 'b49a44c2477cf9dcab250ed755bff29d58d4e1a9291017ef50d0d81f284f2067'
    assert len(context['font_paths']) == 3
    # Ten selected motifs and their motion recipe stay bounded; upstream pages are excluded.
    assert len(json.dumps(context,ensure_ascii=False)) < 48000
    assert 'template.html' not in context


def test_only_selected_style_is_composed_without_original_film_content():
    page=compose_shot(swiss_slots(),shot_plan_reply([entry(18)])['swiss_shots'][0])
    for text in ('doubaoicon.png','thumb_p1.jpg','粉颊捧笺','个人文献库','>攒卡<','fonts.googleapis.com'):
        assert text not in page
    assert 'fonts/fonts.css' in page and 'cardFrame' in page
    assert 'linear-gradient(135deg,#f7d774' in page
    for component in ('cardFrame','cardInner'):
        slots=swiss_slots();slots['markup']=slots['markup'].replace(component,'other')
        with pytest.raises(ValueError,match='card_wall_components_required'):
            compose_shot(slots,shot_plan_reply([entry(18)])['swiss_shots'][0])
    slots=swiss_slots()
    slots['markup']=slots['markup'].replace('id="chart" class="cardFrame"','id="chart"')+'<div class="cardFrame"></div>'
    with pytest.raises(ValueError,match='card_wall_components_required'):
        compose_shot(slots,shot_plan_reply([entry(18)])['swiss_shots'][0])


def test_previous_style_receipt_cannot_pass_as_card_wall():
    with pytest.raises(ValueError,match='style_receipt_required'):
        require_swiss_evidence({'worker_role':'html_worker','metadata':{'swiss_production':{'version':1,'style_id':'swiss'}}})


def test_actual_adapter_binds_offline_fonts(tmp_path,monkeypatch):
    from test_worker_adapters import _plan,_task,_shared_context,_install_text_stub
    from manimind.worker_adapters import HtmlWorkerAdapter
    _install_text_stub(monkeypatch);plan=_plan(tmp_path)
    result=HtmlWorkerAdapter().render(plan=plan,segment=plan.segments[0],task=_task('render.seg-1.html','html_worker'),
        session_id='font-test',shared_context=_shared_context())
    evidence={'worker_role':'html_worker','metadata':result.metadata}
    require_swiss_evidence(evidence)
    record=result.metadata['swiss_production']['shots'][0]
    font=Path(record['html_path']).parent/'fonts/ZCOOLKuaiLe-Regular.ttf'
    font.write_bytes(b'changed font')
    with pytest.raises(ValueError,match='artifact_changed'):
        require_swiss_evidence(evidence)


def test_new_receipts_freeze_compiler_assets_instead_of_following_the_installation(tmp_path,monkeypatch):
    from test_worker_adapters import _plan,_task,_shared_context,_install_text_stub
    from manimind.worker_adapters import HtmlWorkerAdapter
    from manimind import swiss_production
    _install_text_stub(monkeypatch)
    plan=_plan(tmp_path)
    result=HtmlWorkerAdapter().render(plan=plan,segment=plan.segments[0],task=_task('render.seg-1.html','html_worker'),
        session_id='frozen-compiler',shared_context=_shared_context())
    receipt=result.metadata['swiss_production']
    assert receipt['version']==2
    record=receipt['shots'][0]
    reference=record['compilation']
    contract=json.loads(Path(reference['path']).read_text(encoding='utf-8'))
    assert contract['version']==2 and contract['compiler']=='card-wall-slots-v2'
    assert record['bindings'][reference['path']]==reference['sha256']
    # A new installation may replace every template, font and style asset. The
    # saved copy still recompiles exactly and verifies its own copied fonts.
    monkeypatch.setattr(swiss_production,'SKILL',tmp_path/'new-installation-without-old-assets')
    monkeypatch.setattr(swiss_production,'ROOT',tmp_path/'new-repository')
    require_swiss_evidence({'worker_role':'html_worker','metadata':result.metadata})


@pytest.mark.parametrize('change', ['missing','hash','version'])
def test_compilation_receipt_is_required_and_bound_to_its_exact_snapshot(tmp_path,monkeypatch,change):
    from test_worker_adapters import _plan,_task,_shared_context,_install_text_stub
    from manimind.worker_adapters import HtmlWorkerAdapter
    from manimind.swiss_production import sha
    _install_text_stub(monkeypatch)
    plan=_plan(tmp_path)
    result=HtmlWorkerAdapter().render(plan=plan,segment=plan.segments[0],task=_task('render.seg-1.html','html_worker'),
        session_id='compiler-tamper',shared_context=_shared_context())
    record=result.metadata['swiss_production']['shots'][0]
    reference=record['compilation']
    path=Path(reference['path'])
    if change=='missing':
        record.pop('compilation')
        reason='swiss_compilation_contract_required'
    else:
        contract=json.loads(path.read_text(encoding='utf-8'))
        contract['version']=99
        path.write_text(json.dumps(contract),encoding='utf-8')
        reason='swiss_compilation_contract_changed'
        if change=='version':
            reference['sha256']=sha(path)
            record['bindings'][str(path.resolve())]=sha(path)
            reason='swiss_compilation_version_unsupported'
    with pytest.raises(ValueError,match=reason):
        require_swiss_evidence({'worker_role':'html_worker','metadata':result.metadata})


def test_v1_receipt_retains_its_original_component_admission_contract(tmp_path,monkeypatch):
    from test_worker_adapters import _plan,_task,_shared_context,_install_text_stub
    from manimind.worker_adapters import HtmlWorkerAdapter
    from manimind.swiss_production import sha
    _install_text_stub(monkeypatch)
    plan=_plan(tmp_path)
    context=_shared_context()
    result=HtmlWorkerAdapter().render(plan=plan,segment=plan.segments[0],task=_task('render.seg-1.html','html_worker'),
        session_id='legacy-component-contract',shared_context=context)
    receipt=result.metadata['swiss_production']
    record=receipt['shots'][0]
    reference=record.pop('compilation')
    record['bindings'].pop(reference['path'])
    receipt['version']=1
    slots=swiss_slots()
    slots['markup']='<div id="head" class="mini">标题</div><div id="chart">图形</div>'
    shot=context['swiss_shots'][0]
    shot['composition']='workbench'
    with pytest.raises(ValueError,match='swiss_composition_components_required'):
        compose_shot(slots,shot)
    Path(record['slots_path']).write_text(json.dumps(slots),encoding='utf-8')
    Path(record['html_path']).write_text(compose_shot(slots,shot,contract_version=1),encoding='utf-8')
    browser_path=Path(record['browser_report'])
    browser=json.loads(browser_path.read_text(encoding='utf-8'))
    browser['source_sha256']=sha(Path(record['html_path']))
    browser_path.write_text(json.dumps(browser),encoding='utf-8')
    plan_path=Path(receipt['plan_path'])
    document=json.loads(plan_path.read_text(encoding='utf-8'))
    document['shots'][0]['composition']='workbench'
    plan_path.write_text(json.dumps(document),encoding='utf-8')
    receipt['plan_sha256']=sha(plan_path)
    for name in ('slots_path','html_path','browser_report'):
        record['bindings'][record[name]]=sha(Path(record[name]))
    require_swiss_evidence({'worker_role':'html_worker','metadata':result.metadata})


def test_html_renderer_cache_identity_includes_the_compiler_version(monkeypatch):
    from manimind import swiss_production
    from manimind.worker_adapters import _render_environment_key
    before=_render_environment_key('html')
    monkeypatch.setattr(swiss_production,'CONTRACT_VERSION',3)
    after=_render_environment_key('html')
    assert before!=after


@pytest.mark.parametrize('change,reason', [
    (lambda s:s[0].pop('chart_type'),'selection_required'),
    (lambda s:s[0].update(start_seconds=1),'timing_invalid'),
    (lambda s:s[0].update(end_seconds=60),'duration_outside'),
    (lambda s:s[0].update(narration_quote='不存在的原文'),'quote_not_in'),
    (lambda s:s[1].update(shot_id=s[0]['shot_id']),'id_invalid'),
])
def test_planner_cannot_skip_selection_or_coverage(change, reason):
    row=entry()
    shots=shot_plan_reply([row])['swiss_shots']
    change(shots)
    with pytest.raises(ValueError,match=reason):
        validate_shot_plan(shots,[row])


def test_long_narration_is_split_without_changing_text_or_audio_duration():
    row=entry(101)
    original=copy.deepcopy(row)
    shots=shot_plan_reply([row])['swiss_shots']
    validate_shot_plan(shots,[row])
    assert len(shots)==3 and shots[-1]['end_seconds']==101 and row==original


@pytest.mark.parametrize('field,value,reason', [
    ('markup','<html><body>自由生成整页</body></html>','outside_slot'),
    ('css',':root{--paper:black}','changes_chassis'),
    ('css','#shot-content #chart{width:100px} body{background:black}','changes_chassis'),
    ('cue_code','window.__timelines={};','changes_chassis'),
    ('cue_code','setTimeout(()=>{},100);','changes_chassis'),
])
def test_worker_cannot_replace_the_template(field,value,reason):
    slots=swiss_slots();slots[field]=value
    shot=shot_plan_reply([entry(18)])['swiss_shots'][0]
    with pytest.raises(ValueError,match=reason):
        compose_shot(slots,shot)


def test_axis_tick_ids_and_quoted_narration_are_not_engine_identifiers():
    slots=swiss_slots()
    slots['cue_code']="// 不调用 tick，不改写 DUR\non(0,()=>{$('#s1-tick-1');const id=`s1-tick-${1}`;});"
    compose_shot(slots,shot_plan_reply([entry(18)])['swiss_shots'][0])
    slots['cue_code']='on(0,()=>{const bad=`${window.__timelines={}}`;});'
    with pytest.raises(ValueError,match='changes_chassis'):
        compose_shot(slots,shot_plan_reply([entry(18)])['swiss_shots'][0])


def test_legacy_html_output_and_boolean_reviews_are_rejected():
    with pytest.raises(ValueError,match='receipt_required'):
        require_swiss_evidence({'worker_role':'html_worker','metadata':{'visual_quality':{'status':'pass'}}})
    evidence=[{'metadata':{'swiss_production':{'shots':[{'shot_id':'a'}]}}}]
    with pytest.raises(ValueError,match='per_shot_review_required'):
        require_swiss_review([],evidence)
    with pytest.raises(ValueError,match='review_blocked'):
        require_swiss_review([{'shot_id':'a','system':True}],evidence)


def test_actual_adapter_receipt_binds_template_plan_and_four_frames(tmp_path,monkeypatch):
    from test_worker_adapters import _plan,_task,_shared_context,_install_text_stub
    from manimind.worker_adapters import HtmlWorkerAdapter
    _install_text_stub(monkeypatch)
    plan=_plan(tmp_path)
    result=HtmlWorkerAdapter().render(plan=plan,segment=plan.segments[0],task=_task('render.seg-1.html','html_worker'),
        session_id='swiss-test',shared_context=_shared_context())
    evidence={'worker_role':'html_worker','segment_id':'seg-1','metadata':result.metadata,'artifact_files':result.artifact_files}
    require_swiss_evidence(evidence)
    assert len(shot_review_evidence([evidence])[0]['actual_mp4_key_frames']) == 4
    record=result.metadata['swiss_production']['shots'][0]
    page=Path(record['html_path']);page.write_text(page.read_text(encoding='utf-8')+'<!-- manual change -->',encoding='utf-8')
    with pytest.raises(ValueError,match='artifact_changed'):
        require_swiss_evidence(evidence)


def test_missing_fourth_key_frame_blocks_even_with_pass_status(tmp_path,monkeypatch):
    from test_worker_adapters import _plan,_task,_shared_context,_install_text_stub
    from manimind.worker_adapters import HtmlWorkerAdapter
    from manimind.swiss_production import sha
    _install_text_stub(monkeypatch);plan=_plan(tmp_path)
    result=HtmlWorkerAdapter().render(plan=plan,segment=plan.segments[0],task=_task('render.seg-1.html','html_worker'),
        session_id='swiss-test',shared_context=_shared_context())
    record=result.metadata['swiss_production']['shots'][0]
    path=Path(record['visual_report']);report=json.loads(path.read_text(encoding='utf-8'))
    report['samples'].pop();path.write_text(json.dumps(report),encoding='utf-8')
    # 模拟检查器错误地仍报pass；门禁独立核验时点覆盖。
    record['bindings'][str(path.resolve())]=sha(path)
    with pytest.raises(ValueError,match='four_key_frames_required'):
        require_swiss_evidence({'worker_role':'html_worker','metadata':result.metadata})


@pytest.mark.skipif(os.environ.get('MANIMIND_RUN_RENDER_SMOKE')!='1',reason='explicit real Chrome/FFmpeg/OCR smoke')
@pytest.mark.parametrize('multiple',[False,True])
def test_real_swiss_worker_render(tmp_path,monkeypatch,multiple):
    from test_worker_adapters import _plan,_task,_shared_context,_install_worker_model
    from manimind.worker_adapters import HtmlWorkerAdapter
    root=Path(os.environ.get('MANIMIND_SMOKE_ROOT',str(tmp_path)))/('multiple' if multiple else 'single')
    plan=_plan(root)
    context=_shared_context()
    if multiple:
        row=context['storyboard_outline'][0];row['duration_seconds']=30
        first=context['swiss_shots'][0];first['end_seconds']=15
        context['swiss_shots'].append({**first,'shot_id':'seg-1-2','start_seconds':15,'end_seconds':30})
    _install_worker_model(monkeypatch,json.dumps(swiss_slots()))
    result=HtmlWorkerAdapter().render(plan=plan,segment=plan.segments[0],task=_task('render.seg-1.html','html_worker'),
        session_id='swiss-browser-smoke',shared_context=context)
    require_swiss_evidence({'worker_role':'html_worker','metadata':result.metadata,'artifact_files':result.artifact_files})
    assert result.metadata['swiss_production']['shots']


@pytest.mark.skipif(os.environ.get('MANIMIND_RUN_RENDER_SMOKE')!='1',reason='explicit real Chrome/FFmpeg layout smoke')
def test_layout_diagnostics_locate_a_short_overlap_between_old_keyframes(tmp_path):
    import shutil
    import subprocess
    root = Path(__file__).resolve().parents[1]
    source = tmp_path/'index.html'
    source.write_text('''<!doctype html><style>
body{margin:0}#stage,#shot-content{position:relative;width:1920px;height:1080px}
#heading{position:absolute;top:20px;left:20px;font:40px Arial}
#chart{position:absolute;top:100px;left:0;width:1920px;height:740px}
#chart span{position:absolute;top:100px;font:40px Arial;white-space:nowrap}
#label-a{left:100px}#label-b{left:500px}#off-stage{left:1900px}
</style><div id="stage"><div id="shot-content"><div id="heading" data-manimind-title>Title</div>
<div id="chart"><span id="label-a">alpha</span><span id="label-b">beta</span>
<span id="off-stage">clipped label</span></div></div></div>
<script>window.__timelines={test:{duration:()=>1.2,seek:t=>{
document.querySelector('#label-b').style.left=(t>=.3&&t<.5?100:500)+'px';
}}};</script>''',encoding='utf-8')
    output = tmp_path/'layout.mp4'
    result = subprocess.run([shutil.which('node'),str(root/'scripts/html_to_video.js'),str(tmp_path),str(output),
        '--fps','10','--width','1920','--height','1080'],capture_output=True,text=True,timeout=60)
    assert result.returncode == 0, result.stderr
    report = json.loads(output.with_suffix('.render.json').read_text(encoding='utf-8'))
    samples = [row for row in report['layout_samples'] if .3 <= row['time_seconds'] < .5]
    assert samples, 'diagnostics must inspect the motion between the former four keyframes'
    overlap = next(issue for row in samples for issue in row['text_overlap_warnings'])
    assert {overlap['a_selector'],overlap['b_selector']} == {'#label-a','#label-b'}
    assert overlap['a_bbox']['left'] == overlap['b_bbox']['left'] == 100
    assert samples[0]['end_seconds'] == .4 and samples[0]['frames_scanned'] == 2
    assert report['layout_scope']['scope'] == 'every_exported_frame'
    assert sum(row['frames_scanned'] for row in report['layout_samples']) == 12
    assert len(report['layout_samples']) == 3  # clean / overlap / clean intervals
    clipped = next(row for row in samples[0]['text_visibility_warnings'] if row['selector']=='#off-stage')
    assert clipped['visible_fraction'] < .5 and clipped['bbox']['left'] == 1900


@pytest.mark.skipif(os.environ.get('MANIMIND_RUN_LIVE_SKILL_SMOKE')!='1',reason='explicit official DeepSeek integration smoke')
def test_live_coordinator_and_worker_use_the_swiss_skill(tmp_path):
    from test_worker_adapters import _plan,_task,_shared_context
    from manimind.worker_adapters import HtmlWorkerAdapter
    from manimind.role_executor import call_json_role as _call_json_role
    from manimind.llm_client import load_llm_runtime_config
    from manimind.prompt_system import swiss_shot_plan_recipe,PromptRecipe
    from manimind.context_assembly import PromptSectionCache
    from manimind.models import PipelineStage
    from manimind.swiss_production import write_index
    cfg=load_llm_runtime_config()
    assert all(route.base_url.rstrip('/') in {'https://api.deepseek.com','https://api.deepseek.com/v1'}
               for route in (cfg.primary,cfg.review,cfg.worker)), 'live smoke requires authorized official DeepSeek endpoint'
    root=Path(os.environ.get('MANIMIND_SMOKE_ROOT',str(tmp_path)))/'live'
    plan=_plan(root);context=_shared_context()
    row=context['storyboard_outline'][0]
    row.update(narration='把同一个点沿着横轴移动。起点和终点使用相同的坐标刻度，我们只比较位置，不把示意动画当作实验数据。',
               duration_seconds=18,estimated_seconds=18)
    context['research_summary']='公开的流程测试示例：点沿一条数轴移动，不代表论文数据。'
    reply,_=_call_json_role(cfg=cfg,plan=plan,session_id='live-skill-smoke',role_id='coordinator',
        stage=PipelineStage.PLAN,task_id='plan.storyboard',recipe=swiss_shot_plan_recipe(),
        payload={'entries':[row],'visual_references':skill_context()},prompt_cache=PromptSectionCache())
    validate_shot_plan(reply['swiss_shots'],[row]);context['swiss_shots']=reply['swiss_shots']
    result=HtmlWorkerAdapter().render(plan=plan,segment=plan.segments[0],task=_task('render.seg-1.html','html_worker'),
        session_id='live-skill-smoke',shared_context=context)
    evidence={'worker_role':'html_worker','segment_id':'seg-1','metadata':result.metadata,'artifact_files':result.artifact_files}
    require_swiss_evidence(evidence)
    write_index(Path(plan.runtime_layout.output_dir),[evidence])
    recipe=PromptRecipe(name='swiss-shot-qa',focus='逐镜卡片墙四问审核',deliverable='逐镜审核JSON',
        task_brief='仅核验这次公开几何示例的卡片墙制作。根据源码、实测浏览器几何和实际MP4 OCR/色板证据审四问，不冒充已观看本地图片或整片。',
        response_contract='返回summary,decision=pending_human_confirmation,risk_notes,must_check,evidence_checks及swiss_shot_checks；每镜shot_id与system/flatness/hierarchy/chart_match，每项{status:ok|block|missing,evidence:具体源码或测量依据}。')
    audit,_=_call_json_role(cfg=cfg,plan=plan,session_id='live-skill-smoke',role_id='reviewer',stage=PipelineStage.REVIEW,
        task_id='review.outputs',recipe=recipe,payload={'visual_skill':skill_context(),'swiss_shot_evidence':shot_review_evidence([evidence])},
        prompt_cache=PromptSectionCache())
    audit_path=Path(plan.runtime_layout.output_dir)/'swiss-smoke-audit.json'
    audit_path.write_text(json.dumps(audit,ensure_ascii=False,indent=2),encoding='utf-8')
    require_swiss_review(audit.get('swiss_shot_checks'),[evidence])


@pytest.mark.parametrize('coordinates',['local','master'])
def test_independent_shot_aliases_use_explicit_ids_and_measured_master_ranges(coordinates):
    entries=[{**entry(20),'segment_id':f'shot-{i}','shot_id':f'shot-{i}',
              'segment_ids':['same-manuscript-block'],
              'audio_timeline':{'sample_rate':24000,'source_start_sample':start*24000,
                                'source_end_sample':(start+20)*24000}}
             for i,start in enumerate((60,100))]
    shots=shot_plan_reply(entries)['swiss_shots']
    for shot,row in zip(shots,entries):
        shot.update(segment_id='same-manuscript-block',shot_id=row['shot_id'])
        if coordinates=='master':
            shot.update(start_seconds=row['audio_timeline']['source_start_sample']/24000,
                        end_seconds=row['audio_timeline']['source_end_sample']/24000)
    original_shots,original_entries=copy.deepcopy(shots),copy.deepcopy(entries)
    with pytest.raises(ValueError,match='coverage_mismatch'):
        validate_shot_plan(shots,entries)  # Archived evidence must already be canonical.
    canonical=validate_shot_plan(shots,entries,normalize=True)
    assert [s['segment_id'] for s in canonical]==['shot-0','shot-1']
    assert all((s['start_seconds'],s['end_seconds'])==(0,20) for s in canonical)
    assert validate_shot_plan(canonical,entries)==canonical
    assert shots==original_shots and entries==original_entries
    for raw,fixed in zip(shots,canonical):
        assert {k:v for k,v in raw.items() if k not in {'segment_id','start_seconds','end_seconds'}}=={
            k:v for k,v in fixed.items() if k not in {'segment_id','start_seconds','end_seconds'}}


@pytest.mark.parametrize('fault,reason',[
    ('unknown_shot','coverage_mismatch'),('unknown_source','coverage_mismatch'),
    ('wrong_end','timing_invalid'),('wrong_start','timing_invalid'),
    ('duplicate','id_invalid'),('quote','quote_not_in'),
])
def test_independent_shot_normalization_cannot_hide_missing_or_changed_evidence(fault,reason):
    row={**entry(20),'segment_id':'shot-known','shot_id':'shot-known','segment_ids':['source-block'],
         'audio_timeline':{'sample_rate':24000,'source_start_sample':2400000,'source_end_sample':2880000}}
    shots=shot_plan_reply([row])['swiss_shots']
    shots[0].update(segment_id='source-block',shot_id='shot-known',start_seconds=100,end_seconds=120)
    if fault=='unknown_shot':shots[0]['shot_id']='unrelated'
    elif fault=='unknown_source':shots[0]['segment_id']='unrelated'
    elif fault=='wrong_end':shots[0]['end_seconds']=121
    elif fault=='wrong_start':shots[0]['start_seconds']=99
    elif fault=='duplicate':shots.append(copy.deepcopy(shots[0]))
    elif fault=='quote':shots[0]['narration_quote']='不存在的引句'
    original=copy.deepcopy(shots)
    with pytest.raises(ValueError,match=reason) as failure:
        validate_shot_plan(shots,[row],normalize=True)
    if reason=='coverage_mismatch':
        detail=json.loads(str(failure.value).split(':',1)[1])
        assert detail['missing_segment_ids']==['shot-known']
        assert detail['unexpected_segment_ids']
    elif reason=='timing_invalid':
        detail=json.loads(str(failure.value).split(':',1)[1])
        assert detail['shot_id']=='shot-known' and detail['expected_start_seconds']==0
        assert detail['duration_seconds']==20
    assert shots==original


@pytest.mark.parametrize('tamper', [None, 'color', 'chassis'])
@pytest.mark.parametrize('old_layout', [False, True])
@pytest.mark.parametrize('old_metadata', [False, True])
def test_legacy_full_style_payload_keeps_exact_template_validation(tmp_path,monkeypatch,tamper,old_layout,old_metadata):
    import hashlib
    from manimind import swiss_production as production
    original_compose = production.compose_shot
    metadata = ("// This template has a 1920 x 1080 stage; independent captions use 192 px\n"
        "// and a 48 px bottom margin. Worker narration must stay above that band.\n"
        "document.querySelector('#shot-content').dataset.manimindCaptionTop = '840';\n")
    def current_compose(slots, shot):
        page = original_compose(slots, shot).replace(
            '#shot-content #chart{position:absolute;left:64px;top:166px;width:1792px;height:660px}',
            ':where(#shot-content #chart){position:absolute;inset:0}', 1)
        if metadata not in page:
            page = page.replace('document.head.appendChild(exportStyle);\n',
                                'document.head.appendChild(exportStyle);\n'+metadata, 1)
        return page
    monkeypatch.setattr(production, 'compose_shot', current_compose)
    from test_worker_adapters import _plan,_task,_shared_context,_install_text_stub
    from manimind.worker_adapters import HtmlWorkerAdapter
    _install_text_stub(monkeypatch)
    plan=_plan(tmp_path)
    result=HtmlWorkerAdapter().render(plan=plan,segment=plan.segments[0],task=_task('render.seg-1.html','html_worker'),
        session_id='legacy-style-test',shared_context=_shared_context())
    record=result.metadata['swiss_production']['shots'][0]
    html_path=Path(record['html_path'])
    style_text=(SKILL.parents[2]/'configs/visual-style.json').read_text(encoding='utf-8')
    style=json.loads(style_text)
    marker='const exportProfile='+json.dumps({key:style[key] for key in ('colors','sizes_px')},ensure_ascii=False)+';'
    page=html_path.read_text(encoding='utf-8')
    assert page.count(marker)==1
    legacy=page.replace(marker,'const exportProfile='+style_text+';',1)
    if old_metadata:
        legacy=legacy.replace("// This template has a 1920 x 1080 stage; independent captions use 192 px\n"
            "// and a 48 px bottom margin. Worker narration must stay above that band.\n"
            "document.querySelector('#shot-content').dataset.manimindCaptionTop = '840';\n", '', 1)
    if old_layout:
        legacy=legacy.replace(':where(#shot-content #chart){position:absolute;inset:0}',
            '#shot-content #chart{position:absolute;left:64px;top:166px;width:1792px;height:660px}',1)
    if tamper=='color':
        legacy=legacy.replace('"paper": "#F0E5C8"','"paper": "#000000"',1)
    elif tamper=='chassis':
        legacy=legacy.replace('</body>','<div>unapproved chassis change</div></body>',1)
    html_path.write_text(legacy,encoding='utf-8')
    browser_path=Path(record['browser_report'])
    browser=json.loads(browser_path.read_text(encoding='utf-8'))
    browser['source_sha256']=hashlib.sha256(html_path.read_bytes()).hexdigest()
    browser_path.write_text(json.dumps(browser),encoding='utf-8')
    for path in (html_path,browser_path):
        record['bindings'][str(path.resolve())]=hashlib.sha256(path.read_bytes()).hexdigest()
    evidence={'worker_role':'html_worker','metadata':result.metadata}
    if tamper:
        with pytest.raises(ValueError,match='swiss_template_bypassed'):
            require_swiss_evidence(evidence)
    else:
        require_swiss_evidence(evidence)


@pytest.mark.parametrize('fraction',[0.0,0.1])
def test_chart_size_is_not_a_visual_veto(tmp_path,monkeypatch,fraction):
    import hashlib
    from test_worker_adapters import _plan,_task,_shared_context,_install_text_stub
    from manimind.worker_adapters import HtmlWorkerAdapter
    _install_text_stub(monkeypatch)
    plan=_plan(tmp_path)
    result=HtmlWorkerAdapter().render(plan=plan,segment=plan.segments[0],task=_task('render.seg-1.html','html_worker'),
        session_id='small-chart',shared_context=_shared_context())
    record=result.metadata['swiss_production']['shots'][0]
    browser_path=Path(record['browser_report'])
    browser=json.loads(browser_path.read_text(encoding='utf-8'))
    browser['chart_area_fraction']=fraction
    browser_path.write_text(json.dumps(browser),encoding='utf-8')
    record['bindings'][str(browser_path.resolve())]=hashlib.sha256(browser_path.read_bytes()).hexdigest()
    require_swiss_evidence({'worker_role':'html_worker','metadata':result.metadata})


def test_composed_shots_have_no_corner_overlays_and_keep_source_metadata():
    from html.parser import HTMLParser
    class Elements(HTMLParser):
        def __init__(self):
            super().__init__()
            self.ids=[]
        def handle_starttag(self, tag, attrs):
            self.ids.extend(value for key,value in attrs if key=='id')
    shot=shot_plan_reply([entry(18)])['swiss_shots'][0]
    shot['source']='只保存在元数据里的来源'
    original=copy.deepcopy(shot)
    page=compose_shot(swiss_slots(),shot)
    elements=Elements();elements.feed(page)
    assert 'chap' not in elements.ids and 'src' not in elements.ids
    assert {'head','chart','shot-content'} <= set(elements.ids)
    assert shot['source'] not in page and shot==original
@pytest.mark.parametrize('changes', [{'title':'明确新标题'}, {'title':'标题', 'markup':'不能改正文'}])
def test_title_only_repair_checks_parent_and_exact_fields(changes):
    import hashlib
    from manimind.swiss_production import title_only_slots
    parent = json.dumps({'css':'css','markup':'原标题也在正文中','cue_code':'动画原件'}, ensure_ascii=False).encode()
    repair = {'kind':'title_only','shot_id':'shot-05',
              'base_candidate_sha256':hashlib.sha256(parent).hexdigest(), 'changes':changes}
    if len(changes)>1:
        with pytest.raises(ValueError, match='fields_invalid'):
            title_only_slots(repair, parent)
    else:
        assert title_only_slots(repair, parent)==parent.decode()
        with pytest.raises(ValueError, match='parent_changed'):
            title_only_slots(repair, parent+b' ')
