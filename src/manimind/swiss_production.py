"""固定卡片墙的母版与审核；保留历史swiss_*协议名，不参与改写旁白。"""
from __future__ import annotations

import hashlib
import html
from html.parser import HTMLParser
import json
import math
from pathlib import Path
import re

import tinycss2

ROOT = Path(__file__).resolve().parents[2]
SKILL = ROOT / 'resources/skills/html-animation'
CHART_TYPES = [f'builtin:{name}' for name in (
    'counter', 'bars', 'line', 'timeline', 'cycle', 'flow', 'comparison',
    'matrix', 'nested', 'layers', 'geometry', 'scatter')]
KEY_FRACTIONS = (.02, .5, .75, .96)
CONTRACT_VERSION = 2
COMPILER = 'card-wall-slots-v2'
STYLE_ID = 'ai-animation-card-wall-v1'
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


def compilation_contract() -> dict:
    """Freeze compilation inputs so approved media do not follow live assets."""
    template = (SKILL/'assets/template.html').read_text(encoding='utf-8-sig')
    source = skill_context()['source']
    return {'version': CONTRACT_VERSION, 'compiler': COMPILER, 'style_id': source['style_id'],
            'template_sha256': source['template_sha256'], 'template': template,
            'component_css': _component_css(template),
            'export_bridge': (SKILL/'export-bridge.js').read_text(encoding='utf-8'),
            'visual_style_text': (ROOT/'configs/visual-style.json').read_text(encoding='utf-8'),
            'fonts': {p.name:sha(p) for p in sorted((SKILL/'fonts').iterdir()) if p.is_file()}}


def _validate_css(css: str, *, legacy=False) -> None:
    """Parse rules before checking scope; commas inside functions are not lists."""
    if legacy:
        # Archived v1 pages were admitted with this exact selector contract.
        if re.search(r':root|(?:^|[,}\s])(?:body|html)\b|#(?:stage|cam|hud|introZ|chap|src)\b|@|</|url\(', css, re.I):
            raise ValueError('swiss_css_changes_chassis')
        if any(not part.strip().startswith('#shot-content ')
               for match in re.finditer(r'(?:^|})([^{}]+)\{', css) for part in match[1].split(',')):
            raise ValueError('swiss_css_must_be_scoped')
        return
    line_offsets = [0]
    for line in css.splitlines(keepends=True):
        line_offsets.append(line_offsets[-1]+len(line))
    def position(token):
        return line_offsets[token.source_line-1]+token.source_column-1
    def check_tokens(tokens, *, selector=False):
        previous = None
        for token in tokens:
            if token.type == 'error':
                raise ValueError('swiss_css_invalid:'+token.message)
            if token.type in {'url', 'at-keyword'} or token.type=='function' and token.lower_name=='url':
                raise ValueError('swiss_css_changes_chassis')
            if selector and (token.type=='hash' and token.value in {'stage','cam','hud','introZ','chap','src'}
                    or token.type=='ident' and token.lower_value in {'body','html'}
                        and not (previous and previous.type=='literal' and previous.value=='.')
                    or token.type=='ident' and token.lower_value=='root'
                        and previous and previous.type=='literal' and previous.value==':'):
                raise ValueError('swiss_css_changes_chassis')
            if token.type=='function':
                check_tokens(token.arguments, selector=selector)
            elif token.type in {'() block','[] block','{} block'}:
                check_tokens(token.content)
            if token.type!='comment':
                previous = token
    if '</' in css:
        raise ValueError('swiss_css_changes_chassis')
    issues = []
    for rule in tinycss2.parse_stylesheet(css, skip_comments=True, skip_whitespace=True):
        if rule.type=='error':
            raise ValueError('swiss_css_invalid:'+rule.message)
        if rule.type!='qualified-rule':
            raise ValueError('swiss_css_changes_chassis')
        check_tokens(rule.prelude, selector=True)
        for declaration in tinycss2.parse_declaration_list(rule.content, skip_comments=True, skip_whitespace=True):
            if declaration.type!='declaration':
                raise ValueError('swiss_css_invalid:declaration_required')
            check_tokens(declaration.value)
        parts, part = [], []
        for token in rule.prelude:
            if token.type=='literal' and token.value==',':
                parts.append((part,position(token)))
                part = []
            else:
                part.append(token)
        brace = position(rule.content[0])-1 if rule.content else css.find('{',position(rule.prelude[-1]))
        parts.append((part,brace))
        for tokens, stop in parts:
            significant = [t for t in tokens if t.type not in {'whitespace','comment'}]
            first = significant[0] if significant else None
            index = tokens.index(first) if first is not None else -1
            tail = significant[1:]
            scoped = (first is not None and first.type=='hash' and first.value=='shot-content'
                      and index+1<len(tokens) and tokens[index+1].type=='whitespace'
                      and tail and not (tail[0].type=='literal' and tail[0].value in {'+','~','|'}))
            if not scoped:
                begin = position(first) if first is not None else position(rule)
                selector = css[begin:stop].rstrip()
                issues.append({'field':'css','json_path':'$.css','selector':selector,
                    'actual':selector,'expected':'#shot-content '+selector,
                    'field_offset':begin,'field_end_offset':begin+len(selector),
                    'field_line':css.count('\n',0,begin)+1})
    if issues:
        error = ValueError('swiss_css_must_be_scoped')
        error.quality_diagnostic = {'stage':'source_check','field':'css','json_path':'$.css',
            'issue_count':len(issues),'issues':issues,
            'next_step':'仅修改 $.css 中列出的选择器，使每个从 #shot-content 的后代开始；'
                        '用 read_source(field="css") 读取并以当前 SHA 做唯一片段补丁。'}
        raise error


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
               'available_chart_types': CHART_TYPES, 'available_compositions':COMPOSITIONS,
               'slot_contract': {
                   'fields': {'css': '非空、仅以 #shot-content 后代选择器作用于内容的 CSS',
                              'markup': 'HTML 片段内必须有真实元素 id="head" 与 id="chart"；不是 JSON 顶层键',
                              'cue_code': '非空 JS；使用母版 on/tws 与局部 $/$$，不改写全局引擎或注册 timeline'},
                   'cue_api': {'schedule': 'on(time_ms, () => { /* 当前镜头动作 */ });',
                               'tween': 'tws.push({t:start_ms,d:duration_ms,f:p=>{/* p 从0到1 */},e:eo});',
                               'easing': 'eo、ei、eio 由母版提供；时间单位都是毫秒。',
                               'selectors': '$ 和 $$ 只在 #shot-content 内查询。',
                               'forbidden': 'window/globalThis/document/performance/eval/Function/fetch/setTimeout/setInterval/requestAnimationFrame/tick/DUR/t0/paused/cues/__timelines；不得输出 script/style/html/head/body 标签。'},
                   'required_markup': '<div id="head"></div><div id="chart">当前镜头图形</div>',
                   'composition': 'chart 元素及其内部组件须满足当前 swiss_shot.composition 的 required 类名',
                   'tools': '优先 write_slots(css, markup, cue_code)；局部修改用 patch_source(field="markup"/"css"/"cue_code", old, new)，不自行编码 JSON。'}}
    if chart_type and chart_type not in CHART_TYPES:
        raise ValueError('swiss_unknown_chart_type')
    return context


def shot_plan_contract() -> dict:
    fields=('shot_id','segment_id','start_seconds','end_seconds','chart_type','page_class',
            'composition','title','selection_reason','source','narration_quote','visual_action')
    properties={name:{'type':'string','minLength':1} for name in fields}
    properties.update(start_seconds={'type':'number','minimum':0},end_seconds={'type':'number','minimum':0},
        chart_type={'type':'string','enum':list(CHART_TYPES)},
        page_class={'type':'string','enum':['A','B']},composition={'type':'string','enum':list(COMPOSITIONS)})
    return {'type':'object','required':['swiss_shots'],'properties':{'swiss_shots':{
        'type':'array','minItems':1,'items':{'type':'object','required':list(fields),'properties':properties}}},
        'description':'每镜逐字使用输入 entries.segment_id，使用片段内秒数，从0连续覆盖实测时长；'
            '每镜最长45秒，片段不少于15秒时每镜至少15秒。narration_quote 必须逐字取自当前 entry.narration，'
            '保留原始 LaTeX。source 说明当前讲稿或输入已有证据，不捏造来源。不得改写正文或声音。'}


def validate_shot_plan(shots: list[dict], entries: list[dict], *, normalize=False) -> list[dict]:
    """Return validated copies; only new role responses may normalize known aliases.

    Archived plans and media receipts must already use canonical coordinates.
    """
    contract=shot_plan_contract()
    required=contract['properties']['swiss_shots']['items']['required']
    def fail(code, **detail):
        missing=[]
        for index,row in enumerate(shots if isinstance(shots,list) else []):
            if isinstance(row,dict):
                fields=[name for name in required if row.get(name) is None
                        or isinstance(row.get(name),str) and not row[name].strip()]
                if fields:
                    missing.append({'index':index,'shot_id':row.get('shot_id'),
                                    'segment_id':row.get('segment_id'),'fields':fields})
        detail.update(output_contract=contract,missing_fields_by_shot=missing)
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


def content_slots(value: dict, shot: dict) -> dict:
    """Compile content v3 into v2 slots; fixed headings/containers stay host-owned."""
    composition = shot.get('composition')
    if composition not in COMPOSITIONS:
        raise ValueError('swiss_composition_required')
    if 'html' in value:
        if not isinstance(value['html'],dict):
            raise ValueError('candidate_html_content_invalid')
        body = {k:v for k,v in value['html'].items() if v is not None}
        if set(body)-{'css','markup','cue_code'} or not isinstance(body.get('markup'),str):
            raise ValueError('candidate_html_content_invalid')
        css, markup, cues = body.get('css',''), body['markup'], body.get('cue_code','')
        parser = HTMLParser()
        def check_content_ids(tag,attrs):
            if any(name=='id' and value in {'head','chart'} for name,value in attrs):
                raise ValueError('candidate_html_shell_is_host_owned')
        parser.handle_starttag = parser.handle_startendtag = check_content_ids
        parser.feed(markup)
        parser.close()
        if not isinstance(css,str) or not isinstance(cues,str):
            raise ValueError('candidate_html_content_invalid')
    else:
        scene = value['math']
        if not isinstance(scene,dict) or set(scene)-{'objects','actions'} or not isinstance(scene.get('objects'),list):
            raise ValueError('candidate_math_scene_invalid')
        nodes, ids, initial, kinds, cues = [], set(), {}, {}, []
        def number(item,key,default):
            value = item.get(key)
            value = default if value is None else value
            if type(value) not in (int,float) or not math.isfinite(value):
                raise ValueError('candidate_math_number_invalid:'+key)
            return value
        def color(value):
            value = value or '#211F1C'
            if not isinstance(value,str) or not re.fullmatch(r'#[0-9a-fA-F]{3}(?:[0-9a-fA-F]{3})?',value):
                raise ValueError('candidate_math_color_invalid')
            return value
        for raw in scene['objects']:
            if not isinstance(raw,dict):
                raise ValueError('candidate_math_object_invalid')
            item = {k:v for k,v in raw.items() if v is not None}
            ident, kind = item.get('id'), item.get('kind')
            fields = {'label':{'text','size'},'formula':{'text','size'},'point':{'radius'},
                      'edge':{'x2','y2'},'table':{'rows','size'}}
            if kind in fields and set(item)-{'id','kind','x','y','color'}-fields[kind]:
                raise ValueError('candidate_math_object_fields_unsupported:'+str(kind))
            if not isinstance(ident,str) or not re.fullmatch(r'[A-Za-z][A-Za-z0-9_-]*',ident) or ident in ids:
                raise ValueError('candidate_math_object_id_invalid')
            if ident in {'head','chart','stage','cam','hud','introZ','chap','src','shot-content'}:
                raise ValueError('swiss_reserved_id')
            ids.add(ident)
            kinds[ident] = kind
            x,y = number(item,'x',0),number(item,'y',0)
            ink = color(item.get('color'))
            initial[ident] = [x,y]
            attrs = f'id="{ident}" transform="translate({x:g} {y:g})" fill="{ink}"'
            if kind in {'label','formula'}:
                text = item.get('text')
                if not isinstance(text,str) or not text or kind=='formula' and '\\' in text:
                    raise ValueError('candidate_formula_requires_unicode_or_local_code_extension')
                content = f'<text font-size="{number(item,"size",42):g}">{html.escape(text)}</text>'
            elif kind=='point':
                content = f'<circle r="{number(item,"radius",12):g}"/>'
            elif kind=='edge':
                content = (f'<path d="M0 0L{number(item,"x2",0)-x:g} {number(item,"y2",0)-y:g}" '
                           f'fill="none" stroke="{ink}" stroke-width="4" pathLength="1"/>')
            elif kind=='table':
                rows = item.get('rows')
                if not isinstance(rows,list) or not rows or any(not isinstance(row,list) or not row for row in rows):
                    raise ValueError('candidate_math_table_invalid')
                content = ''.join(f'<text x="{col*220}" y="{row*56}" font-size="{number(item,"size",32):g}">{html.escape(cell)}</text>'
                    for row,cells in enumerate(rows) for col,cell in enumerate(cells) if isinstance(cell,str))
                if any(not isinstance(cell,str) for cells in rows for cell in cells):
                    raise ValueError('candidate_math_table_cell_invalid')
            else:
                raise ValueError('candidate_math_object_unsupported:'+str(kind))
            nodes.append(f'<g {attrs}>{content}</g>')
        actions = scene.get('actions')
        actions = [] if actions is None else actions
        if not isinstance(actions,list) or any(not isinstance(raw,dict) for raw in actions):
            raise ValueError('candidate_math_actions_invalid')
        for raw in sorted(actions,key=lambda row:number(row,'at',0)):
            action = {k:v for k,v in raw.items() if v is not None}
            target, kind = action.get('target'), action.get('kind')
            if set(action)-{'kind','target','at','duration'}-({'x','y'} if kind=='move' else {'color'} if kind=='highlight' else set()):
                raise ValueError('candidate_math_action_fields_unsupported:'+str(kind))
            if target not in ids:
                raise ValueError('candidate_math_action_target_unknown')
            at,duration = number(action,'at',0),number(action,'duration',1)
            if at<0 or duration<0 or at+duration>shot['end_seconds']-shot['start_seconds']+.001:
                raise ValueError('candidate_math_action_outside_shot')
            selector = json.dumps('#'+target)
            if kind=='display':
                initial_code = f'$({selector}).style.opacity=0;'
                change = f'$({selector}).style.opacity=p;'
            elif kind=='highlight':
                initial_code = ''
                change = f'$({selector}).setAttribute("fill",{json.dumps(color(action.get("color")))});'
            elif kind=='move':
                initial_code = ''
                x,y = number(action,'x',initial[target][0]),number(action,'y',initial[target][1])
                a,b = initial[target]
                change = f'$({selector}).setAttribute("transform","translate("+({a:g}+({x-a:g})*p)+" "+({b:g}+({y-b:g})*p)+")");'
                initial[target] = [x,y]
            elif kind=='reveal':
                if kinds[target]!='edge':
                    raise ValueError('candidate_path_reveal_requires_edge')
                path = f'$({selector}).querySelector("path")'
                initial_code = path+'.style.strokeDasharray="1";'+path+'.style.strokeDashoffset="1";'
                change = path+'.style.strokeDashoffset=1-p;'
            else:
                raise ValueError('candidate_math_action_unsupported:'+str(kind))
            cues.append(initial_code+f'on({at*1000:g},()=>{{tws.push({{t:{at*1000:g},d:{max(1,duration*1000):g},e:eo,f:p=>{{{change}}}}});}});')
        markup = '<svg viewBox="0 0 1744 650" style="width:100%;height:100%">'+''.join(nodes)+'</svg>'
        css, cues = '', '\n'.join(cues)
    if composition=='card':
        content = '<div id="chart" class="cardFrame"><div class="cardInner">'+markup+'</div></div>'
    else:
        # Complex layouts may still use local markup; their chosen composition's
        # required components remain verified by compose_shot.
        classes = ' '.join(COMPOSITIONS[composition]['required'])
        content = '<div id="chart"><div class="'+classes+'">'+markup+'</div></div>'
    return {'css':'#shot-content #head{position:absolute;left:88px;top:72px}'
            ' #shot-content #chart{position:absolute;left:88px;top:270px;width:1744px;height:650px} '+css,
            'markup':'<div id="head"></div>'+content,
            'cue_code':cues or 'on(0,()=>{});'}


def compose_shot(slots: dict, shot: dict, *, contract: dict | None = None,
                 contract_version: int = CONTRACT_VERSION) -> str:
    """复制固定模板，仅替换标记区；母版/引擎不交给模型重写。"""
    for name in ('css', 'markup', 'cue_code'):
        if not isinstance(slots.get(name), str) or not slots[name].strip():
            raise ValueError(f'swiss_slot_required:{name}')
    css, markup, cues = (slots[k] for k in ('css', 'markup', 'cue_code'))
    if contract_version not in {1,CONTRACT_VERSION} or contract is not None and (
            contract_version!=CONTRACT_VERSION or contract.get('version')!=CONTRACT_VERSION or contract.get('compiler')!=COMPILER):
        raise ValueError('swiss_compilation_version_unsupported')
    legacy = contract_version==1
    if legacy:
        cleaned = re.sub(r'xmlns="http://www.w3.org/2000/svg"', '', markup)
        if re.search(r'</?(?:script|style|html|head|body|iframe|link)\b|\bon\w+\s*=|(?:https?:)?//', cleaned, re.I):
            raise ValueError('swiss_markup_outside_slot')
    elements = []
    stack = []
    parser = HTMLParser()
    markup_lines = markup.splitlines(keepends=True)
    def collect_element(tag, attrs, *, closed=False):
        if not legacy and (tag in {'script','style','html','head','body','iframe','link'} or any(
                key.startswith('on') or value and re.search(r'(?:https?:)?//', value, re.I)
                    and not (key=='xmlns' and value=='http://www.w3.org/2000/svg')
                for key,value in attrs)):
            raise ValueError('swiss_markup_outside_slot')
        line, column = parser.getpos()
        offset = sum(map(len, markup_lines[:line-1])) + column
        element = parser.get_starttag_text()
        elements.append({'element': element, 'actual': dict(attrs).get('id'),
                         'classes':(dict(attrs).get('class') or '').split(),
                         'parent':stack[-1][1] if stack else None,
                         'field_offset': offset, 'field_end_offset': offset+len(element),
                         'field_line': line})
        if not closed and tag not in {'area','base','br','col','embed','hr','img','input','meta','param','source','track','wbr'}:
            stack.append((tag,len(elements)-1))
    def end_element(tag):
        if tag in {'script','style','html','head','body','iframe','link'}:
            raise ValueError('swiss_markup_outside_slot')
        for index in range(len(stack)-1,-1,-1):
            if stack[index][0]==tag:
                del stack[index:]
                break
    parser.handle_starttag = collect_element
    parser.handle_startendtag = lambda tag,attrs:collect_element(tag,attrs,closed=True)
    parser.handle_endtag = end_element
    parser.feed(markup)
    parser.close()
    required = {key: next((node for node in elements if node['actual']==key), None)
                for key in ('head', 'chart')}
    missing = [key for key, node in required.items() if node is None]
    if missing:
        issues = []
        for key in missing:
            near = next((node for node in elements if node['actual'] and
                         node['actual'].endswith(('-'+key, '_'+key))), None)
            issues.append({'field': 'markup', 'json_path': '$.markup', 'selector': '#'+key,
                           'attribute': 'id', 'expected': key,
                           **(near or {'element': None, 'actual': None})})
        error = ValueError('swiss_head_and_chart_required')
        error.quality_diagnostic = {'stage': 'source_check', 'field': 'markup', 'json_path': '$.markup',
            'missing_ids': missing, 'received_ids': [node['actual'] for node in elements if node['actual']],
            'misplaced_top_level_fields': [key for key in ('head', 'chart') if key in slots],
            'issues': issues,
            'next_step': '仅修改 $.markup 字符串内对应 HTML 元素的 id，使其分别为 head 和 chart；'
                         'JSON 顶层 head/chart 键不能满足校验。用当前 SHA 做唯一片段补丁；每次补丁会立即复验。'}
        raise error
    chart = required['chart']
    composition = shot.get('composition')
    if not isinstance(composition,str) or composition not in COMPOSITIONS:
        raise ValueError('swiss_composition_required')
    chart_index = elements.index(chart)
    descendants = {chart_index}
    for index,node in enumerate(elements):
        if node['parent'] in descendants:
            descendants.add(index)
    classes = ({name for value in re.findall(r'\bclass=[\"\']([^\"\']*)[\"\']',
                re.sub(r'<!--[\s\S]*?-->', '', markup)) for name in value.split()} if legacy
               else {name for index in descendants for name in elements[index]['classes']})
    if composition=='card':
        inner = next((node for node in elements if node['parent']==chart_index), None)
        if legacy:
            first = re.match(r'\s*(<[^>]+>)',re.sub(r'<!--[\s\S]*?-->', '', markup[chart['field_end_offset']:]))
            valid = (re.search(r'class=[\"\'][^\"\']*\bcardFrame\b', chart['element'])
                     and first and re.search(r'class=[\"\'][^\"\']*\bcardInner\b', first[1]))
        else:
            valid = 'cardFrame' in chart['classes'] and inner and 'cardInner' in inner['classes']
        if not valid:
            raise ValueError('card_wall_components_required')
    elif not set(COMPOSITIONS[composition]['required']) <= classes:
        expected = list(COMPOSITIONS[composition]['required'])
        error = ValueError('swiss_composition_components_required:'+composition)
        error.quality_diagnostic = {'stage':'source_check','field':'markup','json_path':'$.markup',
            'composition':composition,'missing_classes':sorted(set(expected)-classes),
            'issues':[{'field':'markup','json_path':'$.markup','element':chart['element'],
                       'actual':sorted(classes),'expected':expected,
                       'field_offset':chart['field_offset'],'field_end_offset':chart['field_end_offset']}],
            'next_step':'保留当前组合与内容，在 $.markup 中使用所列组合组件类与对应结构；'
                        '一次补齐全部 missing_classes，使用当前 SHA 做一个最小补丁。'}
        raise error
    elif (re.search(r'class=[\"\'][^\"\']*\bcardFrame\b',chart['element']) if legacy else 'cardFrame' in chart['classes']):
        raise ValueError('swiss_composition_outer_frame_forbidden:'+composition)
    _validate_css(css, legacy=legacy)
    # 检查JS标识符，而不是标签ID或口播注释里的单词（例如 s1-tick-1）。
    literal = r'//[^\n]*|/\*[\s\S]*?\*/|"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|`(?:\\.|[^`\\])*`'
    code = re.sub(literal, lambda m:' '.join(re.findall(r'\$\{(.*?)\}',m[0],re.S))
                  if m[0].startswith('`') else ' ', cues)
    if '</' in cues or re.search(r'\b(?:window|globalThis|document|performance|eval|Function|fetch|setTimeout|setInterval|requestAnimationFrame|tick|DUR|t0|paused|cues)\b|__timelines', code):
        raise ValueError('swiss_cue_changes_chassis')
    if (re.search(r'\bid=[\"\'](?:stage|cam|hud|introZ|chap|src|shot-content)[\"\']',markup) if legacy else
            any(node['actual'] in {'stage','cam','hud','introZ','chap','src','shot-content'} for node in elements)):
        raise ValueError('swiss_reserved_id')
    # Retain old nodes for existing cue selectors, but give the real heading one
    # owner. Worker-specific classes, letter reveals or dark text cannot hide it.
    heading = required['head']
    title = '<div data-manimind-title role="heading" aria-level="2">'+html.escape(shot['title'])+'</div>'
    markup = markup[:heading['field_end_offset']]+title+markup[heading['field_end_offset']:]
    document = contract['template'] if contract is not None else (SKILL/'assets/template.html').read_text(encoding='utf-8-sig')
    # 保留所选卡片墙的原始CSS和底盘，只替换原片内容和专用cue。
    document = re.sub(r'<link\b[^>]*>', '', document)
    document = re.sub(r'<title>.*?</title>', '<title>'+html.escape(shot['title'])+'</title>', document)
    document = document.replace('</head>', '<link rel="stylesheet" href="fonts/fonts.css">'
                                '<style>'+(contract['component_css'] if contract is not None else _component_css(document))+'\n'+css+'</style></head>')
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
    bridge = contract['export_bridge'] if contract is not None else (SKILL/'export-bridge.js').read_text(encoding='utf-8')
    profile = json.loads(contract['visual_style_text'] if contract is not None else (ROOT/'configs/visual-style.json').read_text(encoding='utf-8'))
    bridge = bridge.replace('__MANIMIND_STYLE_PROFILE__', json.dumps(
        {key:profile[key] for key in ('colors','sizes_px')}, ensure_ascii=False))
    document = document.replace('/* ===== [不动] 时间轴引擎 ===== */', bridge+'\n/* ===== [不动] 时间轴引擎 ===== */')
    timeline = """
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
    return document.replace('</body>', source_style+heading_style+'<script>'+timeline+'</script></body>')


def require_swiss_evidence(entry: dict) -> None:
    """HTML 的旧自由生成产物不得冒充 skill 制作回执。"""
    meta = entry.get('metadata', {})
    if entry.get('worker_role') != 'html_worker' or meta.get('dispatch_decision') == 'skipped_by_plan':
        return
    receipt = meta.get('swiss_production')
    if not isinstance(receipt, dict) or receipt.get('version') not in {1, CONTRACT_VERSION}:
        raise ValueError('swiss_production_receipt_required')
    if receipt.get('style_id') != STYLE_ID:
        raise ValueError('card_wall_style_receipt_required')
    if receipt['version']==1 and receipt.get('template_sha256') != sha(SKILL/'assets/template.html'):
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
        contract = None
        reference = record.get('compilation')
        if reference is not None:
            contract_path = Path(reference['path'])
            if (reference.get('version')!=CONTRACT_VERSION or sha(contract_path)!=reference.get('sha256')
                    or record['bindings'].get(str(contract_path.resolve()))!=reference['sha256']):
                raise ValueError('swiss_compilation_contract_changed')
            contract = json.loads(contract_path.read_text(encoding='utf-8'))
            if (contract.get('version')!=CONTRACT_VERSION or contract.get('compiler')!=COMPILER
                    or contract.get('style_id')!=STYLE_ID):
                raise ValueError('swiss_compilation_version_unsupported')
            fonts = contract['fonts']
        elif receipt['version']==CONTRACT_VERSION:
            raise ValueError('swiss_compilation_contract_required')
        else:
            fonts = {p.name:sha(p) for p in (SKILL/'fonts').iterdir() if p.is_file()}
        for name, digest in fonts.items():
            copied = Path(record['html_path']).parent/'fonts'/name
            if Path(name).name!=name or record['bindings'].get(str(copied.resolve()))!=digest:
                raise ValueError('card_wall_font_binding_required')
        for path, digest in record['bindings'].items():
            if sha(Path(path)) != digest:
                raise ValueError('swiss_shot_artifact_changed')
        slots = json.loads(Path(record['slots_path']).read_text(encoding='utf-8'))
        actual = Path(record['html_path']).read_text(encoding='utf-8')
        expected = compose_shot(slots, shot, contract=contract,
                                contract_version=CONTRACT_VERSION if contract is not None else 1)
        if actual != expected:
            if contract is not None:
                raise ValueError('swiss_template_bypassed')
            # Earlier exports embedded the complete, verbatim style JSON. The
            # bridge only consumes colors/sizes_px; accept that exact historical
            # serialization while still matching every other template byte.
            style_text = contract['visual_style_text'] if contract is not None else (ROOT/'configs/visual-style.json').read_text(encoding='utf-8')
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
