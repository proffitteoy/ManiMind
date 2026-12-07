"""真实 worker 适配层：HTML / SVG / Manim。"""

from __future__ import annotations

from dataclasses import dataclass
from contextlib import nullcontext
from functools import wraps
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
import uuid
from typing import Any

from .context_assembly import build_worker_context
from .execution_control import RequestBlocked, current_task, digest, now, request_task
from .llm_client import (
    LLMRequestError,
    load_llm_runtime_config,
)
from .models import ExecutionTask, PipelineStage, ProjectPlan, SegmentSpec
from .prompt_system import (
    build_prompt_bundle,
    html_worker_recipe,
    manim_generate_recipe,
    svg_worker_recipe,
    visual_reference_context,
)
from .runtime_store import persist_context_packet
from .trace_store import LLMTrace, persist_llm_trace
from .visual_quality import inspect_video


def _quality_files(quality: dict[str, Any]) -> list[str]:
    return [quality["report_path"]] + [sample["path"] for sample in quality["samples"]] + (
        [quality['layout_report_path']] if quality.get('layout_report_path') else [])


def _bind_layout_quality(quality: dict, layout_path: Path, output_dir: Path) -> dict:
    """Keep the base OCR receipt immutable when attaching layout evidence."""
    from .visual_quality import require_layout_quality
    from .runtime_store import _write_json
    layout=json.loads(layout_path.read_text(encoding='utf-8'))
    require_layout_quality(layout)
    sha=hashlib.sha256(layout_path.read_bytes()).hexdigest()
    result={**quality,'layout_report_path':str(layout_path.resolve()),'layout_gate_version':1,
        'layout_report_sha256':sha,'layout_diagnostics':layout['layout_samples'],
        'evidence_bindings':{**quality.get('evidence_bindings',{}),str(layout_path.resolve()):sha}}
    target=output_dir/'layout-quality'/(digest(result)+'.json')
    result['report_path']=str(target.resolve())
    _write_json(target,result)
    return result


def _safe_id(value: str) -> str:
    return re.sub(r"[^0-9A-Za-z_-]+", "-", value).strip("-").lower() or "segment"


def _inspect_video(path, shared_context, *, include_storyboard_events=True, **kwargs):
    from .performance import render_event, render_measurement
    scheduler = shared_context.get('render_scheduler')
    entry = shared_context.get('_swiss_shot') or next(iter(shared_context.get('storyboard_outline', [])), {})
    if entry.get('key_times'):
        kwargs['key_times'] = list(dict.fromkeys([*kwargs.get('key_times', []), *entry['key_times']]))
    if include_storyboard_events:
        board = next(iter(shared_context.get('storyboard_outline', [])), {})
        duration = (entry['end_seconds']-entry['start_seconds'] if 'end_seconds' in entry else
                    board.get('duration_seconds', board.get('estimated_seconds', 0)))
        events = [duration*beat['end_fraction'] for beat in board.get('visual_beats', [])
                  if isinstance(beat.get('end_fraction'), (int,float)) and 0<=beat['end_fraction']<=1]
        if events:
            kwargs['key_times'] = sorted(set([*kwargs.get('key_times', []), *events]))
    with render_measurement(phase='qa'):
        with scheduler.slot('qa', str(path)) if scheduler else nullcontext():
            quality = inspect_video(path, **kwargs)
            evidence = quality if isinstance(quality,dict) else {}
            render_event('qa_finished', video_sha256=evidence.get('video_sha256'),
                         qa_key=evidence.get('qa_key'), reused=evidence.get('reused', False),
                         technical_status=evidence.get('technical_status'))
            return quality


def _worker_task_payload(task: ExecutionTask) -> dict[str, Any]:
    # Progress/status are display projections; including them would change the
    # work identity when reopening the same checkpoint after a tool completes.
    return {key: value for key, value in task.to_dict().items()
            if key not in {'status', 'blocked_reason', 'blocked_at', 'last_progress', 'last_progress_at'}}


def _render_environment_key(backend, *, quality=None, executable=None, details=False):
    """Partition reusable renderer data independently of OCR and QA rules."""
    from .bootstrap import repo_root
    from .execution_control import digest
    root = repo_root()
    skill = root/'resources/skills/html-animation'
    files = [p for p in (skill/'fonts').rglob('*') if p.is_file()]
    canvas = json.loads((root/'configs/visual-style.json').read_text(encoding='utf-8'))['canvas']
    if backend in {'html', 'svg'}:
        files += [root/'scripts/html_to_video.js', skill/'assets/template.html', skill/'export-bridge.js',
                  root/'package-lock.json']
        if backend=='html':
            files += [root/'configs/visual-style.json',skill/'references/components.css',
                      Path(__file__).with_name('swiss_production.py')]
    else:
        files += [Path(os.environ.get('MANIMIND_MANIMGL_CONFIG', str(root/'manimgl.yml'))), root/'manim.cfg',
                  root/'scripts/manim_layout.py',root/'src/manimind/visual_quality.py']
        if executable:
            prefix = Path(executable).resolve().parent.parent
            sites = [prefix/'Lib/site-packages', *prefix.glob('lib/python*/site-packages'),
                     *prefix.glob('lib64/python*/site-packages'), *prefix.glob('lib/python*/dist-packages')]
            for site in sites:
                files += [*site.glob('manim*.dist-info/METADATA'), *site.glob('manimpango*.dist-info/METADATA')]
    tools = [executable] if executable else [
        os.environ.get('MANIMIND_CHROME_PATH', 'C:/Program Files/Google/Chrome/Application/chrome.exe'),
        _find_tool('node', 'MANIMIND_NODE_PATH')]
    tools += [_find_tool('ffmpeg', 'MANIMIND_FFMPEG_PATH') or 'D:/ffmpeg/bin/ffmpeg.exe']
    identities = {}
    for tool in tools:
        if tool:
            path = Path(tool).resolve()
            identities[str(path)] = [path.stat().st_size, path.stat().st_mtime_ns] if path.is_file() else None
    inputs = {'backend': backend, 'quality': quality,
        'canvas': canvas,
        'adapter': hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        'files': {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in files if p.is_file()},
        'tools': identities, 'fps': os.environ.get('MANIMIND_RENDER_FPS', '30') if backend in {'html','svg'} else None,
        'chrome_gpu': os.environ.get('MANIMIND_CHROME_GPU')}
    if backend=='html':
        from .swiss_production import CONTRACT_VERSION, COMPILER
        inputs['compiler'] = {'version':CONTRACT_VERSION,'implementation':COMPILER}
    if details:
        fonts = str((skill/'fonts').resolve())
        assets = {name:value for name,value in inputs['files'].items() if str(Path(name).resolve()).startswith(fonts+os.sep)}
        return {'assets':assets,
                'parameters':{key:inputs[key] for key in ('backend','quality','canvas','fps','chrome_gpu')},
                'implementation':{'adapter':inputs['adapter'],'tools':inputs['tools'],
                    **({'compiler':inputs['compiler']} if 'compiler' in inputs else {}),
                    'files':{name:value for name,value in inputs['files'].items() if name not in assets}}}
    return digest(inputs)


def _manim_executable(backend):
    if backend != 'manimgl':
        return _find_tool('manim','MANIMIND_MANIM_PATH')
    from .bootstrap import repo_root
    local = repo_root()/'manimgl_env'/('Scripts/manimgl.exe' if os.name=='nt' else 'bin/manimgl')
    return (os.environ.get('MANIMIND_MANIMGL_PATH','').strip() or
            (str(local) if local.is_file() else _find_tool('manimgl','MANIMIND_MANIMGL_PATH')))


def _find_tool(primary_name: str, env_var: str) -> str | None:
    from shutil import which

    configured = os.environ.get(env_var)
    if configured and Path(configured).exists():
        return configured
    direct = which(primary_name)
    if direct:
        return direct
    return None


def _strip_markdown_fences(text: str) -> str:
    stripped = text.strip()
    fenced = re.search(
        r"```(?:html|svg|xml|python|json)?\s*(.*?)```",
        stripped,
        flags=re.DOTALL | re.IGNORECASE,
    )
    if fenced:
        return fenced.group(1).strip()
    return stripped


def _storyboard_entry(
    shared_context: dict[str, Any],
    segment_id: str,
) -> dict[str, Any]:
    outline = shared_context.get("storyboard_outline")
    if not isinstance(outline, list):
        return {}
    for item in outline:
        if not isinstance(item, dict):
            continue
        if item.get("segment_id") == segment_id:
            return item
    return {}


def _formula_catalog(shared_context: dict[str, Any]) -> list[dict[str, Any]]:
    catalog = shared_context.get("formula_catalog")
    if isinstance(catalog, list):
        return [item for item in catalog if isinstance(item, dict)]
    return []




def _ensure_svg_document(text: str) -> str:
    candidate = _strip_markdown_fences(text)
    if not candidate.lstrip().startswith("<svg"):
        raise WorkerExecutionError("svg_output_not_document")
    return candidate + ("\n" if not candidate.endswith("\n") else "")


def _validate_scene_code(code: str, scene_class: str, backend: str = "manimce") -> None:
    import ast

    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        raise WorkerExecutionError(f"scene_syntax_error:{exc.msg}") from exc
    # 下游的动态 TeX 预检：用 AST 检查，避免注释、字符串和空格造成误判。
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id == "always_redraw" and node.args
                and isinstance(node.args[0], ast.Lambda)):
            for child in ast.walk(node.args[0].body):
                if (isinstance(child, ast.Call) and isinstance(child.func, ast.Name)
                        and child.func.id in {"Tex", "MathTex"}):
                    raise WorkerExecutionError(
                        "dynamic_tex_redraw:use_DecimalNumber_or_update_existing_objects"
                    )
    class_defs = re.findall(
        r"^\s*class\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(",
        code,
        flags=re.MULTILINE,
    )
    if len(class_defs) != 1:
        raise WorkerExecutionError(
            f"expected_single_scene_class:found_{len(class_defs)}"
        )
    if class_defs[0] != scene_class:
        raise WorkerExecutionError(
            f"scene_class_mismatch:expected_{scene_class}:got_{class_defs[0]}"
        )
    expected_import = "from manimlib import *" if backend == "manimgl" else "from manim import *"
    if expected_import not in code:
        raise WorkerExecutionError("missing_manim_star_import")


def _classify_manim_error(render_log: str) -> str:
    lowered = render_log.lower()
    if "latex error" in lowered or "tex" in lowered:
        return "latex_error"
    if "attributeerror" in lowered:
        return "attribute_error"
    if "syntaxerror" in lowered:
        return "syntax_error"
    if "typeerror" in lowered:
        return "type_error"
    if "nameerror" in lowered:
        return "name_error"
    if "pre_render_validation_error" in lowered:
        return "validation_error"
    return "render_error"


def _locate_rendered_video(media_dir: Path, scene_class: str) -> Path | None:
    exact_matches = sorted(
        media_dir.rglob(f"{scene_class}.mp4"),
        key=lambda item: item.stat().st_mtime,
        reverse=True,
    )
    if exact_matches:
        return exact_matches[0]
    return None


def _context_keys_from_packet(packet: dict[str, Any]) -> list[str]:
    keys: list[str] = []
    specs = packet.get("context_specs")
    if not isinstance(specs, list):
        return keys
    for item in specs:
        if not isinstance(item, dict):
            continue
        key = item.get("key")
        if isinstance(key, str):
            keys.append(key)
    return keys


def _render_scene(
    *,
    manim_bin: str,
    scene_file: Path,
    scene_class: str,
    quality: str,
    timeout: int,
    media_dir: Path,
    backend: str = "manimce",
    scheduler=None, task_id=None, priority=0,
) -> tuple[bool, str]:
    profile = json.loads((Path(__file__).resolve().parents[2]/'configs/visual-style.json').read_text(encoding='utf-8'))
    width, height = profile['canvas']['width'], profile['canvas']['height']
    original_scene = scene_file
    layout_path = media_dir/'layout.json'
    if backend != 'manimgl':
        media_dir.mkdir(parents=True,exist_ok=True)
        layout_path.unlink(missing_ok=True)
        helper = Path(__file__).resolve().parents[2]/'scripts/manim_layout.py'
        source_sha = hashlib.sha256(original_scene.read_bytes()).hexdigest()
        scene_file = media_dir/'layout-scene.py'
        scene_file.write_text('from pathlib import Path\nfrom runpy import run_path\n'
            f'__file__ = {str(original_scene.resolve())!r}\n'
            'import sys\nsys.path.insert(0, str(Path(__file__).parent))\n'
            'exec(compile(Path(__file__).read_text(encoding="utf-8-sig"), __file__, "exec"), globals())\n'
            f'run_path({str(helper)!r})["instrument"](globals()[{scene_class!r}], {str(layout_path.resolve())!r}, '
            f'{source_sha!r}, ({width},{height}))\n',encoding='utf-8')
    cmd = [
        manim_bin,
        f"-{quality}",
        str(scene_file),
        scene_class,
        "--media_dir",
        str(media_dir),
    ]
    cmd.extend(['-r', f'{width},{height}'])
    if backend != 'manimgl':
        cmd.append('--disable_caching')  # whole-render reuse remains; every new rendered frame is inspected
    environment = os.environ.copy()
    if backend == "manimgl":
        flags = {"ql": "-l", "qm": "-m", "qh": "--hd", "qk": "--uhd",
                 "l": "-l", "m": "-m", "h": "--hd", "k": "--uhd"}
        if quality not in flags:
            raise WorkerExecutionError(f"unsupported_manimgl_quality:{quality}")
        cmd = [manim_bin, str(scene_file), scene_class, "-w", flags[quality],
               "--video_dir", str(media_dir), "--file_name", scene_class]
        from .bootstrap import repo_root

        config = Path(os.environ.get("MANIMIND_MANIMGL_CONFIG", str(repo_root() / "manimgl.yml")))
        if not config.is_file():
            raise WorkerExecutionError(f"manimgl_config_missing:{config}")
        cmd.extend(["--config_file", str(config)])
        cmd.extend(['--resolution', f'{width}x{height}'])
        environment["PATH"] = str(Path(manim_bin).resolve().parent) + os.pathsep + environment.get("PATH", "")
    from contextlib import nullcontext
    from .performance import render_allocation, render_environment
    from .execution_control import run_logged_process
    slot = scheduler.slot('manim',task_id or scene_class,priority=priority) if scheduler else nullcontext(render_allocation(1)['threads_per_worker'])
    with slot as threads:
        budget = render_environment(threads)
        budget['PATH'] = environment.get('PATH', budget.get('PATH',''))
        proc = run_logged_process(cmd,timeout=timeout,env=budget,
            log_path=scene_file.with_suffix('.process.log'),progress_label='Manim 渲染',progress_task=task_id)
        if scheduler:scheduler.observe(proc,kind='manim')
    combined_log = f"{proc.stdout}\n{proc.stderr}"
    if proc.returncode == 0 and backend != 'manimgl':
        from .visual_quality import require_layout_quality
        if not layout_path.is_file():
            raise ValueError('layout_evidence_incomplete')
        layout = json.loads(layout_path.read_text(encoding='utf-8'))
        if layout.get('source_sha256') != source_sha:
            raise ValueError('layout_source_changed')
        require_layout_quality(layout)
    return proc.returncode == 0, combined_log


@dataclass(slots=True)
class WorkerRunResult:
    worker_role: str
    segment_id: str
    summary: str
    artifact_files: list[str]
    metadata: dict[str, Any]


class WorkerExecutionError(RuntimeError):
    pass


def _generate_worker_candidate(*, cfg, role_id, bundle, validate, checked, artifacts,
                               source_check, max_repair_rounds=None):
    from .agent_harness import CandidateRejected, run_worker_agent

    try:
        text, meta = run_worker_agent(
            cfg=cfg, role_id=role_id, instructions=bundle.system_prompt,
            prompt=bundle.user_prompt, validate=validate, validation=lambda: dict(checked),
            artifacts=lambda: [*artifacts(), *_quality_files(checked['quality'])]
                if checked.get('quality') else artifacts(),
            repairable=(WorkerExecutionError, ValueError), source_check=source_check,
            max_repair_rounds=max_repair_rounds,
        )
    except CandidateRejected as exc:
        error = WorkerExecutionError(str(exc))
        error.metadata = exc.metadata
        raise error from exc
    checked.update(meta.pop('worker_validation'))
    return text, meta


def _controlled_worker(function):
    @wraps(function)
    def call(*args, **kwargs):
        plan, segment, task = kwargs['plan'], kwargs['segment'], kwargs['task']
        from .production_control import load_control
        shared = kwargs['shared_context']
        local = build_worker_context(segment, shared)
        shot = shared.get('_swiss_shot')
        entry = next((s for s in local.get('storyboard_outline', []) if s.get('segment_id') == segment.id), {})
        target = shot['shot_id'] if shot else segment.id
        from .production_control import latest_visual_repair
        latest_repair = latest_visual_repair(plan, target)
        title_repair = latest_repair if latest_repair and latest_repair.get('kind')=='title_only' else None
        previous_source = None
        if load_control(plan).get('revisions',{}).get(target,0) or load_control(plan).get('revisions',{}).get(segment.id,0):
            kind=task.owner_role.removesuffix('_worker')
            folder=Path(plan.runtime_layout.output_dir)/kind/segment.id
            previous_source=folder/shot['shot_id']/'slots.json' if shot else folder/('scene.py' if kind=='manim' else 'scene.svg')
            from .shot_queue import parent_source
            previous_source = parent_source(plan,previous_source)
        kwargs['shared_context'] = local
        if task.owner_role == 'html_worker' and shot is None:
            return function(*args, **kwargs)
        if shot and shared.get('_target_shot') and target!=shared['_target_shot']:
            record=shared.get('_existing_shots',{}).get(target)
            spec=shared.get('_existing_shot_specs',{}).get(target)
            if spec!=shot or not record or not all(Path(p).is_file() and hashlib.sha256(Path(p).read_bytes()).hexdigest()==value
                    for p,value in record['bindings'].items()):
                raise RequestBlocked('unrelated_shot_changed_or_cache_missing:'+target)
            quality=json.loads(Path(record['visual_report']).read_text(encoding='utf-8'))
            from .production_quality import require_media_quality
            require_media_quality([{'segment_id':segment.id,'artifact_files':list(record['bindings']),
                                    'metadata':{'worker':'html','visual_quality':quality}}])
            return WorkerRunResult(task.owner_role,segment.id,'Reused unchanged physical shot',list(record['bindings']),
                {'attempts':0,'visual_quality':quality,'shot_record':record,'cache_hit':True})
        root = Path(plan.runtime_layout.project_context_dir)
        timing_path = root / 'timing_manifest.json'
        timing = json.loads(timing_path.read_text(encoding='utf-8')) if timing_path.exists() else {}
        deps = {'entry': entry, 'shot': shot, 'facts': shared.get('research_summary'),
                'formulas': shared.get('formula_catalog'), 'revision': [load_control(plan).get('revisions',{}).get(segment.id,0),load_control(plan).get('revisions',{}).get(target,0)],
                'timing': timing.get('segments', {}).get(segment.id),
                'rules': hashlib.sha256((Path(__file__).resolve().parents[2] / 'configs/visual-style.json').read_bytes()).hexdigest()}
        if title_repair:
            if not shot or task.owner_role != 'html_worker' or previous_source is None:
                raise ValueError('title_only_requires_parent_html_slots')
            from .swiss_production import title_only_slots
            local['_swiss_shot'] = {**shot, 'title': title_repair['changes']['title']}
            deps['title_only'] = title_repair
        from .visual_quality import _quality_environment_key
        adapter = args[0] if args else None
        backend = getattr(adapter, 'backend', task.owner_role.removesuffix('_worker'))
        renderer_key = _render_environment_key(backend, quality=getattr(adapter,'quality',None),
            executable=_manim_executable(backend) if backend in {'manimce','manimgl','manim'} else None)
        quality_key = _quality_environment_key()
        local['_render_environment_key'] = renderer_key
        if (plan.production_context or {}).get('stream_candidate'):
            from .streaming_audio import require_candidate
            deps['stream_candidate'] = require_candidate(plan)
        from .execution_control import progress_scope
        with progress_scope(object_id=segment.id, object_label=segment.title,
                unit_id=target if shot else None), request_task(plan, kwargs['session_id'], task_id=task.id, stage='dispatch',
                          profile=task.owner_role.removesuffix('_worker'), target=target,
                          dependencies=deps, recipe='render'):
            current_task().update(render_environment_key=renderer_key, quality_environment_key=quality_key)
            from .artifact_store import write_json as _write_json
            from .runtime_store import _append_jsonl
            from .production_assets import visual_bindings
            from .production_quality import require_media_quality
            if previous_source is not None:
                from .production_control import resolve_agent_work_reference
                scope = current_task()
                reference = resolve_agent_work_reference(plan, scope)
                origin = (Path(reference['path']) if reference else
                          Path(plan.runtime_layout.session_context_root) / kwargs['session_id'] /
                          'agent-work-inputs' / digest(scope['identity']))
                frozen = origin / 'initial-source.json'
                if not frozen.is_file():
                    # Freeze before the first candidate can overwrite the output.
                    if not previous_source.is_file():
                        raise RequestBlocked('repair_parent_source_missing')
                    raw = previous_source.read_bytes()
                    source_file = origin / 'initial-source.txt'
                    source_file.parent.mkdir(parents=True, exist_ok=True)
                    if source_file.exists():
                        if source_file.read_bytes()!=raw:
                            raise RequestBlocked('repair_parent_source_changed')
                    else:
                        with source_file.open('xb') as handle:
                            handle.write(raw)
                    _write_json(frozen, {'source_artifact': str(source_file),
                        'parent_source_sha256': hashlib.sha256(raw).hexdigest(), 'source_exists': True,
                        'parent_candidate_id': digest([str(previous_source), hashlib.sha256(raw).hexdigest()])})
                parent = json.loads(frozen.read_text(encoding='utf-8'))
                if 'source' in parent:
                    if ('source_sha256' in parent and parent['source_sha256'] !=
                            (hashlib.sha256(parent['source'].encode('utf-8')).hexdigest() if parent['source'] is not None else None)):
                        raise RequestBlocked('agent_initial_source_changed')
                    # Old snapshots have no completeness proof at the former cap.
                    if parent['source'] is None or len(parent['source']) >= 24000:
                        raise RequestBlocked('repair_legacy_parent_completeness_unknown')
                    raw = parent['source'].encode('utf-8')
                    source_file = origin / 'initial-source.txt'
                    if not source_file.exists():
                        source_file.write_bytes(raw)
                    parent = {'source_artifact': str(source_file), 'source_exists': True,
                              'parent_source_sha256': hashlib.sha256(raw).hexdigest(),
                              'parent_candidate_id': digest(parent)}
                source_file = Path(parent['source_artifact']).resolve()
                if not source_file.is_relative_to(origin.resolve()) or hashlib.sha256(source_file.read_bytes()).hexdigest()!=parent['parent_source_sha256']:
                    raise RequestBlocked('repair_parent_source_changed')
                current_task()['parent_source'] = parent
                local['_source_context'] = {**parent, 'mode':'repair',
                    'must_preserve':['未指定修改的正文、数据、图形和时间轴'],
                    'acceptance_checks':['本次明确返修要求', '当前源码、媒体和QA身份一致']}
                if title_repair:
                    local['_title_only_source'] = title_only_slots(title_repair,source_file.read_bytes())
                    current_task().update(programmatic_source=local['_title_only_source'],title_only_repair=title_repair)
            else:
                local['_source_context'] = {'mode':'generate', 'source_exists':False, 'parent_source_sha256':None}
            dependency=digest({'inputs':deps,'rules':visual_bindings(),'renderer':renderer_key,'qa':quality_key,
                'adapter':hashlib.sha256(Path(__file__).with_name('worker_adapters.py').read_bytes()).hexdigest()})
            cache=root/'tool-results'/task.id/(dependency+'.json')
            if cache.is_file():
                record=json.loads(cache.read_text(encoding='utf-8'))
                if all(Path(p).is_file() and hashlib.sha256(Path(p).read_bytes()).hexdigest()==sha
                       for p,sha in record['bindings'].items()):
                    require_media_quality([{'segment_id':segment.id,'artifact_files':record['artifact_files'],
                                            'metadata':record['metadata']}])
                    _append_jsonl(Path(plan.runtime_layout.session_context_root)/kwargs['session_id']/'reuse-events.jsonl',
                                  {'kind':'tool_result','task_id':task.id,'dependency':dependency,'at':now()})
                    from .performance import cache_observation
                    metadata = {**record['metadata'], 'tool_cache_hit': True,
                        'tool_cache':cache_observation(cache.parent, {'inputs':dependency}, layer='tool_result', hit=True,
                            artifact_sha256=digest(record['bindings']))}
                    if isinstance(metadata.get('llm_generation'), dict):
                        generation = metadata['llm_generation']
                        metadata['llm_generation'] = {**generation, 'request': {
                            **generation.get('request', {}), 'cache_hit': True, 'new_sends': 0}}
                    return WorkerRunResult(task.owner_role,segment.id,record['summary'],record['artifact_files'],metadata)
            from .performance import cache_observation
            tool_cache = cache_observation(cache.parent, {'inputs':dependency}, layer='tool_result', hit=False)
            result=function(*args, **kwargs)
            result.metadata['tool_cache'] = tool_cache
            require_media_quality([{'segment_id':segment.id,'artifact_files':result.artifact_files,'metadata':result.metadata}])
            _write_json(cache,{'summary':result.summary,'artifact_files':result.artifact_files,'metadata':result.metadata,
                'bindings':{p:hashlib.sha256(Path(p).read_bytes()).hexdigest() for p in result.artifact_files}})
            return result
    return call


class HtmlWorkerAdapter:
    @_controlled_worker
    def render(
        self,
        *,
        plan: ProjectPlan,
        segment: SegmentSpec,
        task: ExecutionTask,
        session_id: str,
        shared_context: dict[str, Any],
        prompt_cache: Any | None = None,
    ) -> WorkerRunResult:
        from .swiss_production import (compose_shot, skill_context, validate_shot_plan, sha, SKILL,
                                       KEY_FRACTIONS, CONTRACT_VERSION, compilation_contract)
        out_dir = Path(plan.runtime_layout.output_dir) / "html" / _safe_id(segment.id)
        shot = shared_context.get('_swiss_shot')
        if shot is None:
            shots = [s for s in shared_context.get('swiss_shots', []) if s['segment_id'] == segment.id]
            entry = _storyboard_entry(shared_context, segment.id)
            validate_shot_plan(shots, [entry])
            out_dir.mkdir(parents=True, exist_ok=True)
            plan_path = out_dir/'shot-plan.json'
            plan_path.write_text(json.dumps({'entries':[entry], 'shots':shots}, ensure_ascii=False, indent=2), encoding='utf-8')
            results = [self.render(plan=plan, segment=segment, task=task, session_id=session_id,
                       shared_context={**shared_context, '_swiss_shot':s}, prompt_cache=prompt_cache) for s in shots]
            video_path = out_dir/'scene.mp4'
            if len(results) == 1:
                shutil.copyfile(results[0].metadata['shot_record']['video_path'], video_path)
            else:
                ffmpeg = _find_tool('ffmpeg', 'MANIMIND_FFMPEG_PATH')
                if not ffmpeg:
                    raise WorkerExecutionError('swiss_concat_ffmpeg_required')
                inputs = out_dir/'shots.concat.txt'
                inputs.write_text(''.join("file '"+Path(r.metadata['shot_record']['video_path']).resolve().as_posix().replace("'", "'\\''")+"'\n" for r in results), encoding='utf-8')
                scheduler = shared_context.get('render_scheduler')
                with scheduler.slot('ffmpeg', task.id) if scheduler else nullcontext():
                    subprocess.run([ffmpeg, '-y', '-f', 'concat', '-safe', '0', '-i', str(inputs), '-c', 'copy', str(video_path)],
                                   capture_output=True, check=True, timeout=180)
            samples = [{**sample, 'shot_id':s['shot_id'], 'time_seconds':sample['time_seconds']+s['start_seconds']}
                       for s, r in zip(shots, results) for sample in r.metadata['visual_quality']['samples']]
            quality = {'version':2, 'status':'pass', 'video_sha256':sha(video_path), 'samples':samples,
                       'method':'each physical shot inspected in its actual MP4; segment assembled in the same order'}
            if len(results) > 1:
                quality = _inspect_video(video_path, shared_context, key_times=[s['start_seconds']+(s['end_seconds']-s['start_seconds'])*f
                    for s in shots for f in KEY_FRACTIONS])
            quality_path = video_path.with_suffix('.visual-quality.json')
            quality['report_path'] = str(quality_path.resolve())
            quality_path.write_text(json.dumps(quality, ensure_ascii=False, indent=2), encoding='utf-8')
            receipt = {'version':CONTRACT_VERSION if all(r.metadata['shot_record'].get('compilation') for r in results) else 1,
                       'style_id':skill_context()['source']['style_id'],
                       'template_sha256':sha(SKILL/'assets/template.html'),
                       'plan_path':str(plan_path.resolve()), 'plan_sha256':sha(plan_path),
                       'shots':[r.metadata['shot_record'] for r in results]}
            files = [str(video_path), str(plan_path), str(quality_path)] + [p for r in results for p in r.artifact_files]
            return WorkerRunResult(task.owner_role, segment.id, f'卡片墙 rendered: {segment.title}', files,
                {'worker':'html', 'segment_id':segment.id, 'has_video':True,
                 'attempts':max(r.metadata['attempts'] for r in results), 'visual_quality':quality, 'swiss_production':receipt})
        out_dir = out_dir / shot['shot_id']
        out_dir.mkdir(parents=True, exist_ok=True)
        from .execution_control import current_task, digest
        cache_path = out_dir/'shot-cache.json'
        contract = compilation_contract()
        current_task()['candidate_html_shot'] = shot
        dependency = digest({'request':current_task()['identity'],
            'renderer':current_task().get('render_environment_key'), 'qa':current_task().get('quality_environment_key'),
            'compilation':digest(contract),
            'style_files':{str(p.relative_to(SKILL)):sha(p) for p in sorted(SKILL.rglob('*')) if p.is_file()}})
        if cache_path.exists():
            cached = json.loads(cache_path.read_text(encoding='utf-8'))
            if (cached.get('dependency') == dependency and all(Path(p).is_file() and sha(Path(p))==value
                    for p,value in cached['metadata']['shot_record']['bindings'].items())):
                metadata = dict(cached['metadata'])
                generation = metadata.get('llm_generation', {})
                metadata['llm_generation'] = {**generation, 'request': {
                    **generation.get('request', {}), 'cache_hit': True, 'new_sends': 0}}
                return WorkerRunResult(task.owner_role,segment.id,cached['summary'],cached['artifact_files'],metadata)
        if shared_context.get('_target_shot') and shared_context['_target_shot'] != shot['shot_id']:
            record = shared_context.get('_existing_shots',{}).get(shot['shot_id'])
            if not record or not all(Path(p).is_file() and sha(Path(p))==value for p,value in record['bindings'].items()):
                raise WorkerExecutionError('unrelated_shot_changed_or_cache_missing:'+shot['shot_id'])
            quality = json.loads(Path(record['visual_report']).read_text(encoding='utf-8'))
            return WorkerRunResult(task.owner_role,segment.id,'Reused unchanged physical shot',list(record['bindings']),
                {'attempts':0,'visual_quality':quality,'shot_record':record,'cache_hit':True})
        html_path = out_dir / "index.html"
        shutil.copytree(SKILL/'fonts', out_dir/'fonts', dirs_exist_ok=True)
        contract_path = out_dir/'compilation-contract.json'
        from .runtime_store import _write_json
        _write_json(contract_path, contract)

        payload = {
            "project_id": plan.project_id,
            "project_title": plan.title,
            "visual_references": skill_context(shot['chart_type']),
            "swiss_shot": shot,
            "visual_master": shared_context.get('visual_master'),
            "renderer_contract": "母版已有固定cue/tws引擎与导出桥接，不能注册新timeline；只填css/markup/cue_code，保持母版和底盘。",
            "repair_feedback": shared_context.get('_html_repair'),
            'current_source':shared_context.get('_source_context'),
            "narrative_contract": shared_context.get("narrative_contract"),
            "audience": plan.source_bundle.audience,
            "style_refs": plan.source_bundle.style_refs,
            "style_guide": shared_context.get("style_guide"),
            "segment": segment.to_dict(),
            "task": _worker_task_payload(task),
            "research_summary": shared_context.get("research_summary"),
            "glossary_terms": shared_context.get("glossary_terms"),
            "formula_catalog": _formula_catalog(shared_context),
            "planner_brief": shared_context.get("planner_brief"),
            "storyboard_entry": _storyboard_entry(shared_context, segment.id),
        }
        bundle = build_prompt_bundle(
            plan=plan,
            session_id=session_id,
            role_id=task.owner_role,
            stage=PipelineStage.DISPATCH,
            recipe=html_worker_recipe(),
            payload=payload,
            cache=prompt_cache,
        )
        persist_context_packet(
            plan=plan,
            session_id=session_id,
            packet=bundle.packet,
            prompt_sections=bundle.prompt_sections,
        )
        cfg = None if current_task().get('programmatic_source') is not None else load_llm_runtime_config()
        t0 = time.perf_counter()
        artifact_files = [str(html_path),str(contract_path)] + [str(p) for p in sorted((out_dir/'fonts').iterdir()) if p.is_file()]
        video_path = out_dir / 'scene.mp4'
        slots_path = out_dir / 'slots.json'
        browser_report = video_path.with_suffix('.render.json')
        render_environment = shared_context.get('_render_environment_key') or _render_environment_key('html')
        render_inputs = _render_environment_key('html', details=True)
        checked = {}
        def validate_html(html_text):
            attempt = checked.get('attempts',0)+1
            checked.clear()
            checked['attempts'] = attempt
            (out_dir/f'attempt-{attempt}.reply.txt').write_text(html_text,encoding='utf-8')
            try:
                slots = json.loads(_strip_markdown_fences(html_text))
                slots_path.write_text(json.dumps(slots,ensure_ascii=False,indent=2),encoding='utf-8')
                html_path.write_text(compose_shot(slots,shot,contract=contract),encoding='utf-8')
                scheduling = ({'scheduler':shared_context['render_scheduler'],'task_id':task.id,
                               'priority':segment.estimated_seconds} if shared_context.get('render_scheduler') else {})
                render_key = digest([sha(html_path), render_environment])
                if current_task():
                    current_task().setdefault('render_measurement', {}).update(render_key=render_key)
                render_cache = out_dir/'render-cache'/render_key
                frozen_video, frozen_browser = render_cache/'scene.mp4', render_cache/'scene.render.json'
                receipt = render_cache/'binding.json'
                saved = json.loads(receipt.read_text(encoding='utf-8')) if receipt.is_file() else {}
                reused = bool(saved.get('bindings') and all(Path(p).is_file() and sha(Path(p))==value
                    for p,value in saved.get('bindings',{}).items()))
                from .performance import cache_observation
                checked['cache'] = cache_observation(out_dir/'render-cache', {'source':sha(html_path), **render_inputs},
                    layer='render', hit=reused, artifact_sha256=sha(frozen_video) if reused else None)
                checked.update(render_key=render_key, render_reused=reused, render_started=False)
                if reused:
                    shutil.copyfile(frozen_video, video_path)
                    shutil.copyfile(frozen_browser, browser_report)
                else:
                    preflight = video_path.parent/'preflight'/f'attempt-{attempt:03d}-{uuid.uuid4().hex[:8]}'/'scene.mp4'
                    preflight.parent.mkdir(parents=True,exist_ok=True)
                    render_html_to_video(out_dir,preflight,fps=1,sample_fractions=KEY_FRACTIONS,min_chart_area=0,**scheduling)
                    preflight_report = json.loads(preflight.with_suffix('.render.json').read_text(encoding='utf-8'))
                    if preflight_report.get('errors') != []:
                        error = WorkerExecutionError('browser_preflight_failed')
                        error.quality_diagnostic = {'stage':'preflight' if preflight_report.get('chart_area_fraction',0)<.55 else 'browser_load',
                            'render_report':str(preflight.with_suffix('.render.json')),
                            'issues':preflight_report.get('errors',[]),'chart_area_fraction':preflight_report.get('chart_area_fraction'),
                            'minimum_chart_area_fraction':.55}
                        raise error
                    _inspect_video(preflight,shared_context,include_storyboard_events=False,
                                   key_times=[float(index) for index in range(len(KEY_FRACTIONS))])
                    checked['render_started'] = True
                    render_html_to_video(out_dir,video_path,min_chart_area=0,**scheduling)
                browser = json.loads(browser_report.read_text(encoding='utf-8'))
                if browser.get('errors') != []:
                    raise WorkerExecutionError('swiss_browser_execution_failed')
                from .visual_quality import require_layout_quality
                require_layout_quality(browser)
                if not reused:
                    from .runtime_store import _write_json
                    render_cache.mkdir(parents=True,exist_ok=True)
                    shutil.copyfile(video_path,frozen_video)
                    shutil.copyfile(browser_report,frozen_browser)
                    _write_json(receipt, {'render_key':render_key, 'bindings':{str(p):sha(p) for p in (frozen_video,frozen_browser)}})
                checked.update(render_key=render_key, render_reused=reused)
                problem_times = [row['time_seconds'] for row in browser.get('layout_samples', [])
                    if row.get('text_overlap_warnings') or row.get('text_visibility_warnings')][:8]
                quality = _inspect_video(frozen_video,shared_context,key_times=[
                    *[(shot['end_seconds']-shot['start_seconds'])*f for f in KEY_FRACTIONS], *problem_times])
                quality['layout_diagnostics'] = browser.get('layout_samples', [])
                quality = _bind_layout_quality(quality,frozen_browser,out_dir)
            except (RuntimeError,subprocess.SubprocessError,ValueError,OSError) as exc:
                from .failure import failure_feedback
                feedback = failure_feedback(exc)
                (out_dir/f'attempt-{attempt}.failure.json').write_text(json.dumps(feedback,ensure_ascii=False),encoding='utf-8')
                error = WorkerExecutionError('html_render_or_visual_quality_failed:'+str(exc))
                if getattr(exc,'quality_diagnostic',None):
                    error.quality_diagnostic = {**exc.quality_diagnostic,'report_path':str(browser_report)}
                raise error from exc
            checked['quality'] = quality
            return html_text
        try:
            html_text, meta = _generate_worker_candidate(
                cfg=cfg,
                role_id=task.owner_role,
                bundle=bundle, checked=checked,
                artifacts=lambda: [*artifact_files, str(video_path), str(slots_path), str(browser_report)],
                source_check=lambda text: compose_shot(json.loads(_strip_markdown_fences(text)), shot, contract=contract),
                validate=validate_html,
            )
        except (LLMRequestError,WorkerExecutionError) as exc:
            persist_llm_trace(
                plan=plan,
                session_id=session_id,
                trace=LLMTrace(
                    trace_id=f"{task.id}-{int(time.time() * 1000)}",
                    role_id=task.owner_role,
                    stage=PipelineStage.DISPATCH.value,
                    task_id=task.id,
                    timestamp=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    input_context_keys=_context_keys_from_packet(bundle.packet),
                    prompt_sections=bundle.prompt_sections,
                    model_route="worker",
                    model_output_excerpt=str(exc)[:2000],
                    parsed_output_keys=[],
                    schema_validation="n/a",
                    artifact_files=[],
                    render_command=None,
                    render_exit_code=None,
                    duration_ms=int((time.perf_counter() - t0) * 1000),
                    token_usage=exc.metadata.get('usage'),
                    request_metrics=exc.metadata,
                    retry_count=int(exc.metadata.get('correction_rounds',0)),
                    failure_reason=f"worker_output_invalid:{exc}",
                ),
            )
            raise WorkerExecutionError(f"html_llm_failed:{exc}") from exc

        persist_llm_trace(
            plan=plan,
            session_id=session_id,
            trace=LLMTrace(
                trace_id=f"{task.id}-{int(time.time() * 1000)}",
                role_id=task.owner_role,
                stage=PipelineStage.DISPATCH.value,
                task_id=task.id,
                timestamp=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                input_context_keys=_context_keys_from_packet(bundle.packet),
                prompt_sections=bundle.prompt_sections,
                model_route=str(meta.get("route") or "worker"),
                model_output_excerpt=html_text[:2000],
                parsed_output_keys=[],
                schema_validation="n/a",
                artifact_files=[],
                render_command=None,
                render_exit_code=None,
                duration_ms=int((time.perf_counter() - t0) * 1000),
                token_usage=meta.get('token_usage'),
                request_metrics=meta.get('request'),
                retry_count=int(meta.get('correction_rounds',0)),
                failure_reason=None,
            ),
        )

        attempt, visual_quality = checked['attempts'], checked['quality']
        artifact_files.append(str(video_path))
        artifact_files.extend(_quality_files(visual_quality))
        artifact_files.extend([str(slots_path),str(browser_report)])
        shot_record = {'shot_id':shot['shot_id'], 'html_path':str(html_path.resolve()),
                       'compilation':{'version':CONTRACT_VERSION,'path':str(contract_path.resolve()),'sha256':sha(contract_path)},
                       'slots_path':str(slots_path.resolve()), 'video_path':str(video_path.resolve()),
                       'browser_report':str(browser_report.resolve()), 'visual_report':visual_quality['report_path'],
                       'bindings':{str(Path(p).resolve()):sha(Path(p)) for p in artifact_files}}

        _cached_metadata = {'worker':'html','segment_id':segment.id,'title':segment.title,
            'llm_generation':meta,'has_video':True,'attempts':attempt,'visual_quality':visual_quality,'shot_record':shot_record}
        from .runtime_store import _write_json
        _write_json(cache_path,{'dependency':dependency,'summary':f'HTML rendered: {segment.title}',
                               'artifact_files':artifact_files,'metadata':_cached_metadata})

        return WorkerRunResult(
            worker_role=task.owner_role,
            segment_id=segment.id,
            summary=f"HTML rendered: {segment.title}",
            artifact_files=artifact_files,
            metadata={
                "worker": "html",
                "segment_id": segment.id,
                "title": segment.title,
                "llm_generation": meta,
                "has_video": video_path.exists(),
                "attempts":attempt,
                "visual_quality": visual_quality,
                "shot_record": shot_record,
            },
        )


class SvgWorkerAdapter:
    @_controlled_worker
    def render(
        self,
        *,
        plan: ProjectPlan,
        segment: SegmentSpec,
        task: ExecutionTask,
        session_id: str,
        shared_context: dict[str, Any],
        prompt_cache: Any | None = None,
    ) -> WorkerRunResult:
        out_dir = Path(plan.runtime_layout.output_dir) / "svg" / _safe_id(segment.id)
        out_dir.mkdir(parents=True, exist_ok=True)
        svg_path = out_dir / "scene.svg"

        payload = {
            'current_source':shared_context.get('_source_context'),
            "project_id": plan.project_id,
            "project_title": plan.title,
            "visual_references": visual_reference_context(),
            "visual_master": shared_context.get('visual_master'),
            "audience": plan.source_bundle.audience,
            "style_refs": plan.source_bundle.style_refs,
            "style_guide": shared_context.get("style_guide"),
            "narrative_contract": shared_context.get("narrative_contract"),
            "segment": segment.to_dict(),
            "task": _worker_task_payload(task),
            "research_summary": shared_context.get("research_summary"),
            "glossary_terms": shared_context.get("glossary_terms"),
            "formula_catalog": _formula_catalog(shared_context),
            "planner_brief": shared_context.get("planner_brief"),
            "storyboard_entry": _storyboard_entry(shared_context, segment.id),
        }
        bundle = build_prompt_bundle(
            plan=plan,
            session_id=session_id,
            role_id=task.owner_role,
            stage=PipelineStage.DISPATCH,
            recipe=svg_worker_recipe(),
            payload=payload,
            cache=prompt_cache,
        )
        persist_context_packet(
            plan=plan,
            session_id=session_id,
            packet=bundle.packet,
            prompt_sections=bundle.prompt_sections,
        )
        cfg = load_llm_runtime_config()
        t0 = time.perf_counter()
        duration = _storyboard_entry(shared_context,segment.id).get('duration_seconds',segment.estimated_seconds)
        from .swiss_production import SKILL
        profile = json.loads((SKILL.parents[2]/'configs/visual-style.json').read_text(encoding='utf-8'))
        shutil.copytree(SKILL/'fonts',out_dir/'fonts',dirs_exist_ok=True)
        html_path, video_path = out_dir/'index.html', out_dir/'scene.mp4'
        checked = {}
        def validate_svg(svg_text):
            checked['attempts'] = checked.get('attempts',0)+1
            try:
                svg_path.write_text(_ensure_svg_document(svg_text),encoding='utf-8')
                wrapper = ("<!doctype html><html><head><meta charset='utf-8'><link rel='stylesheet' href='fonts/fonts.css'><style>html,body{margin:0;width:100%;height:100%;overflow:hidden;background:"
                    +profile['colors']['paper']+";color:"+profile['colors']['ink']
                    +";font-family:'Microsoft YaHei',sans-serif}svg{width:100%;height:100%}</style></head><body>"
                    +svg_path.read_text(encoding='utf-8').replace('<svg',
                        f'<svg data-manimind-layout="svg" data-manimind-caption-top="{profile["canvas"]["height"]-240}"',1)
                    +"<script>const s=document.querySelector('svg');s.pauseAnimations();window.__timelines={svg:{duration:()=>"
                    +str(float(duration))+",seek:t=>{s.setCurrentTime(t);document.getAnimations().forEach(a=>{a.pause();a.currentTime=t*1000})}}};</script></body></html>")
                html_path.write_text(wrapper,encoding='utf-8')
                scheduling = ({'scheduler':shared_context['render_scheduler'],'task_id':task.id,
                               'priority':segment.estimated_seconds} if shared_context.get('render_scheduler') else {})
                render_html_to_video(out_dir,video_path,**scheduling)
                browser_path=video_path.with_suffix('.render.json')
                browser=json.loads(browser_path.read_text(encoding='utf-8'))
                from .visual_quality import require_layout_quality
                require_layout_quality(browser)
                checked['quality'] = _inspect_video(video_path,shared_context)
                checked['quality']=_bind_layout_quality(checked['quality'],browser_path,out_dir)
            except (RuntimeError,subprocess.SubprocessError,ValueError,OSError) as exc:
                error=WorkerExecutionError('svg_render_or_visual_quality_failed:'+str(exc))
                if getattr(exc,'quality_diagnostic',None):
                    error.quality_diagnostic=exc.quality_diagnostic
                raise error from exc
            return svg_text
        try:
            svg_text, meta = _generate_worker_candidate(
                cfg=cfg,
                role_id=task.owner_role,
                bundle=bundle, checked=checked,
                artifacts=lambda: [str(svg_path), str(html_path), str(video_path)],
                source_check=_ensure_svg_document,
                validate=validate_svg,
            )
        except (LLMRequestError,WorkerExecutionError) as exc:
            persist_llm_trace(
                plan=plan,
                session_id=session_id,
                trace=LLMTrace(
                    trace_id=f"{task.id}-{int(time.time() * 1000)}",
                    role_id=task.owner_role,
                    stage=PipelineStage.DISPATCH.value,
                    task_id=task.id,
                    timestamp=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    input_context_keys=_context_keys_from_packet(bundle.packet),
                    prompt_sections=bundle.prompt_sections,
                    model_route="worker",
                    model_output_excerpt=str(exc)[:2000],
                    parsed_output_keys=[],
                    schema_validation="n/a",
                    artifact_files=[],
                    render_command=None,
                    render_exit_code=None,
                    duration_ms=int((time.perf_counter() - t0) * 1000),
                    token_usage=exc.metadata.get('usage'),
                    request_metrics=exc.metadata,
                    retry_count=int(exc.metadata.get('correction_rounds',0)),
                    failure_reason=f"worker_output_invalid:{exc}",
                ),
            )
            raise WorkerExecutionError(f"svg_llm_failed:{exc}") from exc

        persist_llm_trace(
            plan=plan,
            session_id=session_id,
            trace=LLMTrace(
                trace_id=f"{task.id}-{int(time.time() * 1000)}",
                role_id=task.owner_role,
                stage=PipelineStage.DISPATCH.value,
                task_id=task.id,
                timestamp=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                input_context_keys=_context_keys_from_packet(bundle.packet),
                prompt_sections=bundle.prompt_sections,
                model_route=str(meta.get("route") or "worker"),
                model_output_excerpt=svg_text[:2000],
                parsed_output_keys=[],
                schema_validation="n/a",
                artifact_files=[],
                render_command=None,
                render_exit_code=None,
                duration_ms=int((time.perf_counter() - t0) * 1000),
                token_usage=meta.get('token_usage'),
                request_metrics=meta.get('request'),
                retry_count=int(meta.get('correction_rounds',0)),
                failure_reason=None,
            ),
        )

        visual_quality = checked['quality']
        return WorkerRunResult(
            worker_role=task.owner_role,
            segment_id=segment.id,
            summary=f"SVG rendered: {segment.title}",
            artifact_files=[str(svg_path),str(html_path),str(video_path)] + _quality_files(visual_quality)
                + [str(p) for p in sorted((out_dir/'fonts').iterdir()) if p.is_file()],
            metadata={
                "worker": "svg",
                "attempts": checked['attempts'],
                "visual_quality": visual_quality,
                "segment_id": segment.id,
                "title": segment.title,
                "llm_generation": meta,
            },
        )


class ManimWorkerAdapter:
    def __init__(
        self,
        quality: str = "ql",
        timeout: int = 240,
        max_repair_rounds: int | None = None,
    ) -> None:
        self.quality = quality
        self.timeout = timeout
        self.max_repair_rounds = max_repair_rounds
        from .bootstrap import manim_backend

        self.backend = manim_backend()

    def _scene_class_name(self, segment: SegmentSpec) -> str:
        seg = _safe_id(segment.id)
        class_name = f"Segment{re.sub(r'[^0-9A-Za-z]+', '', seg).title()}Scene"
        if not class_name[7:]:
            return "SegmentScene"
        return class_name

    def _scene_payload(
        self,
        *,
        plan: ProjectPlan,
        segment: SegmentSpec,
        task: ExecutionTask,
        scene_class: str,
        shared_context: dict[str, Any],
    ) -> dict[str, Any]:
        return {
            'current_source':shared_context.get('_source_context'),
            "project_id": plan.project_id,
            "project_title": plan.title,
            "visual_references": visual_reference_context(),
            "visual_master": shared_context.get('visual_master'),
            "narrative_contract": shared_context.get("narrative_contract"),
            "audience": plan.source_bundle.audience,
            "style_refs": plan.source_bundle.style_refs,
            "style_guide": shared_context.get("style_guide"),
            "segment": segment.to_dict(),
            "task": _worker_task_payload(task),
            "scene_class": scene_class,
            "render_quality": self.quality,
            "render_backend": self.backend,
            "research_summary": shared_context.get("research_summary"),
            "glossary_terms": shared_context.get("glossary_terms"),
            "formula_catalog": _formula_catalog(shared_context),
            "planner_brief": shared_context.get("planner_brief"),
            "storyboard_entry": _storyboard_entry(shared_context, segment.id),
        }

    @_controlled_worker
    def render(
        self,
        *,
        plan: ProjectPlan,
        segment: SegmentSpec,
        task: ExecutionTask,
        session_id: str,
        shared_context: dict[str, Any],
        prompt_cache: Any | None = None,
    ) -> WorkerRunResult:
        manim_bin = _manim_executable(self.backend)
        if not manim_bin:
            raise WorkerExecutionError("missing_manim_executable")

        scene_class = self._scene_class_name(segment)
        seg = _safe_id(segment.id)
        out_dir = Path(plan.runtime_layout.output_dir) / "manim" / seg
        out_dir.mkdir(parents=True, exist_ok=True)
        environment_key = shared_context.get('_render_environment_key') or _render_environment_key(
            self.backend, quality=self.quality, executable=manim_bin)
        render_inputs = _render_environment_key(self.backend, quality=self.quality, executable=manim_bin, details=True)
        media_dir = out_dir / "media" / self.backend / environment_key
        media_dir.mkdir(parents=True, exist_ok=True)

        scene_payload = self._scene_payload(
            plan=plan,
            segment=segment,
            task=task,
            scene_class=scene_class,
            shared_context=shared_context,
        )
        bundle = build_prompt_bundle(
            plan=plan,
            session_id=session_id,
            role_id=task.owner_role,
            stage=PipelineStage.DISPATCH,
            recipe=manim_generate_recipe(backend=self.backend),
            payload=scene_payload,
            cache=prompt_cache,
        )
        persist_context_packet(
            plan=plan,
            session_id=session_id,
            packet=bundle.packet,
            prompt_sections=bundle.prompt_sections,
        )

        cfg = load_llm_runtime_config()
        t0 = time.perf_counter()
        checked = {}
        output_scene, output_log, output_mp4 = out_dir/'scene.py', out_dir/'render.log', out_dir/'scene.mp4'
        def validate_manim(code):
            attempt = checked.get('attempts',0)+1
            checked.clear()
            checked['attempts'] = attempt
            current_code = _strip_markdown_fences(code)+'\n'
            attempt_dir = out_dir/'attempts'/f'{attempt:03d}-{uuid.uuid4().hex[:12]}'
            attempt_dir.mkdir(parents=True,exist_ok=False)
            attempt_scene = attempt_dir/'scene.py'
            attempt_log = attempt_dir/'render.log'
            attempt_scene.write_text(current_code,encoding='utf-8')
            render_log = ''
            try:
                _validate_scene_code(current_code,scene_class,backend=self.backend)
                from .agent_harness import _work_lock
                from .execution_control import digest
                from .runtime_store import _write_json
                render_key = digest([current_code, environment_key])
                if current_task():
                    current_task().setdefault('render_measurement', {}).update(render_key=render_key)
                cached = media_dir/(render_key+'.json')
                with _work_lock(out_dir):
                    saved = json.loads(cached.read_text(encoding='utf-8')) if cached.is_file() else {}
                    reused = bool(saved.get('bindings') and all(Path(p).is_file() and
                        hashlib.sha256(Path(p).read_bytes()).hexdigest()==value for p,value in saved['bindings'].items()))
                    from .performance import cache_observation
                    checked['cache'] = cache_observation(media_dir, {'source':hashlib.sha256(current_code.encode()).hexdigest(), **render_inputs},
                        layer='render', hit=reused, artifact_sha256=saved.get('video_sha256'))
                    checked.update(render_key=render_key, render_reused=reused, render_started=False)
                    if reused:
                        source_mp4 = Path(saved['video_path'])
                        render_log = Path(saved['log_path']).read_text(encoding='utf-8')
                        if saved.get('layout_report_path'):
                            from .visual_quality import require_layout_quality
                            require_layout_quality(json.loads(Path(saved['layout_report_path']).read_text(encoding='utf-8')))
                    else:
                        stable_scene = out_dir/'scene.py'
                        stable_scene.write_text(current_code,encoding='utf-8')
                        # Remove only final outputs; Manim's partial clips and TeX caches survive.
                        for previous in media_dir.rglob(scene_class+'.mp4'):
                            previous.unlink()
                        checked['render_started'] = True
                        success,render_log = _render_scene(manim_bin=manim_bin,scene_file=stable_scene,
                            scene_class=scene_class,quality=self.quality,timeout=self.timeout,
                            media_dir=media_dir,backend=self.backend,
                            **({'scheduler':shared_context['render_scheduler'],'task_id':task.id,'priority':segment.estimated_seconds}
                               if shared_context.get('render_scheduler') else {}))
                        if not success:
                            raise WorkerExecutionError(_classify_manim_error(render_log))
                        source_mp4 = _locate_rendered_video(media_dir,scene_class)
                        if source_mp4 is None:
                            raise WorkerExecutionError('manim_output_not_found')
                    frozen_video = attempt_dir/'scene.mp4'
                    shutil.copyfile(source_mp4,frozen_video)
                    attempt_log.write_text(render_log,encoding='utf-8')
                    layout_path = (Path(saved['layout_report_path']) if reused and saved.get('layout_report_path')
                                   else media_dir/'layout.json')
                    if layout_path.is_file():
                        frozen_layout = attempt_dir/'layout.json'
                        shutil.copyfile(layout_path,frozen_layout)
                        checked['layout_report_path'] = str(frozen_layout.resolve())
                    if not reused:
                        _write_json(cached, {'render_key':render_key,'video_path':str(frozen_video.resolve()),
                            'video_sha256':hashlib.sha256(frozen_video.read_bytes()).hexdigest(),
                            'log_path':str(attempt_log.resolve()),
                            **({'layout_report_path':checked['layout_report_path']} if checked.get('layout_report_path') else {}),
                            'bindings':{str(p.resolve()):hashlib.sha256(p.read_bytes()).hexdigest()
                                for p in [frozen_video,attempt_scene,attempt_log,
                                          *([Path(checked['layout_report_path'])] if checked.get('layout_report_path') else [])]}})
                    shutil.copyfile(frozen_video,output_mp4)
                checked.update(render_key=render_key, render_reused=reused)
                checked['quality'] = _inspect_video(frozen_video,shared_context)
                expected = _storyboard_entry(shared_context,segment.id).get('duration_seconds')
                actual = checked['quality'].get('duration_seconds')
                if expected is not None and actual is not None:
                    if not math.isfinite(actual) or actual<=0 or abs(actual-expected)>1:
                        error=WorkerExecutionError(f'manim_duration_mismatch:actual={actual}:expected={expected}:tolerance=1')
                        error.quality_diagnostic={'stage':'manim_render','issues':[{
                            'reason':'locked_audio_duration_mismatch',
                            'metrics':{'actual_seconds':actual,'expected_seconds':expected,'tolerance_seconds':1}}],
                            'next_step':'仅修正当前场景的播放和等待安排，使总时长匹配锁定音轨区间；'
                                        '保留图形、文字与实测cue时间，不修改录音或用后期变速跳过校验。'}
                        raise error
                if checked.get('layout_report_path'):
                    layout_path = Path(checked['layout_report_path'])
                    checked['quality']=_bind_layout_quality(checked['quality'],layout_path,attempt_dir)
            except (RuntimeError,subprocess.SubprocessError,ValueError,OSError) as exc:
                from .failure import failure_feedback
                feedback = failure_feedback(exc)
                (attempt_dir/'failure.json').write_text(json.dumps(feedback,ensure_ascii=False),encoding='utf-8')
                attempt_log.write_text(render_log,encoding='utf-8')
                error = WorkerExecutionError('manim_render_failed:'+str(attempt_log)+':'+str(exc))
                error.quality_diagnostic = {**getattr(exc,'quality_diagnostic',{'stage':'manim_render'}),
                    'report_path':str(attempt_dir/'failure.json'),
                    'log_path':str(attempt_log),'stderr_tail':render_log[-2000:]}
                raise error from exc
            attempt_log.write_text(render_log,encoding='utf-8')
            output_scene.write_text(current_code,encoding='utf-8')
            output_log.write_text(render_log,encoding='utf-8')
            return code
        try:
            code, meta = _generate_worker_candidate(
                cfg=cfg,
                role_id=task.owner_role,
                bundle=bundle, checked=checked,
                artifacts=lambda: [str(output_scene), str(output_log), str(output_mp4)],
                source_check=lambda text: _validate_scene_code(_strip_markdown_fences(text), scene_class, backend=self.backend),
                validate=validate_manim,
                max_repair_rounds=self.max_repair_rounds,
            )
        except (LLMRequestError,WorkerExecutionError) as exc:
            persist_llm_trace(
                plan=plan,
                session_id=session_id,
                trace=LLMTrace(
                    trace_id=f"{task.id}-{int(time.time() * 1000)}",
                    role_id=task.owner_role,
                    stage=PipelineStage.DISPATCH.value,
                    task_id=task.id,
                    timestamp=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    input_context_keys=_context_keys_from_packet(bundle.packet),
                    prompt_sections=bundle.prompt_sections,
                    model_route="worker",
                    model_output_excerpt=str(exc)[:2000],
                    parsed_output_keys=[],
                    schema_validation="n/a",
                    artifact_files=[],
                    render_command=None,
                    render_exit_code=None,
                    duration_ms=int((time.perf_counter() - t0) * 1000),
                    token_usage=exc.metadata.get('usage'),
                    request_metrics=exc.metadata,
                    retry_count=int(exc.metadata.get('correction_rounds',0)),
                    failure_reason=f"worker_output_invalid:{exc}",
                ),
            )
            raise WorkerExecutionError(f"manim_llm_failed:{exc}") from exc

        persist_llm_trace(
            plan=plan,
            session_id=session_id,
            trace=LLMTrace(
                trace_id=f"{task.id}-{int(time.time() * 1000)}",
                role_id=task.owner_role,
                stage=PipelineStage.DISPATCH.value,
                task_id=task.id,
                timestamp=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                input_context_keys=_context_keys_from_packet(bundle.packet),
                prompt_sections=bundle.prompt_sections,
                model_route=str(meta.get("route") or "worker"),
                model_output_excerpt=code[:2000],
                parsed_output_keys=[],
                schema_validation="n/a",
                artifact_files=[],
                render_command=None,
                render_exit_code=None,
                duration_ms=int((time.perf_counter() - t0) * 1000),
                token_usage=meta.get('token_usage'),
                request_metrics=meta.get('request'),
                retry_count=int(meta.get('correction_rounds',0)),
                failure_reason=None,
            ),
        )

        visual_quality = checked['quality']
        return WorkerRunResult(
            worker_role=task.owner_role,segment_id=segment.id,
            summary=f'Manim rendered: {segment.title}',
            artifact_files=[str(output_scene),str(output_mp4),str(output_log)]+_quality_files(visual_quality),
            metadata={'worker':'manim','backend':self.backend,'segment_id':segment.id,
                'title':segment.title,'scene_class':scene_class,'llm_generation':meta,
                'attempts':checked['attempts'],'visual_quality':visual_quality})


def render_with_worker(
    *,
    plan: ProjectPlan,
    segment: SegmentSpec,
    task: ExecutionTask,
    session_id: str,
    shared_context: dict[str, Any],
    prompt_cache: Any | None = None,
) -> WorkerRunResult:
    if task.owner_role == "html_worker":
        return HtmlWorkerAdapter().render(
            plan=plan,
            segment=segment,
            task=task,
            session_id=session_id,
            shared_context=shared_context,
            prompt_cache=prompt_cache,
        )
    if task.owner_role == "svg_worker":
        return SvgWorkerAdapter().render(
            plan=plan,
            segment=segment,
            task=task,
            session_id=session_id,
            shared_context=shared_context,
            prompt_cache=prompt_cache,
        )
    if task.owner_role == "manim_worker":
        return ManimWorkerAdapter().render(
            plan=plan,
            segment=segment,
            task=task,
            session_id=session_id,
            shared_context=shared_context,
            prompt_cache=prompt_cache,
        )
    raise WorkerExecutionError(f"unsupported_worker_role:{task.owner_role}")


def render_html_to_video(html_dir: Path, output_path: Path, *, fps: int = 30, sample_fractions=None,
                         min_chart_area=0, scheduler=None, task_id=None, priority=0) -> Path:
    """用 puppeteer-core + ffmpeg 将 HTML composition 渲染为 mp4。

    通过 scripts/html_to_video.js 逐帧截取 GSAP timeline 并编码。
    """
    from .bootstrap import repo_root

    fps = int(os.environ.get('MANIMIND_RENDER_FPS',str(fps))) if sample_fractions is None else fps
    if not 1 <= fps <= 60:
        raise WorkerExecutionError('html_render_fps_out_of_range')
    node_bin = _find_tool("node", "MANIMIND_NODE_PATH") or "node"
    script = repo_root() / "scripts" / "html_to_video.js"
    if not script.exists():
        raise WorkerExecutionError("html_to_video_script_not_found")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        node_bin,
        str(script),
        str(html_dir),
        str(output_path),
        "--fps", str(fps),
    ]
    profile = json.loads((repo_root()/'configs/visual-style.json').read_text(encoding='utf-8'))
    cmd.extend(['--width', str(profile['canvas']['width']), '--height', str(profile['canvas']['height'])])
    if sample_fractions is not None:cmd.extend(['--sample-fractions',','.join(str(value) for value in sample_fractions)])
    if min_chart_area:cmd.extend(['--min-chart-area',str(min_chart_area)])
    from contextlib import nullcontext
    from .performance import render_allocation, render_environment
    from .execution_control import run_logged_process
    slot = scheduler.slot('html',task_id or output_path.stem,priority=priority,
                          phase='preflight' if sample_fractions else 'render') if scheduler else nullcontext(render_allocation(1)['threads_per_worker'])
    with slot as threads:
        env = render_environment(threads)
        if task_id:env['MANIMIND_RENDER_TASK_ID'] = task_id
        output_path.with_suffix('.render.json').unlink(missing_ok=True)
        result = run_logged_process(cmd,env=env,log_path=output_path.with_suffix('.process.log'),
            progress_label='关键帧预检' if sample_fractions else 'HTML 渲染',progress_task=task_id,
            timeout=int(os.environ.get('MANIMIND_HTML_RENDER_TIMEOUT','1200')))
        report = output_path.with_suffix('.render.json')
        frames = json.loads(report.read_text(encoding='utf-8')).get('total_frames',0) if report.is_file() else 0
        if scheduler:scheduler.observe(result,kind='preflight' if sample_fractions else 'html',frames=frames)
    if result.returncode != 0:
        from .execution_control import redact_log
        error = WorkerExecutionError(
            f"html_render_failed: exit={result.returncode}\n"
            +'stdout:\n'+redact_log(result.stdout or '')[-500:]+'\nstderr:\n'+redact_log(result.stderr or '')[-1500:]
        )
        browser = json.loads(report.read_text(encoding='utf-8')) if report.is_file() else {}
        error.quality_diagnostic = {'stage':browser.get('failed_stage','browser_load'),
            'render_report':str(report.resolve()), 'log_path':str(output_path.with_suffix('.process.log').resolve()),
            'issues':browser.get('errors',[]), 'chart_area_fraction':browser.get('chart_area_fraction'),
            'minimum_chart_area_fraction':min_chart_area}
        raise error
    if not output_path.exists():
        raise WorkerExecutionError("html_render_no_output")
    return output_path
