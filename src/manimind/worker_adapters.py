"""真实 worker 适配层：HTML / SVG / Manim。"""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
from typing import Any

from .llm_client import (
    LLMRequestError,
    generate_text_for_role,
    load_llm_runtime_config,
)
from .models import ExecutionTask, PipelineStage, ProjectPlan, SegmentSpec
from .prompt_system import (
    build_prompt_bundle,
    html_worker_recipe,
    manim_generate_recipe,
    manim_repair_recipe,
    svg_worker_recipe,
    visual_reference_context,
)
from .runtime_store import persist_context_packet
from .trace_store import LLMTrace, persist_llm_trace
from .visual_quality import inspect_video


def _quality_files(quality: dict[str, Any]) -> list[str]:
    return [quality["report_path"]] + [sample["path"] for sample in quality["samples"]]


def _safe_id(value: str) -> str:
    return re.sub(r"[^0-9A-Za-z_-]+", "-", value).strip("-").lower() or "segment"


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


def _ensure_html_document(text: str) -> str:
    candidate = _strip_markdown_fences(text)
    lowered = candidate.lower()
    if "<html" not in lowered or "<body" not in lowered:
        raise WorkerExecutionError("html_output_not_document")
    if "<!doctype html" not in lowered:
        raise WorkerExecutionError("html_missing_doctype")
    return candidate + ("\n" if not candidate.endswith("\n") else "")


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
    any_matches = sorted(
        media_dir.rglob("*.mp4"),
        key=lambda item: item.stat().st_mtime,
        reverse=True,
    )
    if any_matches:
        return any_matches[0]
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
) -> tuple[bool, str]:
    cmd = [
        manim_bin,
        f"-{quality}",
        str(scene_file),
        scene_class,
        "--media_dir",
        str(media_dir),
    ]
    profile = json.loads((Path(__file__).resolve().parents[2]/'configs/visual-style.json').read_text(encoding='utf-8'))
    width, height = profile['canvas']['width'], profile['canvas']['height']
    cmd.extend(['-r', f'{width},{height}'])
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
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        env=environment,
    )
    combined_log = f"{proc.stdout}\n{proc.stderr}"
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


class HtmlWorkerAdapter:
    from .execution_control import controlled_worker as _controlled_worker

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
        from .swiss_production import compose_shot, skill_context, validate_shot_plan, sha, SKILL, KEY_FRACTIONS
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
                subprocess.run([ffmpeg, '-y', '-f', 'concat', '-safe', '0', '-i', str(inputs), '-c', 'copy', str(video_path)],
                               capture_output=True, check=True, timeout=180)
            samples = [{**sample, 'shot_id':s['shot_id'], 'time_seconds':sample['time_seconds']+s['start_seconds']}
                       for s, r in zip(shots, results) for sample in r.metadata['visual_quality']['samples']]
            quality = {'version':2, 'status':'pass', 'video_sha256':sha(video_path), 'samples':samples,
                       'method':'each physical shot inspected in its actual MP4; segment assembled in the same order'}
            if len(results) > 1:
                quality = inspect_video(video_path, key_times=[s['start_seconds']+(s['end_seconds']-s['start_seconds'])*f
                    for s in shots for f in KEY_FRACTIONS])
            quality_path = video_path.with_suffix('.visual-quality.json')
            quality['report_path'] = str(quality_path.resolve())
            quality_path.write_text(json.dumps(quality, ensure_ascii=False, indent=2), encoding='utf-8')
            receipt = {'version':1, 'style_id':skill_context()['source']['style_id'],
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
        dependency = digest({'request':current_task()['identity'],
            'style_files':{str(p.relative_to(SKILL)):sha(p) for p in sorted(SKILL.rglob('*')) if p.is_file()}})
        if cache_path.exists():
            cached = json.loads(cache_path.read_text(encoding='utf-8'))
            if (cached.get('dependency') == dependency and all(Path(p).is_file() and sha(Path(p))==value
                    for p,value in cached['metadata']['shot_record']['bindings'].items())):
                return WorkerRunResult(task.owner_role,segment.id,cached['summary'],cached['artifact_files'],cached['metadata'])
        if shared_context.get('_target_shot') and shared_context['_target_shot'] != shot['shot_id']:
            record = shared_context.get('_existing_shots',{}).get(shot['shot_id'])
            if not record or not all(Path(p).is_file() and sha(Path(p))==value for p,value in record['bindings'].items()):
                raise WorkerExecutionError('unrelated_shot_changed_or_cache_missing:'+shot['shot_id'])
            quality = json.loads(Path(record['visual_report']).read_text(encoding='utf-8'))
            return WorkerRunResult(task.owner_role,segment.id,'Reused unchanged physical shot',list(record['bindings']),
                {'attempts':0,'visual_quality':quality,'shot_record':record,'cache_hit':True})
        html_path = out_dir / "index.html"
        shutil.copytree(SKILL/'fonts', out_dir/'fonts', dirs_exist_ok=True)

        payload = {
            "project_id": plan.project_id,
            "project_title": plan.title,
            "visual_references": skill_context(shot['chart_type']),
            "swiss_shot": shot,
            "visual_master": shared_context.get('visual_master'),
            "renderer_contract": "母版已有固定cue/tws引擎与导出桥接，不能注册新timeline；只填css/markup/cue_code，保持母版和底盘。",
            "repair_feedback": shared_context.get('_html_repair'),
            'current_source':shared_context.get('_previous_source'),
            "narrative_contract": shared_context.get("narrative_contract"),
            "audience": plan.source_bundle.audience,
            "style_refs": plan.source_bundle.style_refs,
            "style_guide": shared_context.get("style_guide"),
            "segment": segment.to_dict(),
            "task": task.to_dict(),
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
        cfg = load_llm_runtime_config()
        t0 = time.perf_counter()
        try:
            html_text, meta = generate_text_for_role(
                cfg=cfg,
                role_id=task.owner_role,
                instructions=bundle.system_prompt,
                prompt=bundle.user_prompt,
            )
        except LLMRequestError as exc:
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
                    retry_count=0,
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
                retry_count=0,
                failure_reason=None,
            ),
        )

        artifact_files = [str(html_path)] + [str(p) for p in sorted((out_dir/'fonts').iterdir()) if p.is_file()]
        video_path = out_dir / "scene.mp4"
        attempt = 2 if shared_context.get('_html_repair') is not None else 1
        (out_dir/f'attempt-{attempt}.reply.txt').write_text(html_text, encoding='utf-8')
        try:
            slots = json.loads(_strip_markdown_fences(html_text))
            slots_path = out_dir/'slots.json'
            slots_path.write_text(json.dumps(slots, ensure_ascii=False, indent=2), encoding='utf-8')
            html_path.write_text(compose_shot(slots, shot), encoding='utf-8')
            render_html_to_video(out_dir, video_path)
            artifact_files.append(str(video_path))
            visual_quality = inspect_video(video_path, key_times=[(shot['end_seconds']-shot['start_seconds'])*f for f in KEY_FRACTIONS])
            browser_report = video_path.with_suffix('.render.json')
            browser = json.loads(browser_report.read_text(encoding='utf-8'))
            if browser.get('errors') != [] or browser.get('chart_area_fraction',0) < .55:
                raise WorkerExecutionError('swiss_browser_or_chart_area_failed')
        except (RuntimeError, subprocess.SubprocessError, ValueError, FileNotFoundError) as exc:
            (out_dir/f'attempt-{attempt}.failure.json').write_text(json.dumps({'failure':str(exc)}, ensure_ascii=False), encoding='utf-8')
            if shared_context.get('_html_repair') is not None:
                raise WorkerExecutionError(f"html_render_or_visual_quality_failed:{exc}") from exc
            feedback = {'previous_slots':html_text,'failure':str(exc),
                'instruction':'依据实际失败修复JSON插槽。保持旁白、时长、图形含义及固定母版；减少同屏文字，遵守cue/tws契约。'}
            report = video_path.with_suffix('.visual-quality.json')
            if report.is_file():
                feedback['actual_frame_checks'] = json.loads(report.read_text(encoding='utf-8')).get('issues',[])
            return self.render(plan=plan,segment=segment,task=task,session_id=session_id,
                shared_context={**shared_context,'_html_repair':feedback},prompt_cache=prompt_cache)
        artifact_files.extend(_quality_files(visual_quality))
        artifact_files.extend([str(slots_path),str(browser_report)])
        shot_record = {'shot_id':shot['shot_id'], 'html_path':str(html_path.resolve()),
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
                "attempts":2 if shared_context.get('_html_repair') is not None else 1,
                "visual_quality": visual_quality,
                "shot_record": shot_record,
            },
        )


class SvgWorkerAdapter:
    from .execution_control import controlled_worker as _controlled_worker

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
            'current_source':shared_context.get('_previous_source'),
            "project_id": plan.project_id,
            "project_title": plan.title,
            "visual_references": visual_reference_context(),
            "visual_master": shared_context.get('visual_master'),
            "audience": plan.source_bundle.audience,
            "style_refs": plan.source_bundle.style_refs,
            "style_guide": shared_context.get("style_guide"),
            "narrative_contract": shared_context.get("narrative_contract"),
            "segment": segment.to_dict(),
            "task": task.to_dict(),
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
        try:
            svg_text, meta = generate_text_for_role(
                cfg=cfg,
                role_id=task.owner_role,
                instructions=bundle.system_prompt,
                prompt=bundle.user_prompt,
            )
        except LLMRequestError as exc:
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
                    retry_count=0,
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
                retry_count=0,
                failure_reason=None,
            ),
        )

        svg_path.write_text(_ensure_svg_document(svg_text), encoding="utf-8")
        duration = _storyboard_entry(shared_context,segment.id).get("duration_seconds",segment.estimated_seconds)
        from .swiss_production import SKILL
        profile = json.loads((SKILL.parents[2]/'configs/visual-style.json').read_text(encoding='utf-8'))
        shutil.copytree(SKILL/'fonts', out_dir/'fonts', dirs_exist_ok=True)
        wrapper = ("<!doctype html><html><head><meta charset='utf-8'><link rel='stylesheet' href='fonts/fonts.css'><style>html,body{margin:0;width:100%;height:100%;overflow:hidden;background:"
                   + profile['colors']['paper'] + ";color:" + profile['colors']['ink']
                   + ";font-family:'Microsoft YaHei',sans-serif}svg{width:100%;height:100%}</style></head><body>"
                   + svg_path.read_text(encoding="utf-8")
                   + "<script>const s=document.querySelector('svg');s.pauseAnimations();window.__timelines={svg:{duration:()=>"
                   + str(float(duration)) + ",seek:t=>{s.setCurrentTime(t);document.getAnimations().forEach(a=>{a.pause();a.currentTime=t*1000})}}};</script></body></html>")
        html_path = out_dir / "index.html"
        html_path.write_text(wrapper,encoding="utf-8")
        video_path = out_dir / "scene.mp4"
        render_html_to_video(out_dir,video_path)
        visual_quality = inspect_video(video_path)
        return WorkerRunResult(
            worker_role=task.owner_role,
            segment_id=segment.id,
            summary=f"SVG rendered: {segment.title}",
            artifact_files=[str(svg_path),str(html_path),str(video_path)] + _quality_files(visual_quality)
                + [str(p) for p in sorted((out_dir/'fonts').iterdir()) if p.is_file()],
            metadata={
                "worker": "svg",
                "visual_quality": visual_quality,
                "segment_id": segment.id,
                "title": segment.title,
                "llm_generation": meta,
            },
        )


class ManimWorkerAdapter:
    from .execution_control import controlled_worker as _controlled_worker

    def __init__(
        self,
        quality: str = "ql",
        timeout: int = 240,
        max_repair_rounds: int = 1,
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
            'current_source':shared_context.get('_previous_source'),
            "project_id": plan.project_id,
            "project_title": plan.title,
            "visual_references": visual_reference_context(),
            "visual_master": shared_context.get('visual_master'),
            "narrative_contract": shared_context.get("narrative_contract"),
            "audience": plan.source_bundle.audience,
            "style_refs": plan.source_bundle.style_refs,
            "style_guide": shared_context.get("style_guide"),
            "segment": segment.to_dict(),
            "task": task.to_dict(),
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
        manim_bin = _find_tool("manim", "MANIMIND_MANIM_PATH")
        if self.backend == "manimgl":
            from .bootstrap import repo_root

            local_bin = repo_root() / "manimgl_env" / ("Scripts" if os.name == "nt" else "bin")
            local_tool = local_bin / ("manimgl.exe" if os.name == "nt" else "manimgl")
            configured = os.environ.get("MANIMIND_MANIMGL_PATH", "").strip()
            manim_bin = (configured if configured else str(local_tool) if local_tool.is_file()
                         else _find_tool("manimgl", "MANIMIND_MANIMGL_PATH"))
        if not manim_bin:
            raise WorkerExecutionError("missing_manim_executable")

        scene_class = self._scene_class_name(segment)
        seg = _safe_id(segment.id)
        out_dir = Path(plan.runtime_layout.output_dir) / "manim" / seg
        out_dir.mkdir(parents=True, exist_ok=True)
        media_dir = out_dir / "media" / self.backend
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
        try:
            code, meta = generate_text_for_role(
                cfg=cfg,
                role_id=task.owner_role,
                instructions=bundle.system_prompt,
                prompt=bundle.user_prompt,
            )
        except LLMRequestError as exc:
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
                    retry_count=0,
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
                retry_count=0,
                failure_reason=None,
            ),
        )

        current_code = _strip_markdown_fences(code) + "\n"
        final_log = ""
        last_meta = meta

        for attempt in range(1, self.max_repair_rounds + 2):
            attempt_scene = out_dir / f"attempt_{attempt:03d}.py"
            attempt_log = out_dir / f"attempt_{attempt:03d}.log"
            attempt_scene.write_text(current_code, encoding="utf-8")

            try:
                _validate_scene_code(current_code, scene_class, backend=self.backend)
                success, render_log = _render_scene(
                    manim_bin=manim_bin,
                    scene_file=attempt_scene,
                    scene_class=scene_class,
                    quality=self.quality,
                    timeout=self.timeout,
                    media_dir=media_dir,
                    backend=self.backend,
                )
            except WorkerExecutionError as exc:
                success = False
                render_log = f"PRE_RENDER_VALIDATION_ERROR: {exc}"

            attempt_log.write_text(render_log, encoding="utf-8")
            final_log = render_log

            if success:
                source_mp4 = _locate_rendered_video(media_dir, scene_class)
                if source_mp4 is None:
                    raise WorkerExecutionError("manim_output_not_found")
                output_scene = out_dir / "scene.py"
                output_log = out_dir / "render.log"
                output_mp4 = out_dir / "scene.mp4"
                output_scene.write_text(current_code, encoding="utf-8")
                output_log.write_text(render_log, encoding="utf-8")
                shutil.copyfile(source_mp4, output_mp4)
                try:
                    visual_quality = inspect_video(output_mp4)
                except (RuntimeError, subprocess.SubprocessError, ValueError) as exc:
                    success = False
                    render_log = f"VISUAL_QUALITY_ERROR: {exc}; 修复实际帧文字负担、纸底色板与布局，不改旁白和数学含义。"
                    attempt_log.write_text(render_log,encoding='utf-8')
                    final_log = render_log
                if success:
                    return WorkerRunResult(
                        worker_role=task.owner_role, segment_id=segment.id,
                        summary=f"Manim rendered: {segment.title}",
                        artifact_files=[str(output_scene),str(output_mp4),str(output_log)] + _quality_files(visual_quality),
                        metadata={"worker":"manim","backend":self.backend,"segment_id":segment.id,
                            "title":segment.title,"scene_class":scene_class,"llm_generation":last_meta,
                            "attempts":attempt,"visual_quality":visual_quality})

            if attempt > self.max_repair_rounds:
                raise WorkerExecutionError(
                    f"manim_render_failed:{attempt_log}:{_classify_manim_error(render_log)}"
                )

            repair_payload = {
                **scene_payload,
                "previous_code": current_code,
                "render_log": render_log,
                "error_type": _classify_manim_error(render_log),
                "attempt": attempt,
            }
            repair_bundle = build_prompt_bundle(
                plan=plan,
                session_id=session_id,
                role_id=task.owner_role,
                stage=PipelineStage.DISPATCH,
                recipe=manim_repair_recipe(backend=self.backend),
                payload=repair_payload,
                cache=prompt_cache,
            )
            persist_context_packet(
                plan=plan,
                session_id=session_id,
                packet=repair_bundle.packet,
                prompt_sections=repair_bundle.prompt_sections,
            )
            repair_t0 = time.perf_counter()
            try:
                repaired_code, last_meta = generate_text_for_role(
                    cfg=cfg,
                    role_id=task.owner_role,
                    instructions=repair_bundle.system_prompt,
                    prompt=repair_bundle.user_prompt,
                )
            except LLMRequestError as exc:
                persist_llm_trace(
                    plan=plan,
                    session_id=session_id,
                    trace=LLMTrace(
                        trace_id=f"{task.id}-repair-{attempt}-{int(time.time() * 1000)}",
                        role_id=task.owner_role,
                        stage=PipelineStage.DISPATCH.value,
                        task_id=task.id,
                        timestamp=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                        input_context_keys=_context_keys_from_packet(repair_bundle.packet),
                        prompt_sections=repair_bundle.prompt_sections,
                        model_route="worker",
                        model_output_excerpt=str(exc)[:2000],
                        parsed_output_keys=[],
                        schema_validation="n/a",
                        artifact_files=[],
                        render_command=None,
                        render_exit_code=None,
                        duration_ms=int((time.perf_counter() - repair_t0) * 1000),
                        token_usage=exc.metadata.get('usage'),
                        request_metrics=exc.metadata,
                        retry_count=attempt,
                        failure_reason=f"worker_output_invalid:{exc}",
                    ),
                )
                raise WorkerExecutionError(f"manim_repair_failed:{exc}") from exc
            persist_llm_trace(
                plan=plan,
                session_id=session_id,
                trace=LLMTrace(
                    trace_id=f"{task.id}-repair-{attempt}-{int(time.time() * 1000)}",
                    role_id=task.owner_role,
                    stage=PipelineStage.DISPATCH.value,
                    task_id=task.id,
                    timestamp=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    input_context_keys=_context_keys_from_packet(repair_bundle.packet),
                    prompt_sections=repair_bundle.prompt_sections,
                    model_route=str(last_meta.get("route") or "worker"),
                    model_output_excerpt=repaired_code[:2000],
                    parsed_output_keys=[],
                    schema_validation="n/a",
                    artifact_files=[],
                    render_command=None,
                    render_exit_code=None,
                    duration_ms=int((time.perf_counter() - repair_t0) * 1000),
                    token_usage=last_meta.get('token_usage'),
                    request_metrics=last_meta.get('request'),
                    retry_count=attempt,
                    failure_reason=None,
                ),
            )
            current_code = _strip_markdown_fences(repaired_code) + "\n"

        raise WorkerExecutionError("manim_repair_loop_unreachable")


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


def render_html_to_video(html_dir: Path, output_path: Path, *, fps: int = 30) -> Path:
    """用 puppeteer-core + ffmpeg 将 HTML composition 渲染为 mp4。

    通过 scripts/html_to_video.js 逐帧截取 GSAP timeline 并编码。
    """
    from .bootstrap import repo_root

    fps = int(os.environ.get('MANIMIND_RENDER_FPS',str(fps)))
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
    result = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=int(os.environ.get('MANIMIND_HTML_RENDER_TIMEOUT','1200')),
    )
    if result.returncode != 0:
        raise WorkerExecutionError(
            f"html_render_failed: exit={result.returncode} stderr={result.stderr[:800]}"
        )
    if not output_path.exists():
        raise WorkerExecutionError("html_render_no_output")
    return output_path
