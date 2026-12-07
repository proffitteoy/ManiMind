"""固定卡片墙的母版与审核；保留历史swiss_*协议名，不参与改写旁白。"""
from __future__ import annotations

import hashlib
import html
import json
import math
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[2]
SKILL = ROOT / 'resources/skills/html-animation'
CHART_TYPES = [f'builtin:{name}' for name in (
    'counter', 'bars', 'line', 'timeline', 'cycle', 'flow', 'comparison',
    'matrix', 'nested', 'layers', 'geometry', 'scatter')]
KEY_FRACTIONS = (.02, .5, .75, .96)
COMPOSITIONS = {
    'card': {'required':('cardFrame','cardInner'), 'use':'单对象的图形与属性，金框只包对象卡'},
    'workbench': {'required':('mini',), 'use':'开放桌面上的多个对象，移动、变换或对比'},
    'filter': {'required':('mini','tpl-filter','fbtn'), 'use':'保留同一批样本，用条件筛选并突出命中对象'},
    'document': {'required':('tpl-doc','oli'), 'use':'对象汇聚为文档，分层写入结果，配合便笺和手写'},
    'wall': {'required':('tpl-wall','slot','sc'), 'use':'对象逐个收纳，展示集合、分类或积累'},
    'diagram': {'required':(), 'use':'开放画布上的图解，适合点云、关系和坐标图'},
}


def _component_css(template: str) -> str:
    """Reuse original rules, aliasing content IDs into scoped component classes."""
    ids = {'ribbon','counter','paperFly','flash','burst','db','bigcard','motto',
           'minis','filter','doc','goldZone','goldw','pen','sticky','wall','anan','finalStamp'}
    classes = {'cardFrame','cardInner','cardHead','cardArt','cardName','shine',
               'attr','cardTags','ctag','mini','fbtn','oli','slot','sc'}
    styles = re.sub(r'/\*.*?\*/', '', re.search(r'<style>(.*?)</style>',template,re.S)[1],flags=re.S)
    rules = []
    for selectors, body in re.findall(r'([^{}]+)\{([^{}]*)\}',styles):
        selected = []
        for selector in selectors.strip().split(','):
            selector = selector.strip()
            first = re.match(r'([.#])([\w-]+)',selector)
            if not first or first[2] not in (ids if first[1]=='#' else classes):
                continue
            selector = re.sub(r'#([\w-]+)',lambda m:'.tpl-'+m[1],selector)
            selected.append('#shot-content '+selector)
        if selected:
            rules.append(','.join(selected)+'{'+body+'}')
    return '\n'.join(rules)+'\n'+(SKILL/'references/components.css').read_text(encoding='utf-8')


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def title_only_slots(repair: dict, parent: bytes) -> str:
    """Validate a structured title edit against the complete current slots file."""
    required = {'kind', 'shot_id', 'base_candidate_sha256', 'changes'}
    if (not isinstance(repair, dict) or not required <= repair.keys()
            or repair.keys() - required - {'reason'} or repair['kind'] != 'title_only'
            or not isinstance(repair['shot_id'], str) or not repair['shot_id']
            or not isinstance(repair['changes'], dict) or set(repair['changes']) != {'title'}
            or not isinstance(repair['changes']['title'], str) or not repair['changes']['title'].strip()):
        raise ValueError('title_only_fields_invalid')
    if hashlib.sha256(parent).hexdigest() != repair['base_candidate_sha256']:
        raise ValueError('title_only_parent_changed')
    text = parent.decode('utf-8-sig')
    slots = json.loads(text)
    if not isinstance(slots, dict) or not all(isinstance(slots.get(k), str) for k in ('css', 'markup', 'cue_code')):
        raise ValueError('title_only_complete_slots_required')
    return text


def skill_context(chart_type: str | None = None) -> dict:
    """提供固定风格、组件实际 CSS；不把整页母版交给模型重写。"""
    source = json.loads((SKILL/'SOURCE.json').read_text(encoding='utf-8'))
    if sha(SKILL/'assets/template.html') != source['template_sha256']:
        raise ValueError('swiss_upstream_template_not_pristine')
    source = {name:source[name] for name in (
        'repository', 'commit', 'upstream_path', 'style_id', 'template_sha256', 'license')}
    template = (SKILL/'assets/template.html').read_text(encoding='utf-8-sig')
    component_css = _component_css(template)
    context = {'source': source,
               'font_paths': {p.stem: str(p.resolve()) for p in sorted((SKILL/'fonts').glob('*.ttf'))},
               'references': {'component_css': component_css},
               'available_chart_types': CHART_TYPES, 'available_compositions':COMPOSITIONS}
    if chart_type and chart_type not in CHART_TYPES:
        raise ValueError('swiss_unknown_chart_type')
    return context


def validate_shot_plan(shots: list[dict], entries: list[dict], *, normalize=False) -> list[dict]:
    """Return validated copies; only new role responses may normalize known aliases.

    Archived plans and media receipts must already use canonical coordinates.
    """
    def fail(code, **detail):
        raise ValueError(code+':'+json.dumps(detail, ensure_ascii=False))

    if not isinstance(shots, list) or not shots or any(not isinstance(s, dict) for s in shots):
        fail('swiss_shot_plan_required', expected='非空镜头对象数组', received=shots)
    expected = {e['segment_id']: e for e in entries}
    # Independent shots retain their manuscript segment_ids as provenance. A
    # card-wall reply can repeat that source ID and the master WAV coordinates.
    # Only an exact, explicit shot_id binding permits converting those aliases;
    # never guess a parent from order, narration or a nearby time interval.
    bound = {e['shot_id']: e for e in entries if normalize and e.get('shot_id') == e['segment_id']}
    canonical = []
    for shot in shots:
        shot = dict(shot)
        ident = shot.get('shot_id')
        entry = bound.get(ident) if isinstance(ident,str) else None
        if entry and shot.get('segment_id') in [entry['segment_id'], *entry.get('segment_ids', [])]:
            shot['segment_id'] = entry['segment_id']
            span = entry.get('audio_timeline', {})
            rate = span.get('sample_rate')
            first, last = span.get('source_start_sample'), span.get('source_end_sample')
            start, stop = shot.get('start_seconds'), shot.get('end_seconds')
            if (type(rate) in (int, float) and rate > 0
                    and type(first) is int and type(last) is int and 0 <= first < last
                    and abs((last-first)/rate-entry['duration_seconds']) <= 1/rate
                    and type(start) in (int, float) and type(stop) in (int, float)
                    and abs(start-first/rate) <= .001 and abs(stop-last/rate) <= .001):
                shot.update(start_seconds=0, end_seconds=entry['duration_seconds'])
        canonical.append(shot)
    shots = canonical
    received = {s['segment_id'] for s in shots if isinstance(s.get('segment_id'), str)}
    if received != set(expected) or any(not isinstance(s.get('segment_id'), str) for s in shots):
        fail('swiss_segment_coverage_mismatch', missing_segment_ids=sorted(set(expected)-received),
             unexpected_segment_ids=sorted(received-set(expected)),
             invalid_segment_ids=[s.get('segment_id') for s in shots if not isinstance(s.get('segment_id'),str)],
             required='逐字使用输入 entries.segment_id；每个制作片段的秒数从0开始，不能使用原稿段落编号或全片秒数。')
    seen = set()
    for sid, entry in expected.items():
        duration = entry['duration_seconds']
        if type(duration) not in (int, float) or not math.isfinite(duration) or duration <= 0:
            fail('swiss_measured_duration_required', segment_id=sid, received=duration, expected='正数实测时长')
        end = 0
        for shot in [s for s in shots if s.get('segment_id') == sid]:
            ident = shot.get('shot_id', '')
            duplicate = isinstance(ident,str) and ident in seen
            if not isinstance(ident,str) or not re.fullmatch(r'[a-zA-Z0-9_-]+', ident) or duplicate:
                fail('swiss_shot_id_invalid', segment_id=sid, shot_id=ident, duplicate=duplicate,
                     required='shot_id全局唯一且只含字母数字下划线短横线')
            seen.add(ident)
            start, stop = shot.get('start_seconds'), shot.get('end_seconds')
            if (type(start) not in (int, float) or type(stop) not in (int, float)
                    or not math.isfinite(start) or not math.isfinite(stop)
                    or abs(start-end) > .001 or stop <= start or stop > duration+.001):
                fail('swiss_shot_timing_invalid', shot_id=ident, segment_id=sid, expected_start_seconds=end,
                     received_start_seconds=start, received_end_seconds=stop, duration_seconds=duration,
                     required='使用片段内秒数，从0开始连续覆盖duration_seconds。')
            length = stop-start
            if length > 45.001 or (duration >= 15 and length < 14.999):
                fail('swiss_shot_duration_outside_15_45', shot_id=ident, segment_id=sid,
                     received_seconds=length, min_seconds=15 if duration>=15 else duration, max_seconds=45)
            end = stop
            if shot.get('chart_type') not in CHART_TYPES or shot.get('page_class') not in ('A', 'B'):
                fail('swiss_chart_selection_required', shot_id=ident, chart_type=shot.get('chart_type'),
                     allowed_chart_types=CHART_TYPES, page_class=shot.get('page_class'), allowed_page_classes=['A','B'])
            if not isinstance(shot.get('composition'),str) or shot['composition'] not in COMPOSITIONS:
                fail('swiss_composition_required', shot_id=ident, received=shot.get('composition'),
                     allowed=list(COMPOSITIONS))
            for field in ('title', 'selection_reason', 'source', 'narration_quote', 'visual_action'):
                if not isinstance(shot.get(field), str) or not shot[field].strip():
                    fail('swiss_shot_missing', shot_id=ident, field=field, received=shot.get(field), expected='非空字符串')
            if shot['narration_quote'] not in entry['narration']:
                fail('swiss_cue_quote_not_in_narration', shot_id=ident, segment_id=sid,
                     received_quote=shot['narration_quote'], expected_narration=entry['narration'])
        if abs(end-duration) > .001:
            fail('swiss_shot_coverage_incomplete', segment_id=sid, received_end_seconds=end,
                 expected_end_seconds=duration)
    return shots


def compose_shot(slots: dict, shot: dict) -> str:
    """复制固定模板，仅替换标记区；母版/引擎不交给模型重写。"""
    for name in ('css', 'markup', 'cue_code'):
        if not isinstance(slots.get(name), str) or not slots[name].strip():
            raise ValueError(f'swiss_slot_required:{name}')
    css, markup, cues = (slots[k] for k in ('css', 'markup', 'cue_code'))
    if re.search(r'</?(?:script|style|html|head|body|iframe|link)\b|\bon\w+\s*=|(?:https?:)?//', markup, re.I):
        # SVG's xmlns is metadata, not a network request.
        cleaned = re.sub(r'xmlns="http://www.w3.org/2000/svg"', '', markup)
        if re.search(r'</?(?:script|style|html|head|body|iframe|link)\b|\bon\w+\s*=|(?:https?:)?//', cleaned, re.I):
            raise ValueError('swiss_markup_outside_slot')
    if not all(re.search(rf'id=[\"\']{key}[\"\']', markup) for key in ('head', 'chart')):
        raise ValueError('swiss_head_and_chart_required')
    layer = re.sub(r'<!--[\s\S]*?-->', '', markup)
    chart = re.search(r'<[^>]+\bid=[\"\']chart[\"\'][^>]*>', layer)
    composition = shot.get('composition')
    if not isinstance(composition,str) or composition not in COMPOSITIONS:
        raise ValueError('swiss_composition_required')
    classes = {name for value in re.findall(r'\bclass=[\"\']([^\"\']*)[\"\']',layer) for name in value.split()}
    if composition=='card':
        inner = re.match(r'\s*(<[^>]+>)', layer[chart.end():]) if chart else None
        if (not chart or not re.search(r'class=[\"\'][^\"\']*\bcardFrame\b', chart[0])
                or not inner or not re.search(r'class=[\"\'][^\"\']*\bcardInner\b', inner[1])):
            raise ValueError('card_wall_components_required')
    elif not set(COMPOSITIONS[composition]['required']) <= classes:
        raise ValueError('swiss_composition_components_required:'+composition)
    elif chart and re.search(r'class=[\"\'][^\"\']*\bcardFrame\b',chart[0]):
        raise ValueError('swiss_composition_outer_frame_forbidden:'+composition)
    if re.search(r':root|(?:^|[,}\s])(?:body|html)\b|#(?:stage|cam|hud|introZ|chap|src)\b|@|</|url\(', css, re.I):
        raise ValueError('swiss_css_changes_chassis')
    # 检查JS标识符，而不是标签ID或口播注释里的单词（例如 s1-tick-1）。
    literal = r'//[^\n]*|/\*[\s\S]*?\*/|"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|`(?:\\.|[^`\\])*`'
    code = re.sub(literal, lambda m:' '.join(re.findall(r'\$\{(.*?)\}',m[0],re.S))
                  if m[0].startswith('`') else ' ', cues)
    if '</' in cues or re.search(r'\b(?:window|globalThis|document|performance|eval|Function|fetch|setTimeout|setInterval|requestAnimationFrame|tick|DUR|t0|paused|cues)\b|__timelines', code):
        raise ValueError('swiss_cue_changes_chassis')
    # All generated CSS selectors must stay inside the editable layer.
    for selector in re.findall(r'(?:^|})([^{}]+)\{', css):
        if any(not s.strip().startswith('#shot-content ') for s in selector.split(',')):
            raise ValueError('swiss_css_must_be_scoped')
    if re.search(r'\bid=[\"\'](?:stage|cam|hud|introZ|chap|src|shot-content)[\"\']', markup):
        raise ValueError('swiss_reserved_id')
    # Retain old nodes for existing cue selectors, but give the real heading one
    # owner. Worker-specific classes, letter reveals or dark text cannot hide it.
    heading = re.search(r'<[^>]+\bid=[\"\']head[\"\'][^>]*>', markup)
    title = '<div data-manimind-title role="heading" aria-level="2">'+html.escape(shot['title'])+'</div>'
    markup = markup[:heading.end()]+title+markup[heading.end():]
    document = (SKILL/'assets/template.html').read_text(encoding='utf-8-sig')
    # 保留所选卡片墙的原始CSS和底盘，只替换原片内容和专用cue。
    document = re.sub(r'<link\b[^>]*>', '', document)
    document = re.sub(r'<title>.*?</title>', '<title>'+html.escape(shot['title'])+'</title>', document)
    document = document.replace('</head>', '<link rel="stylesheet" href="fonts/fonts.css">'
                                '<style>'+_component_css(document)+'\n'+css+'</style></head>')
    marker = '  <div id="cam">'
    start = document.index(marker) + len(marker)
    end = document.index('\n  </div>', start)
    document = document[:start]+'\n<div id="shot-content">'+markup+'</div>'+document[end:]
    document = re.sub(r'const DUR=\d+;', f"const DUR={round((shot['end_seconds']-shot['start_seconds'])*1000)};", document)
    start = document.index('/* ── 生成：')
    end = document.rindex('</script>')
    note = f'// {shot["start_seconds"]:.3f}s segment time / 0s shot time: '+json.dumps(shot['narration_quote'], ensure_ascii=False)+'\n'
    scoped = "(function(){const root=document.querySelector('#shot-content');const $=s=>root.querySelector(s),$$=s=>root.querySelectorAll(s);\n"+cues+'\n})();\n'
    document = document[:start]+note+scoped+document[end:]
    # Shot IDs and source references belong to metadata, never corner overlays.
    document = re.sub(r'<div class="corner" id="(?:chap|src)">.*?</div>', '', document)
    document = re.sub(r'(<div id="hudrow"><span>).*?(</span>)',
                      lambda m:m[1]+html.escape(shot['title'])+m[2], document)
    bridge = (SKILL/'export-bridge.js').read_text(encoding='utf-8')
    profile = json.loads((ROOT/'configs/visual-style.json').read_text(encoding='utf-8'))
    bridge = bridge.replace('__MANIMIND_STYLE_PROFILE__', json.dumps(
        {key:profile[key] for key in ('colors','sizes_px')}, ensure_ascii=False))
    document = document.replace('/* ===== [不动] 时间轴引擎 ===== */', bridge+'\n/* ===== [不动] 时间轴引擎 ===== */')
    contract = """
window.__timelines={scene:{duration:()=>DUR/1000,seek(seconds){
  const target=Math.round(seconds*1000);
  if(target<window.__swissClock)throw Error('Card-wall seek must be monotonic; reload for earlier frames');
  while(window.__swissClock<target){window.__swissClock=Math.min(target,window.__swissClock+1000/60);tick(window.__swissClock);}
  tick(window.__swissClock);
}}};
"""
    # Long bibliographies need normal word spacing: the template's uppercase
    # tracking makes OCR read English titles as separate letters and can overlap
    # the chapter corner. Keep existing short-source exports byte-for-byte.
    source_style = ('<style>#src{text-transform:none;letter-spacing:normal;'
                    'max-width:calc(100% - 520px);white-space:normal;'
                    'line-height:1.3;text-align:right}</style>'
                    if len(shot['source']) > 80 else '')
    heading_style = ('<style>#shot-content #head{opacity:1!important;visibility:visible!important;'
        'font-size:0!important;width:max-content!important;max-width:1792px;box-sizing:border-box}'
        '#shot-content #head>:not([data-manimind-title]){display:none!important}'
        '#shot-content #head>[data-manimind-title]{display:block!important;opacity:1!important;'
        'visibility:visible!important;color:#F7ECD2!important;font-family:"ZCOOL KuaiLe","Microsoft YaHei",sans-serif!important;'
        f'font-size:{profile["sizes_px"]["title"]}px!important;line-height:1.2;letter-spacing:2px;white-space:nowrap'
        '}</style>')
    return document.replace('</body>', source_style+heading_style+'<script>'+contract+'</script></body>')


def require_swiss_evidence(entry: dict) -> None:
    """HTML 的旧自由生成产物不得冒充 skill 制作回执。"""
    meta = entry.get('metadata', {})
    if entry.get('worker_role') != 'html_worker' or meta.get('dispatch_decision') == 'skipped_by_plan':
        return
    receipt = meta.get('swiss_production')
    if not isinstance(receipt, dict) or receipt.get('version') != 1:
        raise ValueError('swiss_production_receipt_required')
    expected_style = skill_context()['source']['style_id']
    if receipt.get('style_id') != expected_style:
        raise ValueError('card_wall_style_receipt_required')
    if receipt.get('template_sha256') != sha(SKILL/'assets/template.html'):
        raise ValueError('swiss_template_changed')
    plan_path = Path(receipt['plan_path'])
    if sha(plan_path) != receipt.get('plan_sha256'):
        raise ValueError('swiss_shot_plan_changed')
    planned = json.loads(plan_path.read_text(encoding='utf-8'))
    validate_shot_plan(planned['shots'], planned['entries'])
    records = receipt.get('shots', [])
    if [r['shot_id'] for r in records] != [s['shot_id'] for s in planned['shots']]:
        raise ValueError('swiss_shot_evidence_incomplete')
    for shot, record in zip(planned['shots'], records):
        for font in (SKILL/'fonts').iterdir():
            if font.is_file():
                copied = Path(record['html_path']).parent/'fonts'/font.name
                if record['bindings'].get(str(copied.resolve())) != sha(font):
                    raise ValueError('card_wall_font_binding_required')
        for path, digest in record['bindings'].items():
            if sha(Path(path)) != digest:
                raise ValueError('swiss_shot_artifact_changed')
        slots = json.loads(Path(record['slots_path']).read_text(encoding='utf-8'))
        actual = Path(record['html_path']).read_text(encoding='utf-8')
        expected = compose_shot(slots, shot)
        if actual != expected:
            # Earlier exports embedded the complete, verbatim style JSON. The
            # bridge only consumes colors/sizes_px; accept that exact historical
            # serialization while still matching every other template byte.
            style_text = (ROOT/'configs/visual-style.json').read_text(encoding='utf-8')
            style = json.loads(style_text)
            marker = 'const exportProfile='+json.dumps(
                {key:style[key] for key in ('colors','sizes_px')}, ensure_ascii=False)+';'
            legacy = expected.replace(marker, 'const exportProfile='+style_text+';', 1)
            # This exact earlier bridge layout is part of existing version-1
            # receipts. Keep all other HTML bytes, bindings and QA checks exact.
            layouts = [expected, legacy] if marker in expected else [expected]
            caption_metadata = ("// This template has a 1920 x 1080 stage; independent captions use 192 px\n"
                "// and a 48 px bottom margin. Worker narration must stay above that band.\n"
                "document.querySelector('#shot-content').dataset.manimindCaptionTop = '840';\n")
            layouts += [page.replace(caption_metadata, '', 1) for page in layouts]
            layouts += [page.replace(':where(#shot-content #chart){position:absolute;inset:0}',
                '#shot-content #chart{position:absolute;left:64px;top:166px;width:1792px;height:660px}', 1)
                for page in layouts]
            if actual not in layouts:
                raise ValueError('swiss_template_bypassed')
        browser = json.loads(Path(record['browser_report']).read_text(encoding='utf-8'))
        if browser.get('errors') != [] or browser.get('source_sha256') != sha(Path(record['html_path'])):
            raise ValueError('swiss_browser_qa_failed')
        from .visual_quality import require_layout_quality
        require_layout_quality(browser)
        report = json.loads(Path(record['visual_report']).read_text(encoding='utf-8'))
        if (report.get('technical_status') not in (None, 'pass')
                or report.get('video_sha256') != sha(Path(record['video_path']))):
            raise ValueError('swiss_final_video_qa_failed')
        times = [s.get('time_seconds', -1) for s in report.get('samples', [])]
        duration = shot['end_seconds']-shot['start_seconds']
        tolerance=max(.08,1/report.get('fps',30)+.001)
        if len(set(times)) < 4 or any(not any(abs(t-duration*f) <= tolerance for t in times) for f in KEY_FRACTIONS):
            error=ValueError('swiss_four_key_frames_required')
            error.quality_diagnostic={'stage':'qa_sampling','shot_id':shot['shot_id'],
                'expected_frame_times':[duration*f for f in KEY_FRACTIONS],
                'actual_frame_times':times,'tolerance_seconds':tolerance}
            raise error


def require_swiss_review(checks: list[dict], evidence: list[dict]) -> None:
    expected = {s['shot_id'] for e in evidence for s in e.get('metadata', {}).get('swiss_production', {}).get('shots', [])}
    if not expected:
        return
    if not isinstance(checks, list) or len(checks) != len(expected) or {c.get('shot_id') for c in checks} != expected:
        raise ValueError('swiss_per_shot_review_required')
    for check in checks:
        for name in ('system', 'flatness', 'hierarchy', 'chart_match'):
            item = check.get(name, {})
            if not isinstance(item, dict) or item.get('status') != 'ok' or not str(item.get('evidence') or '').strip():
                raise ValueError(f'swiss_review_blocked:{check.get("shot_id")}:{name}')


def shot_review_evidence(evidence: list[dict]) -> list[dict]:
    """按实际文件重读证据；路径本身不能当作模型已经看过的内容。"""
    result = []
    for entry in evidence:
        receipt = entry.get('metadata', {}).get('swiss_production')
        if not receipt:
            continue
        planned = json.loads(Path(receipt['plan_path']).read_text(encoding='utf-8'))
        for shot, record in zip(planned['shots'], receipt['shots']):
            quality = json.loads(Path(record['visual_report']).read_text(encoding='utf-8'))
            duration = shot['end_seconds']-shot['start_seconds']
            samples = quality['samples']
            result.append({'shot':shot, 'template_sha256':receipt['template_sha256'],
                'browser':json.loads(Path(record['browser_report']).read_text(encoding='utf-8')),
                'actual_mp4_key_frames':[min(samples,key=lambda s:abs(s['time_seconds']-duration*f)) for f in KEY_FRACTIONS],
                'slots':json.loads(Path(record['slots_path']).read_text(encoding='utf-8')),
                'evidence_scope':'Source, browser geometry and actual MP4 OCR/palette. Images are local paths, not vision input.'})
    return result


def write_index(output_dir: Path, evidence: list[dict]) -> Path | None:
    rows = []
    for entry in evidence:
        receipt = entry.get('metadata', {}).get('swiss_production')
        if not receipt:
            continue
        plan = json.loads(Path(receipt['plan_path']).read_text(encoding='utf-8'))
        for shot, record in zip(plan['shots'], receipt['shots']):
            link = Path(record['html_path']).relative_to(output_dir).as_posix()
            rows.append(f'<tr><td>{html.escape(entry["segment_id"])}</td><td><a href="{link}">{html.escape(shot["title"])}</a></td><td>{shot["end_seconds"]-shot["start_seconds"]:.2f}s</td><td>{html.escape(shot["chart_type"])}</td><td>{shot["page_class"]}</td></tr>')
    if not rows:
        return None
    path = output_dir/'card-wall-index.html'
    path.write_text('<!doctype html><html lang="zh-CN"><meta charset="utf-8"><title>卡片墙镜头总览</title><style>body{background:#F0E5C8;color:#211F1C;margin:64px;font:24px sans-serif}table{width:100%;border-collapse:collapse;background:#FFFDF4;border:3px solid #E8B93A;border-radius:22px}td,th{padding:20px;border-bottom:1px solid #E5D6AC;text-align:left}a{color:#211F1C}h1{background:#211F1C;color:#F7ECD2;border-radius:8px;padding:20px}</style><h1>卡片墙镜头总览</h1><table><tr><th>章节</th><th>镜头</th><th>时长</th><th>图表</th><th>分类</th></tr>'+''.join(rows)+'</table></html>', encoding='utf-8')
    return path
