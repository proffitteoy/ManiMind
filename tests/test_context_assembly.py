"""上下文装配与提示词分段测试。"""

import json
from copy import deepcopy
from pathlib import Path

import pytest

from manimind.bootstrap import build_runtime_layout
from manimind.context_assembly import (
    PromptSectionCache,
    build_context_packet,
    build_default_prompt_sections,
    build_worker_context,
)
from manimind.models import (
    PipelineStage,
    RuntimeLayout,
    SegmentModality,
    SegmentSpec,
    SourceBundle,
)
from manimind.workflow import build_project_plan


def test_worker_context_keeps_its_segment_and_preserves_the_shared_input():
    segment = _demo_plan().segments[0]
    shared = {
        'storyboard_outline': [{'segment_id': segment.id, 'formulas': ['x^2']},
            {'segment_id': 'other', 'formulas': ['y']}],
        'swiss_shots': [{'segment_id': segment.id, 'shot_id': 'one'},
            {'segment_id': 'other', 'shot_id': 'two'}],
        'planner_brief': {'segment_priorities': [{'segment_id': segment.id, 'goal': 'local'},
            {'segment_id': 'other', 'goal': 'foreign'}], 'overview': 'global routing'},
        'formula_catalog': [{'formula': 'x^2'}, {'formula': 'y'}],
        'research_summary': {'conclusion': 'shared facts'}, 'style_guide': ['same style'],
    }
    before = deepcopy(shared)
    local = build_worker_context(segment, shared)
    assert local['storyboard_outline'] == [shared['storyboard_outline'][0]]
    assert local['swiss_shots'] == [shared['swiss_shots'][0]]
    assert local['planner_brief'] == {'segment_priorities': [{'segment_id': segment.id, 'goal': 'local'}]}
    assert local['formula_catalog'] == [{'formula': 'x^2'}]
    assert local['research_summary'] == shared['research_summary']
    assert local['style_guide'] == shared['style_guide']
    assert local is not shared and shared == before


def test_worker_shot_context_uses_measured_overlap_and_includes_boundary_bookmarks():
    segment = _demo_plan().segments[0]
    sentences = [
        {'text': 'before', 'start_seconds': 0, 'end_seconds': 2},
        {'text': 'overlap', 'start_seconds': 1, 'end_seconds': 3},
        {'text': 'inside', 'start_seconds': 2, 'end_seconds': 4},
        {'text': 'after', 'start_seconds': 4, 'end_seconds': 5},
    ]
    shared = {'_swiss_shot': {'shot_id': 'one', 'start_seconds': 2, 'end_seconds': 4},
        'storyboard_outline': [{'segment_id': segment.id, 'audio_timeline': {
            'sentences': sentences, 'bookmarks': [{'time_seconds': t} for t in [1, 2, 3, 4, 5]]}}]}
    before = deepcopy(shared)
    timing = build_worker_context(segment, shared)['storyboard_outline'][0]['audio_timeline']
    assert timing['sentences'] == sentences[1:3]
    assert timing['bookmarks'] == [{'time_seconds': t} for t in [2, 3, 4]]
    assert (timing['window_start_seconds'], timing['window_end_seconds']) == (2, 4)
    assert timing['timing_origin'] == 'segment seconds; subtract window_start_seconds for shot-local cues'
    assert shared == before


@pytest.mark.parametrize('entry, expected', [
    ({'segment_id': 'seg-1'}, [{'formula': 'x^2'}]),
    ({'segment_id': 'seg-1', 'formulas': []}, []),
    ({'segment_id': 'seg-1', 'formulas': ['y']}, [{'formula': 'y'}]),
])
def test_worker_formulas_follow_the_entry_before_using_the_segment_default(entry, expected):
    shared = {'storyboard_outline': [entry], 'formula_catalog': [{'formula': 'x^2'}, {'formula': 'y'}]}
    assert build_worker_context(_demo_plan().segments[0], shared)['formula_catalog'] == expected


def test_worker_without_a_storyboard_entry_keeps_the_segment_formula_default():
    shared = {'storyboard_outline': [{'segment_id': 'other'}],
        'formula_catalog': [{'formula': 'x^2'}, {'formula': 'y'}]}
    local = build_worker_context(_demo_plan().segments[0], shared)
    assert local['storyboard_outline'] == []
    assert local['formula_catalog'] == [{'formula': 'x^2'}]
    assert local['swiss_shots'] == []
    assert local['planner_brief'] == {'segment_priorities': []}


def _demo_plan(root: Path | None = None):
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
    if root is not None:
        layout = build_runtime_layout("demo", root=root)
        plan.runtime_layout = RuntimeLayout(
            project_context_dir=layout.project_context_dir,
            session_context_root=layout.session_context_root,
            output_dir=layout.output_dir,
            bootstrap_report=layout.bootstrap_report,
            doctor_report=layout.doctor_report,
        )
    return plan


def test_context_packet_for_read_only_role_has_no_write_targets() -> None:
    packet = build_context_packet(
        plan=_demo_plan(),
        role_id="planner",
        stage=PipelineStage.PLAN,
    )

    assert packet["mode"] == "read_only"
    assert packet["write_targets"] == []
    assert packet["stage_allowed"] is True


def test_context_packet_for_verify_role_contains_review_constraints() -> None:
    packet = build_context_packet(
        plan=_demo_plan(),
        role_id="reviewer",
        stage=PipelineStage.REVIEW,
    )

    assert packet["mode"] == "verify_only"
    assert packet["write_targets"] == []
    constraints = packet["constraints"]
    assert isinstance(constraints, list)
    assert len(constraints) >= 4


def test_human_reviewer_has_review_report_write_target() -> None:
    packet = build_context_packet(
        plan=_demo_plan(),
        role_id="human_reviewer",
        stage=PipelineStage.REVIEW,
    )
    assert packet["mode"] == "verify_only"
    assert "demo.review.report" in packet["write_targets"]


def test_prompt_sections_are_cacheable() -> None:
    packet = build_context_packet(
        plan=_demo_plan(),
        role_id="coordinator",
        stage=PipelineStage.PLAN,
    )
    sections = build_default_prompt_sections(packet)
    cache = PromptSectionCache()

    first = cache.resolve(sections)
    second = cache.resolve(sections)

    assert first == second


def test_shared_cache_never_reuses_another_roles_identity_or_permissions():
    plan = _demo_plan()
    cache = PromptSectionCache()
    planner = build_context_packet(plan, 'planner', PipelineStage.PLAN)
    coordinator = build_context_packet(plan, 'coordinator', PipelineStage.PLAN)
    cache.resolve(build_default_prompt_sections(planner))
    rendered = '\n'.join(cache.resolve(build_default_prompt_sections(coordinator)))
    assert '角色：coordinator（structured_write）' in rendered
    assert '角色：planner' not in rendered
    assert 'demo.narration.script' in rendered
    assert '只读角色，无写入目标' not in rendered


def test_context_packet_respects_consumer_roles() -> None:
    packet = build_context_packet(
        plan=_demo_plan(),
        role_id="planner",
        stage=PipelineStage.PLAN,
    )
    keys = {item["key"] for item in packet["context_specs"]}
    assert "demo.review.report" not in keys


def test_disallowed_stage_raises_by_default() -> None:
    try:
        build_context_packet(
            plan=_demo_plan(),
            role_id="planner",
            stage=PipelineStage.DISPATCH,
        )
    except PermissionError as exc:
        assert "stage_not_allowed" in str(exc)
    else:
        raise AssertionError("expected PermissionError for disallowed stage")


def test_human_return_feedback_injected_for_target_role(tmp_path: Path) -> None:
    plan = _demo_plan(tmp_path)
    session_dir = Path(plan.runtime_layout.session_context_root) / "manual-session"
    return_dir = session_dir / "review-returns"
    return_dir.mkdir(parents=True, exist_ok=True)
    (return_dir / "latest.json").write_text(
        json.dumps(
            {
                "decision": "return",
                "reason": "needs revision",
                "must_fix": "fix formulas",
                "target_roles": ["coordinator"],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    coordinator_packet = build_context_packet(
        plan=plan,
        role_id="coordinator",
        stage=PipelineStage.PLAN,
        session_id="manual-session",
        allow_disallowed_stage=True,
    )
    assert coordinator_packet["human_feedback"] is not None

    planner_packet = build_context_packet(
        plan=plan,
        role_id="planner",
        stage=PipelineStage.PLAN,
        session_id="manual-session",
    )
    assert planner_packet["human_feedback"] is None


def test_batch_return_feedback_only_injects_this_workers_shot(tmp_path,monkeypatch):
    plan=_demo_plan(tmp_path)
    plan.production_context={}
    feedback={'target_roles':['html_worker'],'shot_targets':['s1','s2'],'reason':'整体反馈',
              'repairs':[{'shot_id':'s1','reason':'修复标题'}, {'shot_id':'s2','reason':'修复连线'}]}
    monkeypatch.setattr('manimind.production_control.active_feedback',lambda _: [feedback])
    monkeypatch.setattr('manimind.execution_control.current_task',lambda:
        {'identity':{'task_id':'render.s2.html','target':'s2'}})
    packet=build_context_packet(plan=plan,role_id='html_worker',stage=PipelineStage.DISPATCH,session_id='repair')
    assert packet['human_feedback']['reason']=='修复连线'
    assert packet['human_feedback']['repairs']==[feedback['repairs'][1]]
