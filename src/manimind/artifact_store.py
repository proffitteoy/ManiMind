"""产物键与落盘路径映射工具。"""

from __future__ import annotations

import hashlib
import json
import math
import os
import time
import re
from pathlib import Path
from typing import Any
from uuid import uuid4

from .bootstrap import sanitize_identifier
from .contract_store import coerce_formula_catalog, coerce_str_list
from .models import ContextScope, PipelineStage, ProjectPlan
from .ownership import ensure_role_can_write_key


def write_json(path: Path, payload: Any) -> None:
    """Replace a JSON document only after its complete bytes are flushed."""
    path.parent.mkdir(parents=True, exist_ok=True)
    content = json.dumps(payload, ensure_ascii=False, indent=2)
    tmp_path = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        with tmp_path.open("w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        # Windows readers/antivirus may briefly deny replacement of a complete
        # snapshot. Retry only that operation; never truncate the old document.
        delays=(0,.01,.025,.05,.1,.2,.4)
        for attempt,delay in enumerate(delays):
            if delay:
                time.sleep(delay)
            try:
                os.replace(tmp_path, path)
                break
            except OSError as exc:
                if getattr(exc,'winerror',None) not in {5,32,33} or attempt==len(delays)-1:
                    raise
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass


def _safe_key_name(key: str) -> str:
    return re.sub(r"[^0-9A-Za-z_.-]+", "-", key).strip("-")


def output_path_for_key(plan: ProjectPlan, session_id: str, key: str) -> Path:
    """根据输出键推导实际文件路径。"""
    safe_key = _safe_key_name(key)
    output_dir = Path(plan.runtime_layout.output_dir)
    project_dir = Path(plan.runtime_layout.project_context_dir)

    record = next((item for item in getattr(plan, 'contexts', ()) if item.key == key), None)
    short_term = record.scope == ContextScope.SHORT_TERM if record else ".session." in key
    if short_term:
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


def load_summarize_context(plan: ProjectPlan, session_id: str) -> dict[str, Any]:
    script=read_project_output(plan,'narration.script')
    human=bool(script.get('production_quality',{}).get('human_authority'))
    if human:
        from .production_quality import require_preproduction
        require_preproduction(script,plan)
    # User-authored text can enter without an AI research stage. Missing
    # optional context stays empty; it is never recorded as completed research.
    load=lambda key: (read_output_payload(plan,session_id,key) or {}) if human else require_output_payload(plan,session_id,key)
    summary_payload = load(f"{plan.project_id}.research.summary")
    glossary_payload = load(f"{plan.project_id}.glossary")
    formula_payload = load(f"{plan.project_id}.formula.catalog")
    style_payload = load(f"{plan.project_id}.style.guide")
    explorer_payload = read_output_payload(
        plan, session_id, f"{plan.project_id}.session.explorer.findings"
    ) or {}
    return {
        "research_summary": str(summary_payload.get("summary") or "").strip(),
        "production_brief": summary_payload.get('production_brief', []),
        "glossary_terms": coerce_str_list(glossary_payload.get("terms"), limit=12),
        "formula_catalog": coerce_formula_catalog(formula_payload.get("items")),
        "style_guide": coerce_str_list(style_payload.get("items"), limit=12),
        "source_highlights": coerce_str_list(summary_payload.get("source_highlights"), limit=12),
        "explorer_story_beats": coerce_str_list(explorer_payload.get("story_beats"), limit=12),
        "explorer_risk_flags": coerce_str_list(summary_payload.get("risk_flags"), limit=12),
    }


def load_plan_context(plan: ProjectPlan, session_id: str) -> dict[str, Any]:
    narration_payload = require_output_payload(
        plan, session_id, f"{plan.project_id}.narration.script"
    )
    storyboard_payload = require_output_payload(
        plan, session_id, f"{plan.project_id}.storyboard.master"
    )
    if storyboard_payload.get('shots'):
        from .production_assets import shot_view
        storyboard_payload['script_outline']=shot_view(plan,storyboard_payload['shots'],require_complete=True)
        if storyboard_payload.get('handoff_notes',{}).get('blocking_issues'):
            raise ValueError('storyboard_blocking_issues:'+json.dumps(storyboard_payload['handoff_notes']['blocking_issues'],ensure_ascii=False))
    handoff_payload = read_output_payload(
        plan, session_id, f"{plan.project_id}.session.handoff"
    ) or {}
    storyboard_outline = (storyboard_payload if storyboard_payload.get("shots") else narration_payload).get("script_outline")
    if not isinstance(storyboard_outline, list):
        storyboard_outline = []
    planner_brief = (storyboard_payload if storyboard_payload.get("shots") else narration_payload).get("planner_brief")
    if not isinstance(planner_brief, dict):
        planner_brief = {}
    handoff_notes = handoff_payload.get("handoff_notes")
    if not isinstance(handoff_notes, dict):
        handoff_notes = storyboard_payload.get("handoff_notes")
    if not isinstance(handoff_notes, dict):
        handoff_notes = {}
    storyboard_master = storyboard_payload.get("storyboard_master")
    if not isinstance(storyboard_master, dict):
        storyboard_master = {}
    timing_path = Path(plan.runtime_layout.project_context_dir) / "timing_manifest.json"
    from .audio_timeline import timeline_path
    sentence_path=timeline_path(plan)
    sentence_timing=json.loads(sentence_path.read_text(encoding='utf-8')) if sentence_path.exists() else {}
    if timing_path.exists():
        timing = json.loads(timing_path.read_text(encoding="utf-8"))
        measurements = ({} if storyboard_payload.get("shots") else timing.get("segments", {}))
        for entry in storyboard_outline:
            if not isinstance(entry, dict) or entry.get("segment_id") not in measurements:
                continue
            seg_id = entry["segment_id"]
            measured = measurements[seg_id]
            duration = measured.get("duration_seconds")
            if (isinstance(duration, bool) or not isinstance(duration, (int, float))
                    or not math.isfinite(duration) or duration <= 0):
                raise ValueError(f"invalid_audio_duration:{seg_id}")
            entry.update(duration_seconds=duration, estimated_seconds=math.ceil(duration),
                         audio_path=measured.get("audio_path"), timing_source="measured_audio")
            if seg_id in sentence_timing.get('segments',{}):
                span=sentence_timing['segments'][seg_id]
                entry['audio_timeline']={k:span[k] for k in ('audio_path','wav_sha256','sentences','bookmarks','duration_seconds')}
            note = handoff_notes.get(seg_id)
            if not isinstance(note, dict):
                note = {}
            handoff_notes[seg_id] = {**note, "duration_seconds": duration,
                                    "audio_path": measured.get("audio_path")}
        for priority in planner_brief.get("segment_priorities", []):
            if isinstance(priority, dict) and priority.get("segment_id") in measurements:
                duration = measurements[priority["segment_id"]]["duration_seconds"]
                priority.update(estimated_seconds=math.ceil(duration), duration_seconds=duration)
    return {
        "shots":storyboard_payload.get('shots',[]),
        "storyboard_outline": [item for item in storyboard_outline if isinstance(item, dict)],
        "planner_brief": planner_brief,
        "handoff_notes": handoff_notes,
        "storyboard_master": storyboard_master,
    }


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
    human=bool(script.get('production_quality',{}).get('human_authority'))
    if human:
        from .production_quality import require_preproduction
        require_preproduction(script,plan)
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
    transitions=output_path_for_key(plan,session_id,f'{plan.project_id}.visual.transitions')
    if transitions.is_file():
        files.update((transitions,Path(__file__).with_name('post_produce.py')))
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
            if human and task.stage in {PipelineStage.INGEST,PipelineStage.SUMMARIZE} and not path.exists():
                continue  # A direct human manuscript has no required AI research artifacts.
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
