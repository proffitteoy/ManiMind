"""历史执行入口兼容导出；正式业务由 role_executor、ingest 与 stages 持有。"""
from __future__ import annotations

from pathlib import Path

from .contract_store import (default_storyboard_outline as _default_storyboard_outline,
                             normalize_role_output as _normalize_role_output,
                             normalize_segment_priorities as _normalize_segment_priorities,
                             normalize_storyboard_outline as _normalize_storyboard_outline)
from .ingest import run_ingest_stage
from .production_control import advance as run_to_review
from .role_executor import call_json_role as _call_json_role
from .stages.plan import (reaudit_preserved_script, replan_approved_visuals,
                          resume_prepared_audio, run_script_stage)

__all__ = [
    '_default_storyboard_outline', '_normalize_role_output', '_normalize_segment_priorities',
    '_normalize_storyboard_outline', 'run_ingest_stage', 'run_to_review', '_call_json_role',
    'reaudit_preserved_script', 'replan_approved_visuals', 'resume_prepared_audio', 'run_script_stage',
    '_get_audio_duration',
]


# Historical duration fallback for import compatibility only. Production audio
# acceptance reads the complete WAV and validated timing in stages/audio.py.
def _get_audio_duration(audio_path: Path) -> float:
    """获取音频时长；WAV 读取实际采样数，其他格式优先使用 ffprobe。"""
    if not audio_path.exists():
        return 20.0
    import wave

    try:
        with wave.open(str(audio_path), "rb") as audio:
            return audio.getnframes() / audio.getframerate()
    except (wave.Error, EOFError):
        pass
    try:
        import subprocess

        result = subprocess.run(
            [
                "ffprobe", "-v", "quiet", "-show_entries",
                "format=duration", "-of", "csv=p=0", str(audio_path),
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if result.returncode == 0 and result.stdout.strip():
            return float(result.stdout.strip())
    except (FileNotFoundError, subprocess.TimeoutExpired, ValueError):
        pass
    # WAV 降级估算：文件大小 / (采样率 * 位深 * 声道 / 8)
    # 假设 16kHz 16bit mono = 32000 bytes/sec
    size = audio_path.stat().st_size
    return max(1.0, size / 32000.0)
