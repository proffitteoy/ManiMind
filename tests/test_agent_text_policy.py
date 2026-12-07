"""Negative cases for the architecture and instruction policy used in CI."""
import importlib.util
from pathlib import Path
import shutil
import subprocess

import pytest

_PATH = Path(__file__).resolve().parents[1] / 'scripts/audit-agent-text.py'
_SPEC = importlib.util.spec_from_file_location('agent_text_policy', _PATH)
policy = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(policy)


@pytest.mark.parametrize('source', [
    'from ..production_control import command',
    'import manimind.production_graph as graph',
    'from manimind.executor import run_to_review',
    'from .. import production_control',
    'from manimind import production_graph',
])
def test_stage_boundary_lint_rejects_controller_back_edges(tmp_path, source):
    stages = tmp_path / 'src/manimind/stages'
    stages.mkdir(parents=True)
    (stages / 'storyboard.py').write_text(source, encoding='utf-8')
    assert policy.check_boundaries(tmp_path)


def test_production_stages_have_no_controller_back_edges():
    assert policy.check_boundaries(_PATH.parents[1]) == []


def test_root_budget_counts_utf8_bytes_and_local_links_ignore_url_query(tmp_path, monkeypatch):
    notes = tmp_path/'AGENTS.md'
    media = tmp_path/'clip.mp4'
    media.write_bytes(b'link target')
    monkeypatch.setattr(policy, 'text_paths', lambda root: [notes])
    notes.write_text('[clip](clip.mp4?raw=true#preview)', encoding='utf-8')
    assert policy.check(tmp_path) == []
    notes.write_text('中'*401, encoding='utf-8')
    assert any('byte budget' in error for error in policy.check(tmp_path))
    notes.write_text('[missing](removed.md)', encoding='utf-8')
    assert any('missing local link' in error for error in policy.check(tmp_path))


def test_readding_retired_web_console_fails_policy(tmp_path, monkeypatch):
    (tmp_path/'AGENTS.md').write_text('中文。',encoding='utf-8')
    monkeypatch.setattr(policy,'text_paths',lambda root:[])
    assert policy.check(tmp_path) == []
    (tmp_path/'frontend/manimind-console').mkdir(parents=True)
    assert any('retired Web console' in error for error in policy.check(tmp_path))


def test_readding_a_retired_instruction_file_fails_policy(tmp_path, monkeypatch):
    notes = tmp_path/'AGENTS.md'
    notes.write_text('中文。',encoding='utf-8')
    skill = tmp_path/'resources/skills/new/SKILL.md'
    skill.parent.mkdir(parents=True)
    skill.write_text('new standing instructions',encoding='utf-8')
    monkeypatch.setattr(policy,'text_paths',lambda root:[notes,skill])
    assert any('retired instruction file' in error for error in policy.check(tmp_path))


def test_workspace_initialization_reports_missing_code_without_synthesizing_instructions(tmp_path):
    import json
    shell = shutil.which('pwsh') or shutil.which('powershell')
    if not shell:
        pytest.skip('PowerShell is required for workspace initialization')
    result = subprocess.run([shell, '-NoProfile', '-NonInteractive', '-File',
        str(_PATH.with_name('init-workspace.ps1')), '-Root', str(tmp_path)],
        capture_output=True, timeout=30)
    assert result.returncode == 0, result.stderr
    report = json.loads((tmp_path/'runtime/bootstrap-report.json').read_text(encoding='utf-8-sig'))
    assert 'resources\\skills\\manim\\components.py' in report['missing_paths']
    assert not (tmp_path/'resources/skills/manim/components.py').exists()
    assert list((tmp_path/'resources').rglob('*.md')) == []


def test_claim_inventory_preserves_each_sentence_and_fenced_example():
    rows = list(policy.claims('第一条。第二条。\n```python\nassert value\n```\n'))
    assert [(r[0], r[2], r[3]) for r in rows] == [
        (1, 'claim', '第一条。'), (1, 'claim', '第二条。'),
        (2, 'example', '```python\nassert value\n```')]


def test_request_admission_skill_is_replaced_by_its_real_sqlite_behavior_check(tmp_path, monkeypatch):
    script = _PATH.with_name('verify-request-admission.py')
    spec = importlib.util.spec_from_file_location('request_admission_behavior', script)
    verification = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(verification)
    monkeypatch.setenv('MANIMIND_PROGRESS_LOG', '0')
    result = verification.check_behavior(tmp_path)
    assert result['generated_pending_combinations'] == 8
    assert result['blocked_reopened_requests'] == 32
    assert result['bill_only_case'] == result['concurrent_admission_cases'] == 1
    assert result['cache_reuses'] == 4 and result['network_requests'] == 0


@pytest.mark.parametrize('narration_only',[False,True])
def test_script_reviewer_receives_the_executable_audit_contract(tmp_path,narration_only):
    import inspect
    from manimind.prompt_system import build_prompt_bundle, script_audit_recipe
    from manimind.production_quality import require_script_audit, require_narrative_audit
    from manimind.models import PipelineStage
    from test_context_assembly import _demo_plan
    bundle=build_prompt_bundle(plan=_demo_plan(tmp_path),session_id='audit-contract',role_id='reviewer',
        stage=PipelineStage.PLAN,recipe=script_audit_recipe(narration_only=narration_only),payload={})
    assert inspect.getsource(require_script_audit) in bundle.system_prompt
    assert inspect.getsource(require_narrative_audit) in bundle.system_prompt


def test_all_recipe_factories_and_audio_contracts_work_without_markdown_instructions(tmp_path, monkeypatch):
    from manimind import prompt_system
    from manimind.models import PipelineStage
    from test_context_assembly import _demo_plan
    read = Path.read_text
    resources = _PATH.parents[1]/'resources'
    def read_code_and_data(path, *args, **kwargs):
        if path.suffix == '.md' and path.resolve().is_relative_to(resources):
            pytest.fail('recipe attempted to load retired Markdown: '+str(path))
        return read(path, *args, **kwargs)
    monkeypatch.setattr(Path, 'read_text', read_code_and_data)
    plan = _demo_plan(tmp_path)
    for name, factory in vars(prompt_system).items():
        if not name.endswith('_recipe') or not callable(factory):
            continue
        recipe = factory()
        role, stage = 'coordinator', PipelineStage.PLAN
        if recipe.name in {'explorer-findings','lead-summary'}:
            role, stage = ('explorer' if recipe.name=='explorer-findings' else 'lead'), PipelineStage.SUMMARIZE
        elif recipe.name in {'planner-brief','narrative-options'}:
            role = 'planner'
        elif recipe.name in {'review-draft','script-preflight'}:
            role = 'reviewer'
            stage = PipelineStage.REVIEW if recipe.name=='review-draft' else PipelineStage.PLAN
        elif recipe.name in {'html-worker','svg-worker','manim-generate','manim-repair'}:
            role = 'manim_worker' if recipe.name.startswith('manim-') else recipe.name.replace('-','_')
            stage = PipelineStage.DISPATCH
        bundle = prompt_system.build_prompt_bundle(plan=plan,session_id='no-markdown',role_id=role,
            stage=stage,recipe=recipe,payload={})
        assert bundle.system_prompt
    for instruction in (*prompt_system.spoken_reading_instructions(),*prompt_system.narration_prosody_instructions()):
        import json
        from manimind.contract_store import audio_output_contract
        wire = json.loads(instruction)
        assert wire['output_contract'] == audio_output_contract(wire['operation'])
