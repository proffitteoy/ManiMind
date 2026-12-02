"""Verify components reach production prompts and frozen visual dependencies."""
import hashlib
import json
import re
from pathlib import Path

import pytest

from manimind import production_assets, swiss_production
from manimind.models import PipelineStage
from manimind.prompt_system import (PromptRecipe, approved_visual_recipe, build_prompt_bundle, html_worker_recipe,
    manim_generate_recipe, manim_repair_recipe, swiss_shot_plan_recipe, visual_reference_context)
from test_context_assembly import _demo_plan


@pytest.mark.parametrize('recipe',[manim_generate_recipe(),manim_repair_recipe()])
def test_full_component_source_reaches_manim_generation_and_repair(tmp_path,recipe):
    bundle=build_prompt_bundle(plan=_demo_plan(tmp_path),session_id='components',
        role_id='manim_worker',stage=PipelineStage.DISPATCH,recipe=recipe,payload={})
    source=Path(__file__).resolve().parents[1]/'resources/skills/manim/components.py'
    assert source.read_text(encoding='utf-8') in bundle.system_prompt
    assert 'def grow_cloud_complex(' in bundle.system_prompt
    assert 'def push_stack(' in bundle.system_prompt


def test_storyboard_sees_component_guide_without_loading_full_python(tmp_path):
    bundle=build_prompt_bundle(plan=_demo_plan(tmp_path),session_id='components',
        role_id='coordinator',stage=PipelineStage.PLAN,
        recipe=PromptRecipe(name='audio-visual-plan',focus='分镜',deliverable='镜头表',
            task_brief='按已确认稿选择媒介',response_contract='JSON'),payload={})
    assert 'grow_cloud_complex' in bundle.system_prompt
    assert 'def grow_cloud_complex(' not in bundle.system_prompt


@pytest.mark.parametrize('role,stage,recipe',[
    ('coordinator',PipelineStage.PLAN,PromptRecipe(name='audio-visual-plan',focus='分镜',
        deliverable='镜头表',task_brief='按已确认稿选择媒介',response_contract='JSON')),
    ('coordinator',PipelineStage.PLAN,approved_visual_recipe()),
    ('coordinator',PipelineStage.PLAN,swiss_shot_plan_recipe()),
    ('html_worker',PipelineStage.DISPATCH,html_worker_recipe()),
])
def test_html_planning_and_worker_receive_styles_and_upward_motion(tmp_path,role,stage,recipe):
    references=visual_reference_context()
    bundle=build_prompt_bundle(plan=_demo_plan(tmp_path),session_id='components',role_id=role,
        stage=stage,recipe=recipe,payload={'visual_references':references})
    skill=(Path(__file__).resolve().parents[1]/'resources/skills/html-animation/SKILL.md').read_text(encoding='utf-8')
    assert '.lib-dossier-paper{' in bundle.user_prompt
    assert 'skill' not in references
    assert '先向上抽出，再移旁展开' not in bundle.user_prompt
    assert bundle.system_prompt.count(skill)==1
    section=bundle.system_prompt.split('### 档案袋：先向上抽出，再移旁展开',1)[1]
    slots=json.loads(re.search(r'```json\n(.*?)\n```',section,re.S)[1])
    page=swiss_production.compose_shot(slots,{'title':'档案袋','composition':'diagram',
        'start_seconds':0,'end_seconds':6,'source':'教学示例','narration_quote':'先从上方抽取'})
    assert slots['cue_code'] in page
    assert "translate(0px,'+(-430*p)" in slots['cue_code']


def test_manim_component_changes_invalidate_visual_bindings_without_binding_bytecode(tmp_path,monkeypatch):
    root=tmp_path/'repo'
    html=root/'resources/skills/html-animation';html.mkdir(parents=True)
    style=root/'configs/visual-style.json';style.parent.mkdir();style.write_text('{}')
    (html/'SKILL.md').write_text('html')
    manim=root/'resources/skills/manim'
    for name in ('SKILL.md','references/components.md','components.py','SOURCE.json'):
        path=manim/name;path.parent.mkdir(parents=True,exist_ok=True);path.write_text('before')
    bytecode=manim/'__pycache__/components.pyc';bytecode.parent.mkdir();bytecode.write_bytes(b'cache')
    monkeypatch.setattr(production_assets,'__file__',str(root/'src/manimind/production_assets.py'))
    monkeypatch.setattr(swiss_production,'SKILL',html)
    before=production_assets.visual_bindings()
    source=manim/'components.py';source.write_text('after')
    after=production_assets.visual_bindings()
    assert str(source) in before and before[str(source)]!=after[str(source)]
    assert after[str(source)]==hashlib.sha256(source.read_bytes()).hexdigest()
    assert before[str(style)]==after[str(style)] and str(bytecode) not in after
