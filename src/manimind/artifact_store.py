"""产物键与落盘路径映射工具。"""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any
from uuid import uuid4

from .bootstrap import sanitize_identifier
from .models import PipelineStage, ProjectPlan
from .ownership import ensure_role_can_write_key


def write_json(path: Path, payload: dict[str, Any]) -> None:
    """Replace a JSON document only after its complete bytes are flushed."""
    path.parent.mkdir(parents=True, exist_ok=True)
    content = json.dumps(payload, ensure_ascii=False, indent=2)
    tmp_path = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    with tmp_path.open("w", encoding="utf-8") as handle:
        handle.write(content)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp_path, path)


def _safe_key_name(key: str) -> str:
    return re.sub(r"[^0-9A-Za-z_.-]+", "-", key).strip("-")


def output_path_for_key(plan: ProjectPlan, session_id: str, key: str) -> Path:
    """根据输出键推导实际文件路径。"""
    safe_key = _safe_key_name(key)
    output_dir = Path(plan.runtime_layout.output_dir)
    project_dir = Path(plan.runtime_layout.project_context_dir)

    if ".session." in key:
        session_dir = Path(plan.runtime_layout.session_context_root) / sanitize_identifier(session_id)
        return session_dir / "artifacts" / f"{safe_key}.json"
    if key.endswith(".approved") or key.endswith(".asset.manifest"):
        return output_dir / "artifacts" / f"{safe_key}.json"
    return project_dir / "artifacts" / f"{safe_key}.json"


def write_output_key(
    plan: ProjectPlan,
    session_id: str,
    key: str,
    payload: dict[str, Any],
) -> Path:
    """按键写入结构化产物文件。"""
    target = output_path_for_key(plan, session_id, key)
    write_json(target, payload)
    return target


def write_role_output(
    *,
    plan: ProjectPlan,
    session_id: str,
    role_id: str,
    key: str,
    payload: dict[str, Any],
) -> Path:
    ensure_role_can_write_key(plan, role_id, key)
    return write_output_key(
        plan=plan,
        session_id=session_id,
        key=key,
        payload=payload,
    )


def read_output_payload(
    plan: ProjectPlan,
    session_id: str,
    key: str,
) -> dict[str, Any] | None:
    path = output_path_for_key(plan, session_id, key)
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    return payload


def require_output_payload(
    plan: ProjectPlan,
    session_id: str,
    key: str,
) -> dict[str, Any]:
    payload = read_output_payload(plan, session_id, key)
    if payload is None:
        raise RuntimeError(f"missing_required_outputs:{key}")
    return payload


def read_project_output(plan: ProjectPlan, name: str) -> dict:
    path = output_path_for_key(plan, 'unused', f'{plan.project_id}.{name}')
    return json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}


def write_project_output(plan: ProjectPlan, name: str, payload: dict) -> None:
    write_output_key(plan, 'unused', f'{plan.project_id}.{name}', payload)


def has_output_key(plan: ProjectPlan, session_id: str, key: str) -> bool:
    """检查产物键对应文件是否存在。"""
    return output_path_for_key(plan, session_id, key).exists()


def review_input_bindings(plan: ProjectPlan, session_id: str) -> dict[str, Any]:
    """绑定本次审核的计划、输入、结构化产物和媒体字节；缺失证据即失败。"""
    evidence_path = output_path_for_key(plan, session_id, f"{plan.project_id}.review.evidence")
    script_path = output_path_for_key(plan, session_id, f"{plan.project_id}.narration.script")
    evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
    script = json.loads(script_path.read_text(encoding="utf-8"))
    board_path=output_path_for_key(plan,session_id,f'{plan.project_id}.storyboard.master')
    board=json.loads(board_path.read_text(encoding='utf-8')) if board_path.is_file() else {}
    entries = evidence.get("render_evidence", [])
    if not isinstance(entries, list) or any(not isinstance(item, dict) for item in entries):
        raise ValueError("review_evidence_invalid")
    by_task = {item.get("task_id"): item for item in entries}
    dispatch = [task for task in plan.execution_tasks if task.stage == PipelineStage.DISPATCH]
    if len(by_task) != len(entries) or set(by_task) != {task.id for task in dispatch}:
        raise ValueError("review_evidence_coverage_mismatch")
    routes = {
        item["segment_id"]: item.get("primary_worker_path")
        for item in (board if board.get('shots') else script).get("planner_brief", {}).get("segment_priorities", [])
        if isinstance(item, dict) and isinstance(item.get("segment_id"), str)
    }
    files = {evidence_path, script_path, *(Path(p) for p in plan.source_bundle.source_paths())}
    if board_path.is_file():files.add(board_path)
    from .caption_track import current_caption_track
    captions = current_caption_track(plan)
    if captions:
        files.add(Path(plan.runtime_layout.output_dir)/'subtitles/caption-track.json')
        files.update(Path(p) for p in captions['files'])
        files.add(Path(__file__).with_name('caption_track.py'))
    from .production_quality import policy_files
    files.update(policy_files())
    timing = Path(plan.runtime_layout.project_context_dir) / "timing_manifest.json"
    if timing.exists():
        files.add(timing)
        timing_payload = json.loads(timing.read_text(encoding="utf-8"))
        for item in timing_payload.get("segments", {}).values():
            audio = item.get("audio_path") if isinstance(item, dict) else None
            if isinstance(audio, str) and Path(audio).is_file():
                files.add(Path(audio))
                receipt = Path(audio).with_suffix(".receipt.json")
                if receipt.is_file():
                    files.add(receipt)
    for task in plan.execution_tasks:
        if task.stage in {PipelineStage.REVIEW, PipelineStage.POST_PRODUCE,
                          PipelineStage.PACKAGE, PipelineStage.DONE, PipelineStage.BLOCKED}:
            continue
        entry = by_task.get(task.id)
        if entry is not None:
            segment_id = task.id.removeprefix("render.").rsplit(".", 1)[0]
            route = routes.get(segment_id)
            skipped = route in {"html", "manim", "svg"} and task.owner_role != f"{route}_worker"
            decision = entry.get("metadata", {}).get("dispatch_decision")
            if skipped:
                if decision != "skipped_by_plan":
                    raise ValueError(f"review_skip_mismatch:{task.id}")
                continue
            if decision in {"skipped_by_plan", "failed"} or not entry.get("artifact_files"):
                raise ValueError(f"review_render_evidence_missing:{task.id}")
            files.update(Path(path) for path in entry["artifact_files"])
        for key in task.required_outputs:
            path = output_path_for_key(plan, session_id, key)
            # 会话交接可跨轮失效，不把它提升为项目长期事实。
            if ".session." in key and not path.exists():
                continue
            files.add(path)
            if key.endswith(".approved"):
                record = json.loads(path.read_text(encoding="utf-8"))
                if record.get("artifact_files") != entry.get("artifact_files"):
                    raise ValueError(f"review_render_record_mismatch:{task.id}")
    definition = {"project_id": plan.project_id, "title": plan.title,
                  "source_bundle": plan.source_bundle.to_dict(),
                  "segments": [segment.to_dict() for segment in plan.segments],
                  "checkpoints": [item.to_dict() for item in plan.review_checkpoints]}
    hashes = {}
    for path in sorted(files, key=lambda item: str(item.resolve())):
        if not path.is_file() or path.stat().st_size == 0:
            raise ValueError(f"review_input_missing:{path}")
        with path.open("rb") as handle:
            hashes[str(path.resolve())] = hashlib.file_digest(handle, "sha256").hexdigest()
    return {"plan_sha256": hashlib.sha256(json.dumps(definition, sort_keys=True,
            ensure_ascii=False).encode("utf-8")).hexdigest(), "files": hashes}
