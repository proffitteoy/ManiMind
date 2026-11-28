"""API 层公共工具。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fastapi import HTTPException

from manimind.workflow import build_project_plan_from_manifest


def build_plan_from_manifest_payload(payload: dict[str, Any]):
    try:
        return build_project_plan_from_manifest(payload)
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=f"invalid_manifest: {exc}") from exc


def read_json_if_exists(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    payload = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(payload, dict):
        return payload
    raise HTTPException(status_code=500, detail=f"invalid_json_object: {path}")


def resolve_manifest_payload(
    manifest: dict[str, Any] | None = None,
    manifest_path: str | None = None,
) -> dict[str, Any]:
    if manifest is not None:
        return manifest
    if manifest_path is None:
        raise HTTPException(
            status_code=400,
            detail="missing_manifest: provide manifest or manifest_path",
        )
    path = Path(manifest_path)
    if not path.is_absolute():
        path = Path.cwd() / path
    if not path.exists():
        raise HTTPException(status_code=404, detail=f"manifest_not_found: {path}")
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="invalid_manifest_json_object")
    return payload


def plan_for_project(project_id: str):
    from manimind.bootstrap import build_runtime_layout,repo_root,sanitize_identifier
    if sanitize_identifier(project_id)!=project_id:
        raise HTTPException(status_code=400,detail='invalid_project_id')
    root=Path(build_runtime_layout(project_id).project_context_dir)
    snapshot=read_json_if_exists(root/'project-plan.json') or {}
    payload=snapshot.get('plan')
    if payload is None:
        path=repo_root()/'configs'/(project_id+'.json')
        if not path.is_file():
            raise HTTPException(status_code=404,detail='project_not_found')
        payload=json.loads(path.read_text(encoding='utf-8-sig'))
    return build_plan_from_manifest_payload(payload)


def read_jsonl_events(path: Path, limit: int = 200) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    events: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(item, dict):
            events.append(item)
    if limit <= 0:
        return events
    return events[-limit:]
