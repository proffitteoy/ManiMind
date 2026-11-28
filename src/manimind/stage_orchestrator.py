"""Compatibility CLI runners forwarding to the current production Graph."""
from __future__ import annotations

def run_all(*, plan, session_id: str, source_manifest: str) -> dict:
    from .production_control import advance
    return advance(plan, session_id, source_manifest)


def rerun(*, plan, session_id: str, source_manifest: str, runner_name: str,
          segment_id: str | None = None, shot_id: str | None = None,
          script_only: bool = False, script_draft: str | None = None,
          use_prepared_script: bool = False, replan_visuals: bool = False) -> dict:
    from .production_control import status, project_lock, command
    with project_lock(plan):
        state = status(plan)
        if state['status'] in {'waiting_for_human','complete'}:
            return state
        # The project lock excludes a live writer; stale running state resumes
        # with the same ledger and still cannot replay an unknown request.
        if runner_name=='plan':
            action='storyboard' if replan_visuals else 'audio' if use_prepared_script else 'script'
            if state['action']!=action:return state
        elif runner_name in {'dispatch','html_worker','manim_worker','svg_worker'}:
            if state['action'] not in {'repair','batch','samples'}:return state
            from .production_assets import resolve_shots
            from .production_control import _read
            independent=bool(_read(plan,'storyboard.master').get('shots'))
            if independent:
                requested=resolve_shots(plan,segment_id,shot_id) if segment_id or shot_id else []
                if not set(requested).issubset(state.get('targets',[])):
                    raise ValueError('rerun_target_not_in_authorized_work')
            else:
                if segment_id and segment_id not in state.get('targets',[]):
                    raise ValueError('rerun_target_not_in_authorized_work')
                if shot_id and shot_id!=state.get('shot_id'):
                    raise ValueError('rerun_shot_not_in_authorized_work')
        elif runner_name=='review':
            if state['action']!='final':return state
        else:
            raise ValueError('unknown_runner:'+runner_name)
    return command(plan,action='continue',checkpoint_id=state['checkpoint_id'],
        target_version=state['target_version'],session_id=session_id,source_manifest=source_manifest,
        **({'script_draft':script_draft} if runner_name=='plan' and script_draft else {}))
