"""真实 worker 适配层测试。"""

from pathlib import Path

import pytest

from manimind.bootstrap import build_runtime_layout
from manimind.models import (
    ExecutionTask,
    PipelineStage,
    RuntimeLayout,
    SegmentModality,
    SegmentSpec,
    SourceBundle,
)
from manimind.worker_adapters import (
    HtmlWorkerAdapter,
    ManimWorkerAdapter,
    SvgWorkerAdapter,
    WorkerExecutionError,
    _validate_scene_code,
)


@pytest.mark.parametrize("expression", [
    'always_redraw(lambda: MathTex("x"))',
    'always_redraw(lambda: VGroup(Tex("x"), Dot()))',
])
def test_manim_preflight_rejects_per_frame_latex(expression: str) -> None:
    code = f"from manim import *\nclass Demo(Scene):\n    def construct(self):\n        formula = {expression}\n"
    with pytest.raises(WorkerExecutionError, match="dynamic_tex_redraw"):
        _validate_scene_code(code, "Demo")


def test_manim_preflight_allows_numeric_updaters_and_comments() -> None:
    code = '''from manim import *
class Demo(Scene):
    def construct(self):
        # always_redraw(lambda: Tex("x")) is intentionally avoided.
        label = "always_redraw(lambda: MathTex('x'))"
        number = always_redraw(lambda: DecimalNumber(1.5))
'''
    _validate_scene_code(code, "Demo")
from manimind.workflow import build_project_plan


def test_configured_renderer_takes_precedence_over_global_path(monkeypatch, tmp_path):
    from manimind.worker_adapters import _find_tool
    configured = tmp_path/'isolated-manim.exe'
    configured.write_bytes(b'isolated renderer')
    monkeypatch.setenv('MANIMIND_MANIM_PATH', str(configured))
    monkeypatch.setattr('shutil.which', lambda name: 'C:/global/manim.exe')
    assert _find_tool('manim', 'MANIMIND_MANIM_PATH') == str(configured)
    monkeypatch.delenv('MANIMIND_MANIM_PATH')
    assert _find_tool('manim', 'MANIMIND_MANIM_PATH') == 'C:/global/manim.exe'


def _plan(tmp_path: Path):
    plan = build_project_plan(
        project_id="adapter-demo",
        title="adapter-demo",
        source_bundle=SourceBundle(paper_path="demo.md"),
        segments=[
            SegmentSpec(
                id="seg-1",
                title="title",
                goal="goal",
                narration="narration",
                modality=SegmentModality.HYBRID,
                formulas=["x^2"],
                requires_svg_motion=True,
            )
        ],
    )
    layout = build_runtime_layout("adapter-demo", root=tmp_path)
    plan.runtime_layout = RuntimeLayout(
        project_context_dir=layout.project_context_dir,
        session_context_root=layout.session_context_root,
        output_dir=layout.output_dir,
        bootstrap_report=layout.bootstrap_report,
        doctor_report=layout.doctor_report,
    )
    return plan


def _task(task_id: str, role: str) -> ExecutionTask:
    return ExecutionTask(
        id=task_id,
        subject="test",
        owner_role=role,
        active_form="testing",
        stage=PipelineStage.DISPATCH,
    )


def _shared_context() -> dict:
    context = {
        "research_summary": "summary",
        "glossary_terms": ["term"],
        "formula_catalog": [{"formula": "x^2", "explanation": "demo", "usage": "demo"}],
        "style_guide": ["simple", "consistent-terms"],
        "planner_brief": {"must_checks": ["consistency"]},
        "storyboard_outline": [
            {
                "segment_id": "seg-1",
                "narration": "narration",
                "estimated_seconds": 12,
                "duration_seconds": 12,
            }
        ],
    }
    from production_fixtures import shot_plan_reply
    context['swiss_shots']=shot_plan_reply(context['storyboard_outline'])['swiss_shots']
    return context


def _install_text_stub(monkeypatch: pytest.MonkeyPatch) -> None:
    from production_fixtures import visual_report
    def fake_render(folder,path,**_):
        path.write_bytes(b'external renderer fixture')
        from manimind.swiss_production import sha
        import json
        path.with_suffix('.render.json').write_text(json.dumps({'errors':[], 'source_sha256':sha(folder/'index.html'),
            'chart_area_fraction':.6}),encoding='utf-8')
        return path
    monkeypatch.setattr('manimind.worker_adapters.render_html_to_video',fake_render)
    monkeypatch.setattr('manimind.worker_adapters.inspect_video',visual_report)
    monkeypatch.setattr("manimind.worker_adapters.load_llm_runtime_config", lambda: object())

    def _fake_generate_text_for_role(**kwargs):
        role_id = kwargs["role_id"]
        if role_id == "html_worker":
            import json
            from production_fixtures import swiss_slots
            return (
                json.dumps(swiss_slots()),
                {"model": "stub-html"},
            )
        if role_id == "svg_worker":
            return (
                "<svg xmlns=\"http://www.w3.org/2000/svg\" viewBox=\"0 0 1280 720\"><text x=\"40\" y=\"80\">demo</text></svg>",
                {"model": "stub-svg"},
            )
        return (
            "from manim import *\n\nclass SegmentSeg1Scene(Scene):\n    def construct(self):\n        self.add(Text('demo'))\n",
            {"model": "stub-manim"},
        )

    monkeypatch.setattr(
        "manimind.worker_adapters.generate_text_for_role",
        _fake_generate_text_for_role,
    )


def test_html_adapter_renders_html_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan = _plan(tmp_path)
    segment = plan.segments[0]
    _install_text_stub(monkeypatch)
    result = HtmlWorkerAdapter().render(
        plan=plan,
        segment=segment,
        task=_task("render.seg-1.html", "html_worker"),
        session_id="session-1",
        shared_context=_shared_context(),
    )
    assert result.artifact_files
    assert Path(result.artifact_files[0]).exists()


def test_svg_adapter_renders_svg_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan = _plan(tmp_path)
    segment = plan.segments[0]
    _install_text_stub(monkeypatch)
    result = SvgWorkerAdapter().render(
        plan=plan,
        segment=segment,
        task=_task("render.seg-1.svg", "svg_worker"),
        session_id="session-1",
        shared_context=_shared_context(),
    )
    assert result.artifact_files
    assert Path(result.artifact_files[0]).exists()


def test_manim_adapter_raises_when_binary_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan = _plan(tmp_path)
    segment = plan.segments[0]
    monkeypatch.setattr("manimind.worker_adapters._find_tool", lambda *_args, **_kwargs: None)
    with pytest.raises(WorkerExecutionError):
        ManimWorkerAdapter().render(
            plan=plan,
            segment=segment,
            task=_task("render.seg-1.manim", "manim_worker"),
            session_id="session-1",
            shared_context=_shared_context(),
        )


def test_manimgl_import_and_generation_contract() -> None:
    from manimind.prompt_system import manim_generate_recipe, manim_repair_recipe

    code = "from manimlib import *\nclass Demo(Scene):\n    def construct(self):\n        self.add(Text('demo'))\n"
    _validate_scene_code(code, "Demo", backend="manimgl")
    with pytest.raises(WorkerExecutionError, match="missing_manim_star_import"):
        _validate_scene_code(code, "Demo", backend="manimce")
    assert "from manimlib import *" in manim_generate_recipe("manimgl").response_contract
    assert "manimgl" in " ".join(manim_repair_recipe("manimgl").extra_rules)


def test_manimgl_command_uses_gl_flags(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace
    from manimind.worker_adapters import _render_scene

    captured = {}

    def fake_run(command, **kwargs):
        captured.update(command=command, **kwargs)
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    monkeypatch.setattr("manimind.worker_adapters.subprocess.run", fake_run)
    success, _ = _render_scene(manim_bin=str(tmp_path / "manimgl"), scene_file=tmp_path / "scene.py",
                               scene_class="Demo", quality="qh", timeout=10,
                               media_dir=tmp_path / "media", backend="manimgl")
    assert success
    assert "--hd" in captured["command"] and "-w" in captured["command"]
    assert "--video_dir" in captured["command"] and "--media_dir" not in captured["command"]
    assert "--config_file" in captured["command"]
    assert captured['command'][captured['command'].index('--resolution')+1] == '1920x1080'
    assert captured["env"]["PATH"].startswith(str(tmp_path))


def test_html_renderer_uses_the_shared_canvas_instead_of_old_default(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from manimind.worker_adapters import render_html_to_video
    target = tmp_path/'scene.mp4'
    captured = []

    def render(command, **kwargs):
        captured.extend(command)
        target.write_bytes(b'fixture video')
        return SimpleNamespace(returncode=0, stdout='', stderr='')

    monkeypatch.setattr('manimind.worker_adapters.subprocess.run', render)
    render_html_to_video(tmp_path, target)
    assert captured[captured.index('--width')+1] == '1920'
    assert captured[captured.index('--height')+1] == '1080'


def test_manimgl_worker_preserves_backend_through_render(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from production_fixtures import visual_report
    monkeypatch.setattr('manimind.worker_adapters.inspect_video',visual_report)
    monkeypatch.setenv("MANIMIND_MANIM_BACKEND", "manimgl")
    monkeypatch.setenv("MANIMIND_MANIMGL_PATH", str(tmp_path / "manimgl"))
    monkeypatch.setattr("manimind.worker_adapters.load_llm_runtime_config", lambda: object())
    monkeypatch.setattr("manimind.worker_adapters.generate_text_for_role", lambda **_: (
        "from manimlib import *\nclass SegmentSeg1Scene(Scene):\n    def construct(self):\n        self.add(Text('demo'))\n", {}))

    def fake_render(**kwargs):
        assert kwargs["backend"] == "manimgl"
        (kwargs["media_dir"] / "SegmentSeg1Scene.mp4").write_bytes(b"rendered")
        return True, "ok"

    monkeypatch.setattr("manimind.worker_adapters._render_scene", fake_render)
    plan = _plan(tmp_path)
    result = ManimWorkerAdapter().render(plan=plan, segment=plan.segments[0],
        task=_task("render.seg-1.manim", "manim_worker"), session_id="session-1", shared_context=_shared_context())
    assert result.metadata["backend"] == "manimgl"
    assert (Path(plan.runtime_layout.output_dir) / "manim" / "seg-1" / "media" / "manimgl").is_dir()


@pytest.mark.parametrize('repair_passes',[True,False])
def test_html_visual_feedback_is_retried_once_and_never_bypassed(tmp_path,monkeypatch,repair_passes):
    from production_fixtures import visual_report
    from manimind.worker_adapters import WorkerExecutionError
    _install_text_stub(monkeypatch)
    inspected=[]

    def inspect(path, **kwargs):
        inspected.append(path)
        if len(inspected)==1 or not repair_passes:
            raise RuntimeError('too_much_screen_text')
        return visual_report(path, **kwargs)

    monkeypatch.setattr('manimind.worker_adapters.inspect_video',inspect)
    plan=_plan(tmp_path)
    kwargs={'plan':plan,'segment':plan.segments[0],'task':_task('render.seg-1.html','html_worker'),
            'session_id':'session-1','shared_context':_shared_context()}
    if repair_passes:
        result=HtmlWorkerAdapter().render(**kwargs)
        assert result.metadata['attempts']==2
    else:
        with pytest.raises(WorkerExecutionError,match='html_render_or_visual_quality_failed'):
            HtmlWorkerAdapter().render(**kwargs)
    assert len(inspected)==2


def test_swiss_browser_errors_return_to_worker_with_failure_evidence(tmp_path,monkeypatch):
    import json
    _install_text_stub(monkeypatch)
    original_render=__import__('manimind.worker_adapters',fromlist=['render_html_to_video']).render_html_to_video
    attempts=[]
    def render(folder,path,**kwargs):
        original_render(folder,path,**kwargs)
        attempts.append(path)
        if len(attempts)==1:
            report=path.with_suffix('.render.json')
            browser=json.loads(report.read_text(encoding='utf-8'));browser['errors']=['console: broken chart']
            report.write_text(json.dumps(browser),encoding='utf-8')
    monkeypatch.setattr('manimind.worker_adapters.render_html_to_video',render)
    plan=_plan(tmp_path)
    result=HtmlWorkerAdapter().render(plan=plan,segment=plan.segments[0],task=_task('render.seg-1.html','html_worker'),
        session_id='session-1',shared_context=_shared_context())
    assert len(attempts)==2 and result.metadata['attempts']==2
    assert (attempts[0].parent/'attempt-1.failure.json').is_file()
