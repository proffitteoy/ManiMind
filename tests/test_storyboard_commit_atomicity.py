"""A rejected streamed adoption must leave the previous storyboard intact."""
from pathlib import Path

import pytest

from test_streaming_audio import candidate_take, completed_candidate, host, plan


def test_changed_adoption_preserves_storyboard_routes_and_tasks(candidate_take):
    from manimind import role_executor
    from manimind.artifact_store import output_path_for_key, read_project_output
    from manimind.production_control import commit_storyboard, work_list
    from manimind.stages.storyboard import build_storyboard

    plan, *_ = candidate_take
    record = completed_candidate(candidate_take)
    plan.production_context.update(action='storyboard', active_work=work_list(plan, 'storyboard'))
    previous = read_project_output(plan, 'storyboard.master')
    master = build_storyboard(plan=plan, session_id='formal', cfg=object(),
        script=read_project_output(plan, 'narration.script'), previous=previous,
        call_role=role_executor.call_json_role)
    path = output_path_for_key(plan, 'formal', f'{plan.project_id}.storyboard.master')
    before = path.read_bytes() if path.is_file() else None
    segments = [segment.to_dict() for segment in plan.segments]
    tasks = [task.to_dict() for task in plan.execution_tasks]
    artifact = Path(next(iter(record['files'])))
    artifact.write_bytes(artifact.read_bytes() + b'changed before commit')
    with pytest.raises(ValueError, match='stream_adoption_evidence_changed'):
        commit_storyboard(plan, 'formal', master, previous, 'offline')
    assert (path.read_bytes() if path.is_file() else None) == before
    assert [segment.to_dict() for segment in plan.segments] == segments
    assert [task.to_dict() for task in plan.execution_tasks] == tasks
