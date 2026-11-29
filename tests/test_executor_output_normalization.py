from __future__ import annotations

from types import SimpleNamespace
import pytest

from manimind.ingest import document_payloads
from manimind.contract_store import normalize_role_output as _normalize_role_output
from manimind.models import SegmentModality, SegmentSpec


class _PlanStub:
    def __init__(self) -> None:
        self.segments = [
            SegmentSpec(
                id="seg-1",
                title="segment-1",
                goal="goal-1",
                narration="narration-1",
                modality=SegmentModality.HYBRID,
                estimated_seconds=20,
            ),
            SegmentSpec(
                id="seg-2",
                title="segment-2",
                goal="goal-2",
                narration="narration-2",
                modality=SegmentModality.MANIM,
                estimated_seconds=35,
            ),
        ]


def _build_plan_stub() -> _PlanStub:
    return _PlanStub()


def test_source_payload_includes_methods_and_marks_long_document_truncation() -> None:
    methods = "introduction " * 400 + "METHODS: tau=mT/d"
    docs = [SimpleNamespace(path="paper.txt", kind="paper", text=methods),
            SimpleNamespace(path="long.txt", kind="note", text="x" * 200001)]

    short, long = document_payloads(docs)

    assert "METHODS: tau=mT/d" in short["excerpt"]
    assert short["excerpt_truncated"] is False
    assert long["source_chars"] == 200001
    assert len(long["excerpt"]) == 200000
    assert long["excerpt_truncated"] is True


def test_normalize_explorer_output_ensures_required_arrays() -> None:
    plan = _build_plan_stub()
    payload = {
        "document_findings": {"path": "a.md"},
        "formula_candidates": None,
        "glossary_candidates": "term",
        "story_beats": ["beat"],
        "risk_flags": "risk",
        "source_highlights": {"quote": "x"},
    }

    normalized = _normalize_role_output("explorer", payload, plan)

    assert normalized["document_findings"] == [{"path": "a.md"}]
    assert normalized["formula_candidates"] == []
    assert normalized["glossary_candidates"] == ["term"]
    assert normalized["story_beats"] == ["beat"]
    assert normalized["risk_flags"] == ["risk"]
    assert normalized["source_highlights"] == [{"quote": "x"}]


def test_normalize_lead_output_converts_summary_and_lists() -> None:
    plan = _build_plan_stub()
    payload = {
        "research_summary": {"summary": "core-summary"},
        "glossary_terms": [" term-a ", "", 1],
        "formula_catalog": ["f(x)", {"formula": "g(x)", "explanation": "e", "usage": "u"}],
        "style_guide": [" fast ", None],
    }

    normalized = _normalize_role_output("lead", payload, plan)

    assert normalized["research_summary"] == "core-summary"
    assert normalized["glossary_terms"] == ["term-a"]
    assert normalized["formula_catalog"] == [
        {"formula": "f(x)", "explanation": "", "usage": ""},
        {"formula": "g(x)", "explanation": "e", "usage": "u"},
    ]
    assert normalized["style_guide"] == ["fast"]


def test_normalize_planner_output_fills_segment_priority_required_fields() -> None:
    plan = _build_plan_stub()
    payload = {
        "segment_priorities": [
            {"objective": "ignored-without-segment-id"},
            {
                "segment_id": "seg-1",
                "primary_worker_path": "html",
                "estimated_seconds": "25",
                "prerequisites": ["pre", 1],
            },
        ],
        "must_checks": [" math-check ", "", 1],
        "risk_flags": "risk-as-string",
        "visual_briefs": {"segment_id": "seg-1", "brief": "demo"},
        "narrative_arc": ["opening", None],
    }

    normalized = _normalize_role_output("planner", payload, plan)
    priorities = normalized["segment_priorities"]

    assert len(priorities) == 2
    assert priorities[0]["segment_id"] == "seg-1"
    assert priorities[0]["objective"] == "goal-1"
    assert priorities[0]["primary_worker_path"] == "html"
    assert priorities[0]["estimated_seconds"] == 25
    assert priorities[0]["semantic_type"] == ""
    assert priorities[0]["cognitive_goal"] == ""
    assert priorities[0]["why_this_worker"] == ""
    assert priorities[0]["density_level"] == "medium"
    assert priorities[0]["prerequisites"] == ["pre"]

    assert priorities[1]["segment_id"] == "seg-2"
    assert priorities[1]["objective"] == "goal-2"
    assert priorities[1]["primary_worker_path"] == "manim"
    assert priorities[1]["estimated_seconds"] == 35

    assert normalized["must_checks"] == ["math-check"]
    assert normalized["risk_flags"] == []
    assert normalized["visual_briefs"] == [{"segment_id": "seg-1", "brief": "demo"}]
    assert normalized["narrative_arc"] == ["opening"]


def test_normalize_coordinator_output_guards_object_fields() -> None:
    plan = _build_plan_stub()
    payload = {
        "script_outline": [
            {
                "segment_id": "seg-1",
                "estimated_seconds": "30",
                "formulas": [" x+y "],
                "html_motion_notes": [" move "],
                "scene_beats": ["b1", 1],
                "worker_instructions": {"html": " html ", "manim": None},
            }
        ],
        "storyboard_master": ["invalid"],
        "handoff_notes": "invalid",
        "quality_self_check": "invalid",
    }

    normalized = _normalize_role_output("coordinator", payload, plan)
    outline = normalized["script_outline"]

    assert len(outline) == 2
    assert outline[0]["segment_id"] == "seg-1"
    assert outline[0]["estimated_seconds"] == 30
    assert outline[0]["formulas"] == ["x+y"]
    assert outline[0]["html_motion_notes"] == ["move"]
    assert outline[0]["scene_beats"] == ["b1"]
    assert outline[0]["worker_instructions"] == {"html": "html", "manim": "", "svg": ""}
    assert normalized["storyboard_master"] == {}
    assert normalized["handoff_notes"] == {}
    assert normalized["quality_self_check"] == {}


def test_coordinator_preserves_narration_alias_and_continuity_fields():
    plan = _build_plan_stub()
    beat = {'start_fraction': 0, 'end_fraction': 1, 'action': '点连成线', 'on_screen_text': ['点云']}
    payload = {'script_outline': [{'segment_id': 'seg-1', 'narration_text': '这些点组成点云。',
        'purpose': '构造点云', 'input_state': '采样', 'output_state': '点云',
        'bridge_to_next': '比较连接关系', 'visual_beats': [beat]}]}
    row = _normalize_role_output('coordinator', payload, plan)['script_outline'][0]
    assert row['narration'] == '这些点组成点云。'
    assert row['bridge_to_next'] == '比较连接关系'
    assert row['input_state'] == '采样' and row['output_state'] == '点云'
    assert row['visual_beats'] == [beat]


def test_rich_storyboard_envelope_uses_actual_prose_without_manifest_fallback():
    plan = _build_plan_stub()
    rows = [{'segment_id':'seg-1', 'narration':'第一段。'}, {'segment_id':'seg-2', 'narration':'第二段。'}]
    payload = {'script_outline':{'full_narration':'第一段。\n第二段。', 'segments':[]},
               'storyboard_master':{'segments':rows}}
    result = _normalize_role_output('coordinator', payload, plan)
    assert [r['narration'] for r in result['script_outline']] == ['第一段。','第二段。']
    payload['script_outline']['full_narration'] = '另一篇不一致的旁白。'
    with pytest.raises(ValueError, match='coordinator_conflicting_narrations'):
        _normalize_role_output('coordinator', payload, plan)


def test_json_root_scene_array_preserves_all_scenes_instead_of_first_object():
    import json
    from manimind.llm_client import _extract_json_from_text
    rows = [{'segment_id':'one', 'narration':'第一段。'}, {'segment_id':'two', 'narration':'第二段。'}]
    assert _extract_json_from_text(json.dumps(rows))['script_outline'] == rows
    assert _extract_json_from_text('```json\n'+json.dumps(rows)+'\n```')['script_outline'] == rows


def test_normalize_reviewer_output_sets_defaults_and_arrays() -> None:
    plan = _build_plan_stub()
    payload = {
        "summary": {"text": "review-summary"},
        "decision": "",
        "risk_notes": [" risk ", 1],
        "must_check": "not-array",
        "evidence_checks": {"name": "check-1", "status": "ok"},
        "script_quality": "invalid",
        "return_recommendation_if_needed": ["invalid"],
    }

    normalized = _normalize_role_output("reviewer", payload, plan)

    assert normalized["summary"] == "review-summary"
    assert normalized["decision"] == "pending_human_confirmation"
    assert normalized["risk_notes"] == ["risk"]
    assert normalized["must_check"] == []
    assert normalized["evidence_checks"] == [{"name": "check-1", "status": "ok"}]
    assert normalized["script_quality"] == {}
    assert normalized["return_recommendation_if_needed"] == {}
