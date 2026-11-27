import pytest

pytest.importorskip('fastapi')
from fastapi import HTTPException
from test_execution_control import plan
from test_production_control import write


def test_api_cannot_finalize_or_skip_checkpoints(plan,monkeypatch):
    from backend.api import execution
    monkeypatch.setattr(execution,'resolve_manifest_payload',lambda **_: {})
    monkeypatch.setattr(execution,'build_plan_from_manifest_payload',lambda _:plan)
    monkeypatch.setattr('manimind.executor.load_llm_runtime_config',lambda:pytest.fail('must not start models'))
    with pytest.raises(HTTPException) as error:
        execution.execute_finalize(execution.FinalizeRequest(manifest={}))
    assert error.value.status_code==409
    result=execution.execute_rerun(execution.RerunRequest(manifest={},runner_name='dispatch',segment_id='s1'))
    assert result['result']['action']=='facts'


def test_api_and_cli_core_share_the_same_approval_state(plan,monkeypatch):
    from backend.api import execution,reviews
    for module in (execution,reviews):
        monkeypatch.setattr(module,'resolve_manifest_payload',lambda **_: {})
        monkeypatch.setattr(module,'build_plan_from_manifest_payload',lambda _:plan)
    for key in ('research.summary','glossary','formula.catalog','style.guide'):
        write(plan,key,{'value':'candidate'})
    from test_executor_review_flow import _install_executor_stubs
    _install_executor_stubs(monkeypatch)
    result=execution.execute_run_to_review(execution.RunToReviewRequest(manifest={},session_id='api'))
    assert result['result']['checkpoint']=='script'
    from manimind.production_control import status
    current=status(plan)
    reply=reviews.submit_review_decision(reviews.ReviewDecisionRequest(manifest={},session_id='another-session',
        decision='approve',checkpoint='script',binding=current['binding']))
    assert reply['result']['action']=='audio' and status(plan)['status']=='ready'


def test_api_rework_preview_is_read_only_and_scoped_to_physical_shot(plan,monkeypatch):
    from backend.api import reviews
    from manimind.production_control import state_path
    monkeypatch.setattr(reviews,'resolve_manifest_payload',lambda **_: {})
    monkeypatch.setattr(reviews,'build_plan_from_manifest_payload',lambda _:plan)
    write(plan,'storyboard.master',{'swiss_shots':[{'segment_id':'s1','shot_id':'target-shot'}]})
    preview=reviews.preview_rework(reviews.ReviewDecisionRequest(manifest={},decision='return',
        checkpoint='final',segment_id='s1',shot_id='target-shot'))
    assert preview['work_list']['totals']['estimated_sends']==4 and preview['physical_shot']=='target-shot'
    assert preview['work_list']['totals']['max_sends'] is None
    assert not state_path(plan).exists()
