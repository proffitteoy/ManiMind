import json
from pathlib import Path

from test_execution_control import plan
from manimind.executor import _source_chunks,_relevant_documents,_load_sources
from manimind.production_control import work_list


def test_research_chunks_cover_every_character_with_frozen_call_count(plan):
    source=Path(plan.source_bundle.paper_path)
    text='可信段落与公式。 alpha beta\n'*18000
    source.write_text(text,encoding='utf-8')
    chunks=_source_chunks(plan)
    assert ''.join(c['excerpt'] for c in chunks)==text
    assert all(len(c['excerpt'].encode())<=72000 for c in chunks)
    assert chunks[0]['start_char']==0 and chunks[-1]['end_char']==len(text)
    assert all(a['end_char']==b['start_char'] for a,b in zip(chunks,chunks[1:]))
    listing=work_list(plan,'facts')
    assert listing['allowed'][0]['max_operations']==len(chunks)
    assert listing['totals']['max_sends']==sum(r['max_sends'] for r in listing['allowed'])


def test_source_windows_keep_citable_offsets_and_detect_cache_corruption(plan):
    source=Path(plan.source_bundle.paper_path)
    text='a'*10000+'\nMETHOD_UNIQUE_CLAIM: the condition must hold.\n'+'b'*30000
    source.write_text(text,encoding='utf-8')
    document=_relevant_documents(plan,'METHOD_UNIQUE_CLAIM',max_bytes=8000)[0]
    assert 'METHOD_UNIQUE_CLAIM' in document['excerpt'] and document['excerpt_truncated'] is True
    assert all(0<=w['start_char']<w['end_char']<=len(text) for w in document['windows'])
    cache_root=Path(plan.runtime_layout.project_context_dir).parent.parent/'cache/source-text'
    cache=next(cache_root.glob('*.json'))
    cached=json.loads(cache.read_text(encoding='utf-8'));cached['documents'][0]['text']='corrupted cached text'
    cache.write_text(json.dumps(cached),encoding='utf-8')
    assert _load_sources(plan)['docs'][0].text==text


def test_extraction_contract_bounds_answer_without_silently_slicing_it():
    from manimind.contract_store import validate_role_output
    reply={key:[] for key in ('document_findings','formula_candidates','glossary_candidates',
                             'story_beats','risk_flags','source_highlights')}
    reply['formula_candidates']=['公式、条件及原文位置']*12
    assert validate_role_output('explorer',reply) is None
    reply['formula_candidates'].append('不能悄悄切掉的第13项')
    assert 'max_items_exceeded' in validate_role_output('explorer',reply)
    assert len(reply['formula_candidates'])==13
    reply['formula_candidates']=[]
    reply['document_findings']=[{'summary':'内容'*1001}]
    assert 'max_length_exceeded' in validate_role_output('explorer',reply)
