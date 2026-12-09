"""Thin, local adapter to the pinned Humanizer; no model or transport of its own.

Lead writes project evidence referenced by research.summary; coordinator/reviewer consume
them. Drafts and repair traces live in the session. All receipts are invalidated
by changes to the sources, reconstruction, prose, runtime or bundled rules.
"""
from __future__ import annotations

import hashlib
import importlib
import json
from pathlib import Path
import re

REVISION = '7d87c156a20d27110c34f274034b7fb2b3193b06'
RESOURCES = Path(__file__).resolve().parents[2]/'resources/skills/mathematician-humanizer'


def runtime_identity() -> dict:
    try:
        importlib.import_module('math_exposition.workflow')
    except ImportError as exc:
        raise RuntimeError('humanizer_runtime_missing:install_manimind_dependencies') from exc
    source = json.loads((RESOURCES/'SOURCE.json').read_text(encoding='utf-8'))
    if source.get('revision') != REVISION:
        raise RuntimeError('humanizer_resource_revision_mismatch')
    for name, expected in source['runtime_files'].items():
        package, relative = name.split('/', 1)
        module = importlib.import_module(package)
        path = Path(module.__file__).parent/relative
        if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            raise RuntimeError('humanizer_runtime_changed:'+name)
    for name, expected in source['resource_files'].items():
        if hashlib.sha256((RESOURCES/name).read_bytes()).hexdigest() != expected:
            raise RuntimeError('humanizer_resource_changed:'+name)
    return {'revision': REVISION, 'version': source['version'],
            'runtime_sha256': hashlib.sha256(json.dumps(source['runtime_files'],sort_keys=True).encode()).hexdigest()}


def source_documents(docs) -> list[dict]:
    runtime_identity()
    from math_reader.document import parse_document
    result = {}
    for doc in docs:
        if doc.doc_role not in {'raw_material', 'reference'}:
            continue
        if doc.warning or not doc.text.strip():
            raise ValueError('humanizer_source_unreadable:'+doc.path)
        parsed = parse_document(doc.text, 'markdown' if doc.kind=='markdown' else 'text', doc.path)
        result.setdefault(parsed['document_id'], parsed)
    if not result:
        raise ValueError('raw_material_required')
    return list(result.values())


def stage(name: str, evidence: dict, **kwargs) -> dict:
    runtime_identity()
    from math_exposition.workflow import prepare_stage
    from style_compiler.editorial import compact_feedback, statistical_feedback
    task = prepare_stage(name, evidence['document'], evidence.get('annotations'), **kwargs)
    if kwargs.get('candidate') is not None:
        task['candidate_sha256'] = hashlib.sha256(kwargs['candidate'].encode()).hexdigest()
    # Full receipts remain local for gate rechecks. Model requests carry the
    # upstream summary, with actual counts and bounded location samples.
    if name == 'mathematical_audit':
        task['measured_feedback'] = compact_feedback(statistical_feedback(
            kwargs['candidate'], reader=kwargs.get('reader', 'unspecified')))
    elif name == 'editorial':
        task['measured_feedback'] = compact_feedback(task['measured_feedback'])
        task['audit'] = {**task['audit'], 'statistics': task['measured_feedback']}
    return task


def reading_ranges(documents: list[dict]) -> list[dict]:
    """Source slices supplied to the reader, not declarations that it read them."""
    ranges = []
    for doc in documents:
        for start in range(0, len(doc['text']), 2000):
            end = min(start+2000, len(doc['text']))
            ranges.append({'range_id': f"{doc['document_id'][:12]}:{start}:{end}",
                'document_id': doc['document_id'], 'start': start, 'end': end,
                'quote': doc['text'][start:end]})
    return ranges


def understanding_contract() -> dict:
    """Adapter wire format; the pinned upstream remains the semantic gate."""
    from math_reader.graph import CLAIM_KINDS, RELATIONS
    return {
        'anchors': '不要猜字符偏移。引用可用{document_id,quote}，quote必须为唯一的逐字原文；'
            '或{range_id,quote}在给定source_ranges内定位，重复引文须用正确start/end消歧。'
            '{range_id}引用整个已提供区间。本地只解析实际提供且逐字匹配的证据，不修订数学判断。',
        'reading_coverage': '重新完整阅读主文献的全部source_ranges后，在reading_coverage逐个列出'
            '{range_id}作为阅读声明。不要抄回整篇原文。此声明不代替节点和论证核查；未读则保留缺口。',
        'node_kinds': ['assumption', 'definition', 'theorem', 'lemma', 'proposition', 'external_result', 'proof'],
        'edge_kinds': sorted(RELATIONS), 'claim_kinds': sorted(CLAIM_KINDS),
        'structure': {
            'document_id': '主文献document_id',
            'nodes': [{'id': '唯一ID', 'kind': 'node_kinds之一', 'anchor': 'anchor'}],
            'main_theorems': ['实际存在的结果节点ID；须与arguments的键相同'],
            'edges': [{'from': '前提ID', 'to': '结果ID', 'kind': 'edge_kinds之一',
                'role': '具体数学用途', 'basis': 'explicit_source|reconstruction', 'evidence': ['anchor']}],
            'arguments': {'结果ID': {'statement': 'anchor', 'hypotheses': ['anchor'], 'conclusion': 'anchor',
                'obstruction': {'text': '具体障碍', 'evidence': ['anchor']},
                'mechanism': {'text': '方法如何取得结论', 'evidence': ['anchor']},
                'idea': {'text': '从机制概括的思想', 'evidence': ['anchor']}, 'status': 'reviewed|unresolved'}},
            'coverage': {'节点ID': {'status': 'reviewed|assumed|gap', 'evidence': ['anchor'], 'note': '核查范围与限制'}},
            'claims': [{'kind': 'claim_kinds之一', 'text': '有来源的解释', 'nodes': ['节点ID'],
                'basis': 'explicit_source|reconstruction|unverified', 'evidence': ['anchor']}],
        },
        'review': '重新核对所需节点、参数条件、方法定义、实验设置与证据类型。不要把assumed/gap或'
            'unresolved机械改成reviewed，不删依赖掩盖缺口。实验结果可锚定为external_result并明确'
            '数据集、划分、指标、噪声条件及作者报告/有限实验的范围，不得写成一般定理。'
            'main_theorems是上游字段名，不意味着目标必须是一条定理。',
    }


def _resolve_anchors(value, documents, ranges=()):
    """Recover source spans, always returning the unchanged source quotation."""
    sources = {d['document_id']: d['text'] for d in documents}
    pdf_ids = {d['document_id'] for d in documents if Path(d.get('source', '')).suffix.lower()=='.pdf'}
    supplied = {r['range_id']: r for r in ranges}
    issues = []
    layouts = {}

    def layout(text):
        # PDF line wrapping may split words. Only prose whitespace and a
        # typographic apostrophe between letters are equivalent here: never
        # normalize digits, mathematical symbols, accents or TeX commands.
        text = re.sub(r"(?<=[A-Za-z])[\u2018\u2019](?=[A-Za-z])", "'", text)
        chars, positions = [], []
        for i, char in enumerate(text):
            if char.isspace():
                continue
            chars.append(char)
            positions.append(i)
        return ''.join(chars), positions

    def locate(doc_id, quote, low, high):
        text = sources[doc_id]
        windows = [(low, high)]
        if (low, high)!=(0, len(text)):
            windows.append((0, len(text)))
        for begin, finish in windows:
            start = text.find(quote, begin, finish)
            if start >= 0:
                if text.find(quote, start+1, finish) >= 0:
                    return None, 'ambiguous_quote_needs_range_or_exact_offsets'
                return (start, start+len(quote), 'local_literal_match'), None
        if doc_id in pdf_ids and len(quote)>=32 and len(re.findall(r'[A-Za-z]{3,}', quote))>=3:
            if doc_id not in layouts:
                layouts[doc_id] = layout(text)
            flattened, positions = layouts[doc_id]
            needle, _ = layout(quote)
            from bisect import bisect_left
            for begin, finish in windows:
                lower, upper = bisect_left(positions, begin), bisect_left(positions, finish)
                offset = flattened.find(needle, lower, upper)
                if offset >= 0:
                    if flattened.find(needle, offset+1, upper) >= 0:
                        return None, 'ambiguous_quote_needs_range_or_exact_offsets'
                    return (positions[offset], positions[offset+len(needle)-1]+1, 'local_pdf_layout_match'), None
        return None, 'quote_not_in_unchanged_source'

    def resolve(item, path):
        if isinstance(item, list):
            return [resolve(v, f'{path}[{i}]') for i, v in enumerate(item)]
        if not isinstance(item, dict):
            return item
        # Review checks are both candidate anchors and containers of source
        # evidence. Resolve their children before resolving the checked span.
        item = {k: resolve(v, f'{path}.{k}') for k, v in item.items()}
        if 'range_id' in item or ('document_id' in item and 'quote' in item):
            ref = supplied.get(item['range_id']) if isinstance(item.get('range_id'), str) else None
            doc_id = item.get('document_id', (ref or {}).get('document_id'))
            text = sources.get(doc_id) if isinstance(doc_id, str) else None
            quote = item.get('quote', (ref or {}).get('quote'))
            low, high = (ref['start'], ref['end']) if ref else (0, len(text or ''))
            start, end = item.get('start'), item.get('end')
            error = None
            if 'range_id' in item and (ref is None or ref['document_id'] != doc_id):
                error = 'unknown_source_range'
            elif text is None or not isinstance(quote, str) or not quote:
                error = 'known_document_and_literal_quote_required'
            elif ref and text[low:high] != ref['quote']:
                error = 'source_range_changed'
            elif (type(start) is int and type(end) is int and low <= start < end <= high
                    and text[start:end] == quote):
                anchored = dict(item)
                if 'range_id' in anchored:
                    anchored['source_range_id'] = anchored.pop('range_id')
                return anchored
            else:
                span, error = locate(doc_id, quote, low, high)
                if span is not None:
                    start, end, mode = span
                    anchored = {**item, 'document_id': doc_id, 'start': start, 'end': end,
                                'quote': text[start:end], 'position_resolved_by': mode}
                    if text[start:end] != quote:
                        anchored['requested_quote'] = quote
                    if 'range_id' in anchored:
                        key = 'source_range_id' if low<=start<end<=high else 'requested_range_id'
                        anchored[key] = anchored.pop('range_id')
                    return anchored
            issues.append({'path': path, 'error': error, 'document_id': doc_id, 'quote': quote})
            return dict(item)
        return item

    return resolve(value, '$'), issues


def understanding(documents: list[dict], annotations: dict, *, ranges=()) -> dict:
    from math_reader.graph import reconstruct
    if not isinstance(annotations, dict):
        raise ValueError('humanizer_annotations_required')
    annotations, issues = _resolve_anchors(annotations, documents, ranges)
    contract = understanding_contract()
    nodes = annotations.get('nodes', [])
    edges = annotations.get('edges', [])
    targets = annotations.get('main_theorems', [])
    if not all(isinstance(v, list) for v in (nodes, edges, targets)):
        issues.append({'path':'$', 'error':'nodes_edges_and_main_theorems_must_be_lists'})
    else:
        known = {n['id'] for n in [*documents[0]['nodes'], *nodes]
                 if isinstance(n, dict) and isinstance(n.get('id'), str)}
        for i, node in enumerate(nodes):
            if isinstance(node, dict) and node.get('kind') not in contract['node_kinds']:
                issues.append({'path': f'$.nodes[{i}].kind', 'error': 'unsupported_node_kind', 'value': node.get('kind')})
        for i, edge in enumerate(edges):
            if isinstance(edge, dict) and edge.get('kind') not in contract['edge_kinds']:
                issues.append({'path': f'$.edges[{i}].kind', 'error': 'unsupported_edge_kind', 'value': edge.get('kind')})
        for target in targets:
            if not isinstance(target, str) or target not in known:
                issues.append({'path': '$.main_theorems', 'error': 'unknown_result_id', 'value': target})
    if issues:
        error = ValueError('humanizer_annotation_contract:'+json.dumps(issues, ensure_ascii=False))
        error.issues = issues
        raise error
    annotations = {**annotations, 'external_sources': documents[1:]}
    try:
        graph = reconstruct(documents[0], annotations)
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError('humanizer_annotation_shape:'+str(exc)) from exc
    if graph['findings']:
        raise ValueError('humanizer_understanding_incomplete:'+json.dumps(graph['findings'],ensure_ascii=False))
    return {**runtime_identity(), 'document': documents[0], 'annotations': annotations,
            'reconstruction': graph}


def normalize_review(documents: list[dict], candidate: str, review: dict, graph_sha: str) -> dict:
    """Protocol repair never changes a reviewer's mathematical decisions."""
    required={'hypotheses','dependencies','mechanisms','attribution','scope'}
    candidate_id=hashlib.sha256(candidate.encode()).hexdigest()
    if not isinstance(review,dict):
        raise ValueError('humanizer_review_required')
    if (review.get('document_id')!=documents[0]['document_id']
            or review.get('candidate_sha256')!=candidate_id or review.get('reconstruction_sha256')!=graph_sha):
        raise ValueError('humanizer_review_binding_mismatch:echo_the_supplied_source_draft_and_graph_hashes')
    checks=review.get('checks')
    if isinstance(checks,dict) and set(checks)==required and all(isinstance(c,dict) for c in checks.values()):
        if any('id' in value and value['id']!=key for key,value in checks.items()):
            raise ValueError('humanizer_review_conflicting_check_id')
        checks=[{**value,'id':key} for key,value in checks.items()]
    if (not isinstance(checks,list) or len(checks)!=5 or any(not isinstance(c,dict) for c in checks)
            or {c.get('id') for c in checks if isinstance(c.get('id'),str)}!=required):
        raise ValueError('humanizer_review_five_distinct_checks_required')
    for check in checks:
        if (check.get('status') not in ('pass','fail','unresolved')
                or not isinstance(check.get('reason'),str) or not check['reason'].strip()
                or not isinstance(check.get('evidence'),list) or not check['evidence']):
            raise ValueError('humanizer_review_check_status_reason_and_evidence_required')
    review={**review,'checks':[{**c,'document_id':candidate_id} for c in checks]}
    review,issues=_resolve_anchors(review,[*documents,{'document_id':candidate_id,'text':candidate}])
    if issues:
        raise ValueError('humanizer_review_evidence:'+json.dumps(issues,ensure_ascii=False))
    from math_reader.graph import validate_evidence
    try:
        for check in review['checks']:
            validate_evidence([check],{candidate_id:{'text':candidate}})
            validate_evidence(check['evidence'],{d['document_id']:d for d in documents})
    except (ValueError,TypeError,KeyError,AttributeError) as exc:
        raise ValueError('humanizer_review_evidence:'+str(exc)) from exc
    return review


def audit(evidence: dict, baseline: str, candidate: str, review: dict) -> dict:
    from math_exposition.workflow import audit_exposition
    review=normalize_review([evidence['document'],*evidence['annotations'].get('external_sources',[])],
                            candidate,review,evidence['reconstruction']['reconstruction_sha256'])
    receipt = audit_exposition(evidence['document'], evidence['annotations'], baseline, candidate, review=review)
    if not receipt['editorial_revision_allowed']:
        raise ValueError('humanizer_mathematics_or_protection_blocked')
    return {**receipt, 'runtime':runtime_identity()}


def require_receipt(receipt: dict, evidence: dict, baseline: str, candidate: str) -> None:
    if receipt.get('runtime') != runtime_identity():
        raise ValueError('humanizer_receipt_stale')
    checked = audit(evidence, baseline, candidate, receipt.get('mathematics',{}).get('review'))
    if checked != receipt:
        raise ValueError('humanizer_receipt_changed')


def full_text(outline: list[dict]) -> str:
    return ''.join(row['narration'] for row in outline)


def text_outline(text: str, narrative: dict, formulas: list[str] | None = None, segment_ids=None) -> list[dict]:
    """Semantic paragraphs, not sentence/word quotas; offsets cover exact text."""
    if not isinstance(text, str) or not text.strip():
        raise ValueError('full_narration_required')
    from .manuscript import paragraph_parts
    parts = paragraph_parts(text)
    rows, cursor = [], 0
    for index, part in enumerate(parts):
        sid = segment_ids[index] if segment_ids and index<len(segment_ids) else f'text-{index+1:02d}'
        while sid in {row['segment_id'] for row in rows}:
            sid += '-part'
        rows.append({'segment_id':sid, 'title':part.strip().split('。')[0][:30],
            'goal':narrative.get('throughline',''), 'narration':part,
            'start_char':cursor,'end_char':cursor+len(part),
            'purpose':narrative.get('throughline',''), 'input_from':rows[-1]['segment_id'] if rows else '',
            'input_state':rows[-1]['output_state'] if rows else narrative.get('central_question',''),
            'output_state':part.strip()[-120:], 'formulas':[],
            'modality':'hybrid', 'estimated_seconds':max(1,round(len(part)/4)),
            'visual_beats':[{'start_fraction':0,'end_fraction':1,'action':'承接已有对象继续展示本段推理', 'on_screen_text':[]}],
            'worker_instructions':{}})
        cursor += len(part)
    if cursor != len(text):
        raise ValueError('full_narration_coverage_invalid')
    return rows


def bind_text(text: str, outline: list[dict]) -> None:
    if full_text(outline) != text:
        raise ValueError('full_narration_changed_by_segmentation')
    cursor = 0
    for row in outline:
        row['start_char'], cursor = cursor, cursor+len(row['narration'])
        row['end_char'] = cursor


def focus_coverage(brief: list[dict], checks: list[dict], text: str) -> None:
    """Every requested focus paragraph needs a checked quote or a reason to omit."""
    expected = {(item['path'], match.start(), match.end()):match.group()
        for item in brief for match in re.finditer(r'[^\n]+', item['text']) if match.group().strip()}
    found = set()
    for check in checks or []:
        key = (check.get('path'),check.get('start_char'),check.get('end_char'))
        if key not in expected or key in found or check.get('source_quote') != expected[key]:
            raise ValueError('focus_coverage_invalid')
        if check.get('status')=='covered':
            if not check.get('narration_quote') or check['narration_quote'] not in text:
                raise ValueError('focus_coverage_unsupported')
        elif check.get('status')!='omitted' or not str(check.get('reason','')).strip():
            raise ValueError('focus_omission_reason_required')
        found.add(key)
    if found != set(expected):
        raise ValueError('focus_coverage_missing')
