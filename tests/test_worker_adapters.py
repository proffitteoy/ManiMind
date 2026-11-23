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
    return {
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
            }
        ],
    }


def _install_text_stub(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("manimind.worker_adapters.load_llm_runtime_config", lambda: object())

    def _fake_generate_text_for_role(**kwargs):
        role_id = kwargs["role_id"]
        if role_id == "html_worker":
            return (
                "<!doctype html><html><head><title>demo</title></head><body><main>demo</main></body></html>",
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
    assert captured["env"]["PATH"].startswith(str(tmp_path))


def test_manimgl_worker_preserves_backend_through_render(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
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
