"""正式交付阶段与历史 PackageRunner 适配。"""

from __future__ import annotations

import json
from pathlib import Path

from ..failure import classify_failure
from ..models import PipelineStage, ProjectPlan
from ..post_produce import finalize_delivery
from . import StageInput, StageOutput


def run_delivery_stage(plan: ProjectPlan, session_id: str) -> dict:
    """Graph 直接执行交付，不能再次进入公开命令适配器。"""
    from ..post_produce import _finalize_delivery
    timing = json.loads((Path(plan.runtime_layout.project_context_dir) / 'timing_manifest.json').read_text(encoding='utf-8'))
    return _finalize_delivery(plan, session_id, tts_provider=timing.get('tts_provider', 'powershell_sapi'))


class PackageRunner:
    """保留旧组件协议；正式生产由 Graph 调用 run_delivery_stage。"""

    name = "package"
    stage = PipelineStage.PACKAGE
    task_ids = ("package.delivery",)

    def run(self, stage_input: StageInput) -> StageOutput:
        try:
            data = finalize_delivery(
                plan=stage_input.plan,
                session_id=stage_input.session_id,
            )
            return StageOutput(stage=self.stage, success=True, data=data)
        except Exception as exc:  # pragma: no cover - defensive fallback
            return StageOutput(
                stage=self.stage,
                success=False,
                error=classify_failure(exc),
                detail=str(exc),
            )

