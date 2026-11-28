"""Plan runner（planner + coordinator）。"""

from __future__ import annotations

import json
from pathlib import Path

from ..failure import classify_failure
from ..models import PipelineStage
from ..task_board import complete_task
from . import StageInput, StageOutput
from . import audio as audio_stage


class PlanRunner:
    name = "plan"
    stage = PipelineStage.PLAN
    task_ids = ("plan.research_brief", "plan.storyboard")

    def run(self, stage_input: StageInput) -> StageOutput:
        from .. import executor as _executor

        try:
            if stage_input.replan_visuals:
                data = _executor.replan_approved_visuals(plan=stage_input.plan, session_id=stage_input.session_id,
                    cfg=stage_input.cfg, prompt_cache=stage_input.prompt_cache)
                if not stage_input.script_only:
                    data = _executor.resume_prepared_audio(plan=stage_input.plan, session_id=stage_input.session_id,
                                                          cfg=stage_input.cfg)
                return StageOutput(stage=self.stage, success=True, data=data)
            if stage_input.use_prepared_script:
                if stage_input.script_draft or stage_input.script_only:
                    raise ValueError('prepared_script_requires_audio_without_draft')
                data = _executor.resume_prepared_audio(plan=stage_input.plan, session_id=stage_input.session_id,
                                                      cfg=stage_input.cfg)
                return StageOutput(stage=self.stage, success=True, data=data)
            prepared = _executor.run_script_stage(
                plan=stage_input.plan,
                session_id=stage_input.session_id,
                cfg=stage_input.cfg,
                prompt_cache=stage_input.prompt_cache,
                script_draft=stage_input.script_draft,
            )
            if stage_input.script_only:
                data = {key: prepared[key] for key in (
                    "script_prepared", "audio_pending", "script_sha256", "narrative_contract")}
                return StageOutput(stage=self.stage, success=True, data=data)
            plan = stage_input.plan
            session_id = stage_input.session_id
            cfg = stage_input.cfg
            planner_brief = prepared["planner_brief"]
            storyboard_outline = prepared["storyboard_outline"]
            handoff_notes = prepared["handoff_notes"]
            timing_manifest = audio_stage.synthesize_and_build_timing(
                plan=plan,
                session_id=session_id,
                storyboard_outline=storyboard_outline,
                handoff_notes=handoff_notes,
                cfg=cfg,
            )
            timing_manifest["script_sha256"] = prepared["script_sha256"]
            timing_path = Path(plan.runtime_layout.project_context_dir) / "timing_manifest.json"
            timing_path.write_text(json.dumps(timing_manifest, ensure_ascii=False, indent=2), encoding="utf-8")
            if timing_manifest:
                for seg_id, seg_timing in timing_manifest.get("segments", {}).items():
                    if seg_id in handoff_notes:
                        handoff_notes[seg_id]["duration_seconds"] = seg_timing["duration_seconds"]
            complete_task(plan, session_id, "plan.storyboard", "coordinator")
            data = {
                "planner_brief": planner_brief,
                "storyboard_outline": storyboard_outline,
                "handoff_notes": handoff_notes,
            }
            return StageOutput(stage=self.stage, success=True, data=data)
        except Exception as exc:  # pragma: no cover - defensive fallback
            return StageOutput(
                stage=self.stage,
                success=False,
                error=classify_failure(exc),
                detail=str(exc),
            )

