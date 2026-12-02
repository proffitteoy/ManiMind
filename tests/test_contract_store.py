"""Schema contract 基础测试。"""

from copy import deepcopy
import pytest

from manimind.contract_store import planner_segment_priority_fields, validate_role_output


def test_planner_segment_priority_fields_include_enhanced_keys() -> None:
    fields = set(planner_segment_priority_fields())
    assert "semantic_type" in fields
    assert "cognitive_goal" in fields
    assert "why_this_worker" in fields
    assert "density_level" in fields
    assert "prerequisites" in fields


def test_validate_role_output_returns_error_for_missing_required_field() -> None:
    error = validate_role_output(
        "planner",
        {
            "segment_priorities": [],
            "must_checks": [],
            "risk_flags": [],
            "visual_briefs": [],
            # 缺 narrative_arc
        },
    )
    assert isinstance(error, str)
    assert "missing_required" in error
def test_normalize_script_outline_preserves_structured_math_spec(tmp_path):
    from manimind.contract_store import normalize_storyboard_outline
    from test_worker_adapters import _plan
    plan=_plan(tmp_path)
    spec={'version':1,'objects':[{'id':'curve'}]}
    result=normalize_storyboard_outline(plan,[{'segment_id':'seg-1','narration':'original',
        'worker_instructions':{'manim':'compute','math_spec':spec,'visual_elements':[{'id':'point'}]}}])
    assert result[0]['worker_instructions']['math_spec']==spec
    assert result[0]['worker_instructions']['visual_elements']==[{'id':'point'}]


@pytest.mark.parametrize('fault', ['missing','empty_objects','bad_ref','duplicate','non_finite','bad_tolerance','exact_error'])
def test_math_spec_rejects_missing_or_unusable_construction_checks(fault):
    from manimind.contract_store import validate_math_spec
    from production_fixtures import math_spec
    spec=math_spec()
    if fault=='missing':spec=None
    elif fault=='empty_objects':spec['objects']=[]
    elif fault=='bad_ref':spec['checks'][0]['object_id']='unknown'
    elif fault=='duplicate':spec['checks'].append(dict(spec['checks'][0]))
    elif fault=='non_finite':spec['checks'][0]['expected']=float('nan')
    elif fault=='bad_tolerance':spec['checks'][0]['tolerance']=-1
    elif fault=='exact_error':spec['approximation']['error_bound']=.1
    with pytest.raises(ValueError,match='shot_math_spec_invalid:precise-shot:'):
        validate_math_spec({'shot_id':'precise-shot','worker_instructions':{'math_spec':spec}})


def test_math_spec_accepts_precise_construction_and_reports_no_mathematical_certification():
    from manimind.contract_store import validate_math_spec
    from production_fixtures import math_spec
    shot={'shot_id':'precise-shot','worker_instructions':{'math_spec':math_spec()}}
    before=deepcopy(shot)
    assert validate_math_spec(shot) is None
    assert shot==before


@pytest.mark.parametrize('fault',['missing','empty','blank_meaning','foreign_quote','duplicate','unknown_object'])
def test_visual_elements_reject_untraceable_components(fault):
    from manimind.contract_store import validate_visual_elements
    from production_fixtures import math_spec, visual_elements
    elements=visual_elements('approved words')
    if fault=='missing':elements=None
    elif fault=='empty':elements=[]
    elif fault=='blank_meaning':elements[0]['represents']=' '
    elif fault=='foreign_quote':elements[0]['narration_quote']='another shot'
    elif fault=='duplicate':elements.append(dict(elements[0]))
    elif fault=='unknown_object':elements[0]['math_object_id']='not-in-the-construction'
    with pytest.raises(ValueError,match='shot_visual_elements_invalid:component-shot:'):
        validate_visual_elements({'shot_id':'component-shot','renderer':'manim','narration':'approved words',
            'worker_instructions':{'math_spec':math_spec(),'visual_elements':elements}})


def test_visual_elements_preserve_the_traceable_plan():
    from manimind.contract_store import validate_visual_elements
    from production_fixtures import visual_elements
    shot={'shot_id':'component-shot','renderer':'html','narration':'approved words',
          'worker_instructions':{'visual_elements':visual_elements('approved words')}}
    before=deepcopy(shot)
    assert validate_visual_elements(shot) is None and shot==before
