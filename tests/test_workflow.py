"""工作流任务分发规则测试。"""

import json

import pytest

from manimind.models import AgentMode, SegmentModality, SegmentSpec, SourceBundle, WorkerKind
from manimind.workflow import build_project_plan, build_project_plan_from_manifest, load_project_plan


def test_hybrid_segment_dispatches_all_expected_workers() -> None:
    plan = build_project_plan(
        project_id="demo",
        title="demo",
        source_bundle=SourceBundle(paper_path="paper.pdf"),
        segments=[
            SegmentSpec(
                id="seg-1",
                title="hybrid",
                goal="goal",
                narration="narration",
                modality=SegmentModality.HYBRID,
                formulas=["x^2"],
                requires_svg_motion=True,
            )
        ],
    )

    workers = {task.worker for task in plan.tasks}
    assert workers == {WorkerKind.HTML, WorkerKind.MANIM, WorkerKind.SVG}


def test_creative_brief_roundtrips_through_the_existing_manifest_builder(manifest_payload):
    brief = {'central_question': '为什么需要跨尺度观察？', 'communication_goal': '理解尺度变化提供的信息',
             'allowed_depth': ['环的出现与消失'], 'default_exclusions': ['实现参数']}
    manifest_payload['source_bundle']['creative_brief'] = brief
    plan = build_project_plan_from_manifest(manifest_payload)
    assert plan.source_bundle.creative_brief == brief
    assert plan.source_bundle.to_dict()['creative_brief'] == brief
    assert build_project_plan_from_manifest(plan.to_dict()).source_bundle.creative_brief == brief
    assert 'creative_brief' not in SourceBundle().to_dict()


def test_manifest_readable_output_folder_keeps_project_state_id(manifest_payload, tmp_path, monkeypatch):
    from manimind import workflow
    from manimind.bootstrap import build_runtime_layout

    monkeypatch.setattr(workflow, 'build_runtime_layout', lambda project: build_runtime_layout(project, root=tmp_path))
    default = build_project_plan_from_manifest(manifest_payload)
    manifest_payload['runtime_layout'] = {'output_dir': '2026-12-05_拉普拉斯算子'}
    plan = build_project_plan_from_manifest(manifest_payload)
    assert plan.runtime_layout.output_dir == str(tmp_path / 'outputs' / '2026-12-05_拉普拉斯算子')
    assert plan.project_id == default.project_id
    assert plan.runtime_layout.project_context_dir == default.runtime_layout.project_context_dir
    assert build_project_plan_from_manifest(plan.to_dict()).runtime_layout == plan.runtime_layout
    assert not (tmp_path / 'outputs').exists()


@pytest.mark.parametrize('output_dir', ['', 42, '../elsewhere', 'nested/project'])
def test_manifest_output_folder_cannot_escape_outputs(manifest_payload, output_dir):
    manifest_payload['runtime_layout'] = {'output_dir': output_dir}
    with pytest.raises(ValueError, match='invalid_output_dir'):
        build_project_plan_from_manifest(manifest_payload)


@pytest.mark.parametrize('brief', [None, [], {'central_question': '问题'},
    {'central_question': ' ', 'communication_goal': '目标'}])
def test_invalid_creative_brief_is_rejected_before_production(brief):
    with pytest.raises(ValueError, match='creative_brief'):
        SourceBundle(creative_brief=brief)


def test_html_segment_only_dispatches_html_worker() -> None:
    plan = build_project_plan(
        project_id="demo",
        title="demo",
        source_bundle=SourceBundle(paper_path="paper.pdf"),
        segments=[
            SegmentSpec(
                id="seg-1",
                title="html",
                goal="goal",
                narration="narration",
                modality=SegmentModality.HTML,
            )
        ],
    )

    workers = [task.worker for task in plan.tasks]
    assert workers == [WorkerKind.HTML]


def test_project_plan_includes_verification_gate_and_agent_profiles() -> None:
    plan = build_project_plan(
        project_id="demo-project",
        title="demo",
        source_bundle=SourceBundle(paper_path="paper.pdf"),
        segments=[
            SegmentSpec(
                id="seg-1",
                title="hybrid",
                goal="goal",
                narration="narration",
                modality=SegmentModality.HYBRID,
                formulas=["x^2"],
                requires_svg_motion=True,
            )
        ],
    )

    execution_tasks = {task.id: task for task in plan.execution_tasks}
    assert execution_tasks["explore.references"].owner_role == "explorer"
    assert execution_tasks["plan.research_brief"].owner_role == "planner"
    assert execution_tasks["summarize.research"].blocked_by == ["explore.references"]
    assert execution_tasks["plan.storyboard"].blocked_by == ["plan.research_brief"]
    assert execution_tasks["review.outputs"].verification_required is True
    assert execution_tasks["review.outputs"].owner_role == "human_reviewer"
    assert execution_tasks["review.outputs"].blocked_by == [
        "render.seg-1.html",
        "render.seg-1.manim",
        "render.seg-1.svg",
    ]
    assert execution_tasks["review.outputs"].blocks == ["post_produce.outputs"]
    assert execution_tasks["post_produce.outputs"].blocked_by == [
        "review.outputs"
    ]
    assert execution_tasks["post_produce.outputs"].blocks == ["package.delivery"]
    assert execution_tasks["package.delivery"].blocked_by == [
        "post_produce.outputs"
    ]
    assert execution_tasks["package.delivery"].required_outputs == [
        "demo-project.asset.manifest"
    ]
    assert execution_tasks["render.seg-1.html"].stage.value == "dispatch"
    assert execution_tasks["package.delivery"].stage.value == "package"

    agent_profiles = {profile.id: profile for profile in plan.agent_profiles}
    assert agent_profiles["planner"].mode == AgentMode.READ_ONLY
    assert agent_profiles["reviewer"].mode == AgentMode.VERIFY_ONLY
    assert agent_profiles["human_reviewer"].mode == AgentMode.VERIFY_ONLY
    assert (
        plan.runtime_layout.project_context_dir.endswith(
            "runtime\\projects\\demo-project"
        )
        or plan.runtime_layout.project_context_dir.endswith(
            "runtime/projects/demo-project"
        )
    )


@pytest.fixture
def manifest_payload():
    return {
        "project_id": "manifest-test",
        "title": "构建计划",
        "source_bundle": {"paper_path": "legacy.md"},
        "segments": [{"id": "s1", "title": "one", "goal": "解释", "narration": "原稿。"}],
    }


def test_new_projects_default_to_chinese_and_legacy_manifests_keep_english(manifest_payload):
    from manimind.models import SourceBundle
    from manimind.workflow import build_project_plan, build_project_plan_from_manifest
    assert build_project_plan('new', 'new', SourceBundle(paper_path='paper.md'), []).speech_policy == {'math_language':'zh-CN'}
    assert build_project_plan_from_manifest(manifest_payload).speech_policy == {'math_language':'en-US'}
    manifest_payload['speech_policy'] = {'math_language':'zh-CN'}
    current = build_project_plan_from_manifest(manifest_payload)
    assert build_project_plan_from_manifest(current.to_dict()).speech_policy == {'math_language':'zh-CN'}
    assert 'speech_policy' not in current.source_bundle.to_dict()


@pytest.mark.parametrize('policy', [None, {}, 'zh-CN', {'math_language':'unknown'}, {'math_language':[]},
                                  {'math_language':'zh-CN','extra':True}])
def test_invalid_speech_policy_is_rejected(manifest_payload, policy):
    from manimind.workflow import build_project_plan_from_manifest
    manifest_payload['speech_policy'] = policy
    with pytest.raises(ValueError, match='invalid_speech_policy'):
        build_project_plan_from_manifest(manifest_payload)


@pytest.mark.parametrize("modality,workers", [
    ("html", {WorkerKind.HTML}),
    ("manim", {WorkerKind.MANIM}),
    ("svg", {WorkerKind.SVG}),
    ("hybrid", {WorkerKind.HTML, WorkerKind.MANIM, WorkerKind.SVG}),
])
def test_manifest_media_preserves_worker_routes(manifest_payload, modality, workers):
    manifest_payload["segments"][0]["modality"] = modality
    plan = build_project_plan_from_manifest(manifest_payload)
    assert {task.worker for task in plan.tasks} == workers
    assert plan.segments[0].narration == "原稿。"


def test_manifest_defaults_and_documents_do_not_restore_snapshot_state(manifest_payload):
    manifest_payload["source_bundle"]["documents"] = [
        {"path": "paper.md", "role": "raw_material"},
        {"path": "notes.md", "role": "focus_points", "consumer_roles": ["lead"]},
    ]
    manifest_payload.update(current_stage="done", production_context={"action": "delivery"},
                            execution_tasks=[], runtime_layout={})
    manifest_payload["segments"][0]["unused_snapshot_field"] = "ignored"
    plan = build_project_plan_from_manifest(manifest_payload)
    assert plan.source_bundle.source_paths() == ["paper.md", "notes.md"]
    assert plan.source_bundle.documents[1].consumer_roles == ["lead"]
    assert plan.segments[0].modality == SegmentModality.HYBRID
    assert plan.segments[0].estimated_seconds == 20
    assert plan.current_stage.value == "prestart" and plan.production_context is None
    assert next(task for task in plan.execution_tasks if task.id == "review.outputs").verification_required


def test_manifest_cli_and_api_accept_the_same_plan_without_runtime_writes(manifest_payload, tmp_path, monkeypatch):
    pytest.importorskip("fastapi")
    from backend.api.common import build_plan_from_manifest_payload
    from manimind import workflow
    from manimind.bootstrap import build_runtime_layout
    from manimind.main import build_plan_from_manifest

    monkeypatch.setattr(workflow, "build_runtime_layout", lambda project: build_runtime_layout(project, root=tmp_path))
    manifest = tmp_path / "project.json"
    manifest.write_text(json.dumps(manifest_payload, ensure_ascii=False), encoding="utf-8-sig")
    original = manifest.read_bytes()
    expected = build_project_plan_from_manifest(manifest_payload).to_dict()
    assert load_project_plan(manifest).to_dict() == expected
    assert build_plan_from_manifest(manifest) == expected
    assert build_plan_from_manifest_payload(manifest_payload).to_dict() == expected
    assert manifest.read_bytes() == original
    assert [path.name for path in tmp_path.iterdir()] == ["project.json"]


@pytest.mark.parametrize("change,message", [
    ("missing_title", "title"),
    ("missing_narration", "narration"),
    ("invalid_modality", "not a valid SegmentModality"),
    ("invalid_source", "unexpected keyword argument"),
])
def test_manifest_api_keeps_invalid_payload_errors(manifest_payload, change, message):
    fastapi = pytest.importorskip("fastapi")
    from backend.api.common import build_plan_from_manifest_payload

    if change == "missing_title":
        manifest_payload.pop("title")
    elif change == "missing_narration":
        manifest_payload["segments"][0].pop("narration")
    elif change == "invalid_modality":
        manifest_payload["segments"][0]["modality"] = "video"
    else:
        manifest_payload["source_bundle"]["unsupported"] = True
    with pytest.raises(fastapi.HTTPException) as error:
        build_plan_from_manifest_payload(manifest_payload)
    assert error.value.status_code == 400
    assert error.value.detail.startswith("invalid_manifest:") and message in error.value.detail
