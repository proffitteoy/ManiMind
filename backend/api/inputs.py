"""输入文档管理路由：上传、列表、删除。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fastapi import APIRouter, File, Form, HTTPException, UploadFile

from manimind.bootstrap import repo_root, sanitize_identifier
from manimind.models import SourceBundle
from manimind.artifact_store import write_json

router = APIRouter()

ALLOWED_EXTENSIONS = {".pdf", ".md", ".markdown", ".txt", ".text"}
MAX_FILE_SIZE = 50 * 1024 * 1024  # 50MB


def _inputs_dir(project_id: str) -> Path:
    safe_id = sanitize_identifier(project_id)
    return repo_root() / "runtime" / "inputs" / safe_id


def _manifest_path(project_id: str) -> Path:
    return _inputs_dir(project_id) / "manifest.json"


def _input_path(project_id: str, filename: str) -> Path:
    """Resolve only a plain managed filename; the manifest belongs to this module."""
    if (not filename or filename in {'.', '..'} or any(c in filename for c in '/\\:\0')
            or filename != filename.rstrip(' .') or filename.casefold() == 'manifest.json'):
        raise HTTPException(status_code=400, detail='invalid_input_filename')
    folder = _inputs_dir(project_id)
    target = folder / filename
    if target.resolve().parent != folder.resolve():
        raise HTTPException(status_code=400, detail='invalid_input_filename')
    return target


def _load_manifest(project_id: str) -> list[dict[str, Any]]:
    path = _manifest_path(project_id)
    if not path.exists():
        return []
    return json.loads(path.read_text(encoding="utf-8"))


def _save_manifest(project_id: str, docs: list[dict[str, Any]]) -> None:
    write_json(_manifest_path(project_id), docs)


def _require_input_editable(project_id: str) -> None:
    safe_id = sanitize_identifier(project_id)
    root = repo_root()
    project = root / 'runtime/projects' / safe_id
    if (project.exists() and not (root / 'configs' / f'{safe_id}.json').exists()
            and not (project / 'project-plan.json').exists()):
        raise HTTPException(status_code=409, detail='project_creation_incomplete')


@router.post("/{project_id}/inputs/upload")
async def upload_input_document(
    project_id: str,
    file: UploadFile = File(...),
    role: str = Form("raw_material"),
    title: str = Form(""),
    consumer_roles: str = Form(""),
    notes: str = Form(""),
) -> dict[str, Any]:
    if not file.filename:
        raise HTTPException(status_code=400, detail="missing_filename")

    dest = _input_path(project_id, file.filename)
    suffix = dest.suffix.lower()
    if suffix not in ALLOWED_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail=f"unsupported_extension: {suffix}. Allowed: {ALLOWED_EXTENSIONS}",
        )

    inputs_dir = _inputs_dir(project_id)
    content = await file.read()
    if len(content) > MAX_FILE_SIZE:
        raise HTTPException(status_code=413, detail="file_too_large")
    _require_input_editable(project_id)
    inputs_dir.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(content)

    consumers = [r.strip() for r in consumer_roles.split(",") if r.strip()] if consumer_roles else []

    docs = _load_manifest(project_id)
    doc_entry = {
        "path": str(dest.relative_to(repo_root())),
        "role": role,
        "title": title or file.filename,
        "consumer_roles": consumers,
        "notes": notes,
    }
    existing_idx = next((i for i, d in enumerate(docs) if d.get("path") == doc_entry["path"]), None)
    if existing_idx is not None:
        docs[existing_idx] = doc_entry
    else:
        docs.append(doc_entry)
    _save_manifest(project_id, docs)

    return {"status": "uploaded", "document": doc_entry}


@router.get("/{project_id}/inputs")
async def list_input_documents(project_id: str) -> dict[str, Any]:
    docs = _load_manifest(project_id)
    inputs_dir = _inputs_dir(project_id)
    files_on_disk = []
    if inputs_dir.exists():
        files_on_disk = [
            f.name for f in inputs_dir.iterdir()
            if f.is_file() and f.name != "manifest.json"
        ]
    return {"project_id": project_id, "documents": docs, "files_on_disk": files_on_disk}


@router.delete("/{project_id}/inputs/{filename}")
async def delete_input_document(project_id: str, filename: str) -> dict[str, Any]:
    _require_input_editable(project_id)
    file_path = _input_path(project_id, filename)
    if file_path.exists():
        file_path.unlink()

    docs = _load_manifest(project_id)
    rel_path = str(file_path.relative_to(repo_root()))
    docs = [d for d in docs if d.get("path") != rel_path]
    _save_manifest(project_id, docs)

    return {"status": "deleted", "filename": filename}


@router.post("/create")
async def create_project(body: dict[str, Any]) -> dict[str, Any]:
    """Compatibility entry: publish a manifest from already uploaded documents."""
    return _create_project(body)


@router.post('/create-with-inputs')
async def create_project_with_inputs(
    project: str = Form(...), files: list[UploadFile] = File(default=[]),
) -> dict[str, Any]:
    """Read and validate one creation request before claiming its project ID."""
    try:
        body = json.loads(project)
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=400, detail='invalid_project_json') from exc
    if not isinstance(body, dict) or not isinstance(body.get('project_id'), str):
        raise HTTPException(status_code=400, detail='invalid_project_json')
    metadata = body.get('documents', [])
    if not isinstance(metadata, list) or len(metadata) != len(files):
        raise HTTPException(status_code=400, detail='documents_files_mismatch')
    uploaded = []
    names = set()
    for file, document in zip(files, metadata):
        dest = _input_path(body['project_id'], file.filename or '')
        if dest.suffix.lower() not in ALLOWED_EXTENSIONS or not isinstance(document, dict):
            raise HTTPException(status_code=400, detail='invalid_input_document')
        if dest.name.casefold() in names:
            raise HTTPException(status_code=400, detail='duplicate_input_filename')
        names.add(dest.name.casefold())
        content = await file.read()
        if len(content) > MAX_FILE_SIZE:
            raise HTTPException(status_code=413, detail='file_too_large')
        uploaded.append((dest, content, {**document, 'path': str(dest.relative_to(repo_root()))}))
    return _create_project(body, uploaded)


def _create_project(body: dict[str, Any], uploaded: list[tuple[Path, bytes, dict[str, Any]]] | None = None) -> dict[str, Any]:
    project_id = body.get("project_id")
    title = body.get("title", "")
    audience = body.get("audience", "大众观众")
    style_refs = body.get("style_refs", [])
    segments = body.get("segments", [])

    if not isinstance(project_id, str) or not project_id.strip():
        raise HTTPException(status_code=400, detail="missing_project_id")

    safe_id = sanitize_identifier(project_id)
    creative_brief = body.get('creative_brief')
    if not creative_brief:
        raise HTTPException(status_code=400, detail='creative_brief_required:请填写核心问题和传播目标')
    try:
        source = SourceBundle(creative_brief=creative_brief,
                              documents=[row[2] for row in uploaded] if uploaded is not None else [])
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    manifest_file = repo_root() / 'configs' / f'{safe_id}.json'
    project_dir = repo_root() / 'runtime' / 'projects' / safe_id
    if project_dir.exists() and not manifest_file.exists():
        raise HTTPException(status_code=409, detail='project_creation_incomplete:已有项目目录，需检查后继续')
    if manifest_file.exists():
        raise HTTPException(status_code=409, detail='project_already_exists:请使用新的项目ID，已有项目从原进度继续')
    inputs_dir = _inputs_dir(safe_id)
    docs = [doc.to_dict() for doc in source.documents] if uploaded is not None else _load_manifest(safe_id)

    paper_path = ""
    if docs:
        raw_docs = [d for d in docs if d.get("role") == "raw_material"]
        if raw_docs:
            paper_path = raw_docs[0]["path"]

    manifest = {
        "project_id": safe_id,
        "title": title,
        "speech_policy": body.get("speech_policy", {"math_language": "zh-CN"}),
        "source_bundle": {
            "paper_path": paper_path,
            "note_paths": [],
            "audience": audience,
            "style_refs": style_refs,
            "documents": docs,
            "creative_brief": creative_brief,
        },
        "segments": segments,
    }

    from manimind.workflow import build_project_plan_from_manifest
    try:
        build_project_plan_from_manifest(manifest)
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    project_dir.parent.mkdir(parents=True, exist_ok=True)
    try:
        project_dir.mkdir()  # Cross-process claim; config publication is the commit point.
    except FileExistsError as exc:
        raise HTTPException(status_code=409, detail='project_creation_incomplete') from exc
    owned_files: list[Path] = []
    owns_inputs = False
    try:
        if manifest_file.exists():
            raise HTTPException(status_code=409, detail='project_already_exists')
        if uploaded is not None:
            try:
                inputs_dir.mkdir(parents=True)
                owns_inputs = True
            except FileExistsError as exc:
                raise HTTPException(status_code=409, detail='project_inputs_already_exist:保留已有资料草稿，请检查或使用新ID') from exc
            for dest, content, _ in uploaded:
                with dest.open('xb') as handle:
                    owned_files.append(dest)
                    handle.write(content)
            owned_files.append(_manifest_path(safe_id))
            _save_manifest(safe_id, docs)
        write_json(manifest_file, manifest)
    except Exception:
        # Never recursively remove directories: unexpected files survive and block reuse.
        for path in reversed(owned_files):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        if owns_inputs:
            try:
                inputs_dir.rmdir()
            except OSError:
                pass
        try:
            project_dir.rmdir()
        except OSError:
            pass
        raise

    return {
        "status": "created",
        "project_id": safe_id,
        "manifest_path": str(manifest_file.relative_to(repo_root())),
        "manifest": manifest,
    }
