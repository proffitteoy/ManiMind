"""Untimed visual drafts prepared remotely while the original audio job runs."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import copy_context
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
from urllib.parse import urlsplit
import xml.etree.ElementTree as ET

from .artifact_store import output_path_for_key, read_project_output, write_json, write_project_output
from .execution_control import digest


def enabled() -> bool:
    return os.environ.get('MANIMIND_VISUAL_PREPARATION', '1').strip().lower() in {'1', 'true', 'yes', 'on'}


def _bindings(plan) -> dict:
    from .production_assets import visual_bindings
    from .production_quality import source_fingerprint
    from .prompt_system import RECIPE_SKILLS, SKILL_DIR
    root = Path(__file__).resolve().parents[2]
    paths = [Path(__file__), root/'src/manimind/prompt_system.py', root/'src/manimind/contract_store.py',
             root/'resources/prompts/roles/coordinator.md',
             output_path_for_key(plan, 'unused', plan.project_id+'.narration.script')]
    paths += list((root/'resources/prompts').rglob('*.md'))
    for name in RECIPE_SKILLS['visual-preparation']:
        paths += [path for path in (SKILL_DIR/name).rglob('*') if path.is_file()]
    return {'project_id': plan.project_id, 'source_sha256': source_fingerprint(plan),
            'visual_bindings': visual_bindings(),
            'files': {str(path.resolve()): hashlib.sha256(path.read_bytes()).hexdigest() for path in paths}}


def read_preparation(plan) -> dict:
    """Read optional drafts without generation, migration or accepting stale files."""
    try:
        pointer = read_project_output(plan, 'visual.preparation')
        if not pointer:
            return {}
        path = Path(pointer['path']).resolve()
        sessions = Path(plan.runtime_layout.session_context_root).resolve()
        if not path.is_relative_to(sessions) or hashlib.sha256(path.read_bytes()).hexdigest() != pointer['sha256']:
            return {}
        result = json.loads(path.read_text(encoding='utf-8'))
        if result['binding'] != _bindings(plan) or result.get('status') != 'draft':
            return {}
        for name, expected in result['files'].items():
            source = Path(name).resolve()
            if not source.is_relative_to(path.parent) or hashlib.sha256(source.read_bytes()).hexdigest() != expected:
                return {}
        return {**result, 'reference': pointer}
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def input_files(plan) -> dict:
    result = read_preparation(plan)
    if not result:
        return {}
    pointer = output_path_for_key(plan, 'unused', plan.project_id+'.visual.preparation')
    return {str(pointer): hashlib.sha256(pointer.read_bytes()).hexdigest(),
            result['reference']['path']: result['reference']['sha256'], **result['files']}


def reference(plan, entry=None) -> dict:
    """Give planners the outline and workers only overlapping code/asset drafts."""
    result = read_preparation(plan)
    if not result:
        return {}
    units = result['units']
    if entry is not None:
        spans = entry.get('text_spans', [])
        units = [unit for unit in units if unit['renderer'] == entry.get('modality', entry.get('renderer'))
                 and any(span['start_char'] < unit['end_char'] and span['end_char'] > unit['start_char'] for span in spans)]
    return {'scope': 'untimed_reference_only; adapt to the formal measured shots, never reuse media or approvals',
            'reference': result['reference'],
            'units': [{**{key: unit[key] for key in ('segment_id', 'start_char', 'end_char', 'renderer', 'visual_plan')},
                       'assets': [{**asset, **({'svg': Path(asset['path']).read_text(encoding='utf-8')} if entry is not None else {})}
                                  for asset in unit['assets']],
                       **({'code_draft': Path(unit['code_path']).read_text(encoding='utf-8')} if entry is not None else {})}
                      for unit in units]}


def prepare(plan, session_id):
    from . import role_executor
    from .bootstrap import sanitize_identifier
    from .context_assembly import PromptSectionCache
    from .models import PipelineStage
    from .prompt_system import PromptRecipe, visual_reference_context

    authorization = (plan.production_context or {}).get('active_work', {}).get('visual_preparation', {})
    if not authorization.get('enabled'):
        raise ValueError('visual_preparation_not_authorized')
    cached = read_preparation(plan)
    if cached:
        return cached
    binding = _bindings(plan)
    folder = Path(plan.runtime_layout.session_context_root)/sanitize_identifier(session_id)/'visual-preparation'/digest(binding)
    if (folder/'result.json').exists():
        raise ValueError('visual_preparation_cache_changed')
    script = read_project_output(plan, 'narration.script')
    rows = script['script_outline']
    if ''.join(row['narration'] for row in rows) != script['full_narration']:
        raise ValueError('visual_preparation_script_coverage_invalid')
    cfg = role_executor.load_llm_runtime_config()
    route = cfg.route_for_role('coordinator')
    host = urlsplit(route.base_url).hostname or ''
    loopback = host.lower() in {'localhost', '0.0.0.0', '::'}
    try:
        loopback = loopback or ipaddress.ip_address(host).is_loopback
    except ValueError:
        pass
    if route.wire_api != 'codex_cli' and (not host or loopback):
        raise ValueError('visual_preparation_requires_remote_model')

    def validate(value):
        if not isinstance(value, dict) or set(value) != {'units'}:
            raise ValueError('visual_preparation_untimed_draft_required')
        units = value.get('units')
        if (not isinstance(units, list) or any(not isinstance(unit, dict) for unit in units)
                or [unit.get('segment_id') for unit in units] != [row['segment_id'] for row in rows]):
            raise ValueError('visual_preparation_segment_coverage_required')
        for unit in units:
            if (set(unit) != {'segment_id', 'renderer', 'visual_plan', 'code_draft', 'assets'}
                    or unit['renderer'] not in {'html', 'manim', 'svg'}
                    or any(not isinstance(unit[key], str) or not unit[key].strip() for key in ('visual_plan', 'code_draft'))
                    or not isinstance(unit['assets'], list)):
                raise ValueError('visual_preparation_untimed_draft_required')
            ids = set()
            for asset in unit['assets']:
                if (not isinstance(asset, dict) or set(asset) != {'id', 'svg'}
                        or not isinstance(asset['id'], str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', asset['id'])
                        or asset['id'] in ids or not isinstance(asset['svg'], str)):
                    raise ValueError('visual_preparation_asset_invalid')
                try:
                    if ET.fromstring(asset['svg']).tag.rsplit('}', 1)[-1] != 'svg':
                        raise ValueError('visual_preparation_svg_required')
                except ET.ParseError as error:
                    raise ValueError('visual_preparation_svg_invalid') from error
                ids.add(asset['id'])
        return value

    recipe = PromptRecipe('visual-preparation', '为已确认原稿提前准备画面', '未测时的画面方案、代码草稿和SVG素材',
        '原稿只读，不审核、删改或复述原稿。逐段准备画面意图、建议媒介及可供后续worker改编的代码草稿。'
        '可生成SVG素材字符串；无素材时assets=[]。只返回文本，不调用工具、本地ASR、浏览器、Manim或FFmpeg。'
        '尚无录音时轴，不给镜头秒数、采样范围或正式分镜。代码中需要时长的地方用待替换参数，正式worker按实测音频适配。',
        '只输出JSON，units按输入blocks顺序覆盖全部segment_id，每项仅含segment_id、renderer=html|manim|svg、'
        'visual_plan、code_draft、assets=[{id,svg}]。不返回narration、时间、审核结论、媒体或批准。')
    value, _ = role_executor.call_json_role(cfg=cfg, plan=plan, session_id=session_id, role_id='coordinator',
        stage=PipelineStage.PLAN, task_id='plan.visual-preparation', recipe=recipe,
        payload={'project_id': plan.project_id, 'audience': plan.source_bundle.audience,
                 'full_text': script['full_narration'], 'blocks': rows,
                 'visual_references': visual_reference_context(),
                 'formula_catalog': read_project_output(plan, 'formula.catalog').get('items', [])},
        prompt_cache=PromptSectionCache(), validate=validate)
    validate(value)
    if binding != _bindings(plan):
        raise ValueError('visual_preparation_inputs_changed')
    units, files, cursor = [], {}, 0
    for index, (unit, row) in enumerate(zip(value['units'], rows)):
        local = folder/f'unit-{index+1:03d}'
        local.mkdir(parents=True, exist_ok=True)
        code = local/('draft.'+{'html':'html', 'manim':'py', 'svg':'svg'}[unit['renderer']])
        code.write_text(unit['code_draft'], encoding='utf-8')
        assets = []
        for asset in unit['assets']:
            path = local/'assets'/(asset['id']+'.svg')
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(asset['svg'], encoding='utf-8')
            assets.append({'id': asset['id'], 'path': str(path.resolve())})
        for path in (code, *(Path(asset['path']) for asset in assets)):
            files[str(path.resolve())] = hashlib.sha256(path.read_bytes()).hexdigest()
        end = cursor+len(row['narration'])
        units.append({'segment_id': unit['segment_id'], 'renderer': unit['renderer'], 'visual_plan': unit['visual_plan'],
                      'start_char': cursor, 'end_char': end, 'code_path': str(code.resolve()), 'assets': assets})
        cursor = end
    result = {'binding': binding, 'status': 'draft', 'units': units, 'files': files,
              'writer': 'audio-stage remote visual preparation', 'consumers': ['storyboard', 'media workers'],
              'lifecycle': 'until manuscript, sources, visual rules or preparation implementation change',
              'authority': 'reference only; no measured timeline, rendering or content approval'}
    write_json(folder/'result.json', result)
    write_project_output(plan, 'visual.preparation', {'path': str((folder/'result.json').resolve()),
        'sha256': hashlib.sha256((folder/'result.json').read_bytes()).hexdigest()})
    return result


@contextmanager
def during_audio(plan, session_id):
    """Overlap only remote preparation; leave the original TTS/ASR calls intact."""
    authorization = (plan.production_context or {}).get('active_work', {}).get('visual_preparation', {})
    if not authorization.get('enabled'):
        yield
        return
    from .runtime_store import log_progress
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(copy_context().run, prepare, plan, session_id)
        try:
            yield
        finally:
            try:
                pending.result()
            except Exception as error:
                log_progress(session_id, 'visual-preparation', '画面准备暂未完成，保留原配音流程：'+str(error))
