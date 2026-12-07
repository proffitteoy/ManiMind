"""Independent scheduling examples and failure denominators for offline replay."""
from pathlib import Path
import runpy

import pytest


replay = runpy.run_path(str(Path(__file__).parents[1]/'scripts/benchmark-production.py'))['replay']


def jobs(durations):
    return [{'id':str(i),'operations':[{'pool':'model','seconds':seconds}],
             'historical_submitted':True} for i,seconds in enumerate(durations)]


def test_same_three_slots_remove_only_batch_and_commit_barriers():
    work = jobs([12,2,2,2,2,2,2,2,2])
    batch = replay(work,wip=3,admission=3,batch=True)
    rolling = replay(work,wip=3,admission=3)
    assert batch['replay_seconds']==16
    assert rolling['replay_seconds']==12
    assert batch['first_commit_seconds']==12 and rolling['first_commit_seconds']==2
    assert rolling['peak']['model']==batch['peak']['model']==3
    assert set(rolling['commit_delay_seconds'].values())=={0}


def test_wip_does_not_raise_admission_and_missing_or_failed_shots_remain():
    work = jobs([1]*40)
    work[0]['operations'][0]['seconds'] = None
    work[1]['historical_submitted'] = False
    result = replay(work,wip=8,admission=3)
    assert result['peak']['model']==3
    assert result['completed_operation_chains']==39
    assert result['historical_submitted_shots']==38
    assert result['unobserved_shots']==['0']
    assert result['invoice'] is result['new_quality_score'] is None
    with pytest.raises(ValueError,match='capacity'):
        replay(work,wip=0,admission=3)
