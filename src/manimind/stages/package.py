"""通过审核后的正式交付阶段。"""

from __future__ import annotations

import json
from pathlib import Path

from ..models import ProjectPlan


def run_delivery_stage(plan: ProjectPlan, session_id: str) -> dict:
    """Graph 直接执行交付，不能再次进入公开命令适配器。"""
    from ..post_produce import _finalize_delivery
    timing = json.loads((Path(plan.runtime_layout.project_context_dir) / 'timing_manifest.json').read_text(encoding='utf-8'))
    return _finalize_delivery(plan, session_id, tts_provider=timing.get('tts_provider', 'powershell_sapi'))
