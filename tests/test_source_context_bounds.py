
from manimind import ingest, role_executor
import json
from pathlib import Path
import pytest

from test_execution_control import plan
from manimind.ingest import source_chunks,relevant_documents,load_source_context
from manimind.production_control import work_list


def test_research_business_uses_the_supplied_role_engine_without_importing_executor(plan, monkeypatch):
    import builtins
    from manimind.context_assembly import PromptSectionCache
    from manimind.stages.summarize import run_summarize_stage
    from test_executor_review_flow import _install_executor_stubs

    _install_executor_stubs(monkeypatch)
    ingest.run_ingest_stage(plan=plan, session_id='research-boundary')
    delegate = role_executor.call_json_role
    calls = []
    def role(**kwargs):
        calls.append(kwargs['role_id'])
        return delegate(**kwargs)
    original = builtins.__import__
    def importing(name, globals=None, locals=None, fromlist=(), level=0):
        if name in {'manimind.executor', 'executor'} or ('executor' in (fromlist or ()) and name in {'manimind', ''}):
            pytest.fail('research business must use the supplied engine')
        return original(name, globals, locals, fromlist, level)
    monkeypatch.setattr(builtins, '__import__', importing)
    result = run_summarize_stage(plan=plan, session_id='research-boundary', cfg=object(),
                                 prompt_cache=PromptSectionCache(), call_role=role)
    assert calls == ['explorer', 'lead'] and result['research_summary']
    assert next(task.status.value for task in plan.execution_tasks if task.id == 'summarize.research') == 'completed'


def test_source_implementation_change_rebuilds_local_cache_once_and_preserves_old_bytes(plan, monkeypatch):
    from manimind import ingest

    calls = []
    extract = ingest.load_source_documents
    def loader(*args, **kwargs):
        calls.append(True)
        return extract(*args, **kwargs)
    monkeypatch.setattr(ingest, 'load_source_documents', loader)
    original = load_source_context(plan)
    root = Path(plan.runtime_layout.project_context_dir).parent.parent / 'cache/source-text'
    cache = next(root.glob('*.json'))
    before = cache.read_bytes()
    implementation = Path(ingest.__file__).resolve()
    read = Path.read_bytes
    monkeypatch.setattr(Path, 'read_bytes', lambda path: read(path) + (b'\nchanged input implementation' if path == implementation else b''))
    assert load_source_context(plan) == original
    assert load_source_context(plan) == original
    assert calls == [True, True]
    assert cache.read_bytes() == before and len(list(root.glob('*.json'))) == 2


def test_facts_preflight_does_not_import_the_total_executor(plan, monkeypatch):
    import builtins
    from manimind.stages.summarize import research_merge_count

    original = builtins.__import__
    def importing(name, globals=None, locals=None, fromlist=(), level=0):
        if name in {'manimind.executor', 'executor'} or ('executor' in (fromlist or ()) and name in {'manimind', ''}):
            pytest.fail('offline source preflight must not depend on the total executor')
        return original(name, globals, locals, fromlist, level)
    monkeypatch.setattr(builtins, '__import__', importing)
    count = len(source_chunks(plan))
    listing = work_list(plan, 'facts')
    rows = {row['task_id']: row for row in listing['allowed'] if row['stage'] == 'summarize'}
    assert rows['explore.references']['planned_operations'] == count
    assert rows['summarize.research']['planned_operations'] == research_merge_count(count)


@pytest.mark.parametrize('text', ['', '可信材料😀。' * 10000], ids=['empty', 'multibyte'])
def test_source_chunks_preserve_empty_and_multibyte_materials(plan, text):
    Path(plan.source_bundle.paper_path).write_text(text, encoding='utf-8')
    chunks = source_chunks(plan)
    assert chunks and ''.join(chunk['excerpt'] for chunk in chunks) == text
    assert chunks[0]['start_char'] == 0 and chunks[-1]['end_char'] == len(text)
    assert all(len(chunk['excerpt'].encode()) <= 72000 for chunk in chunks)
    assert all(a['end_char'] == b['start_char'] for a, b in zip(chunks, chunks[1:]))


@pytest.mark.parametrize('explicit_limit',[False,True])
def test_editorial_receipts_have_only_explicit_input_limits_and_keep_source_text(plan,explicit_limit):
    import pytest
    from manimind.execution_control import request_task, execute_request, RequestBlocked, PROFILES
    from manimind.models import PipelineStage
    from manimind.prompt_system import build_prompt_bundle, humanizer_edit_recipe

    text='必须保留的原文与公式 $N-(d-1)\\tau$。\n'*600
    measurements=[{'start':i,'end':i+1,'text':'原句','content_chars':2} for i in range(700)]
    payload={'full_narration':'逐字口播。'*200,'documents':[{'excerpt':text}],
        'humanizer_task':{'audit':{'statistics':{'sentences':measurements}},
                          'measured_feedback':{'sentences':measurements}}}
    recipe=humanizer_edit_recipe()
    bundle=build_prompt_bundle(plan=plan,session_id='offline',role_id='coordinator',
        stage=PipelineStage.PLAN,recipe=recipe,payload=payload)
    sent=[]
    def wire(prompt):
        return {'model':'test','messages':[{'role':'system','content':bundle.system_prompt},
                                          {'role':'user','content':prompt}]}
    pretty=wire(json.dumps(payload,ensure_ascii=False,indent=2))
    compact=wire(bundle.user_prompt)
    size=lambda value:len(json.dumps(value,ensure_ascii=False,separators=(',',':')).encode())
    assert size(compact)<PROFILES['script']['input_bytes']<size(pretty)
    if explicit_limit:
        root=Path(plan.runtime_layout.project_context_dir);root.mkdir(parents=True,exist_ok=True)
        (root/'execution-policy.json').write_text(json.dumps({'profiles':{'script':{
            'input_bytes':PROFILES['script']['input_bytes']}}}),encoding='utf-8')
    with request_task(plan,'offline',task_id='plan.storyboard',stage='plan',profile='script',
                      dependencies='editor-fixture',recipe=recipe.name):
        if explicit_limit:
            with pytest.raises(RequestBlocked,match='request_resource_limit'):
                execute_request(payload=pretty,route='worker',endpoint='https://offline.test',
                    send=lambda:pytest.fail('explicit limit must not send'))
        else:
            execute_request(payload=pretty,route='worker',endpoint='https://offline.test',
                send=lambda:sent.append(1) or {'value':'offline fixture'})
        execute_request(payload=compact,route='worker',endpoint='https://offline.test',
            send=lambda:sent.append(1) or {'value':'offline fixture'})
    assert sent==([1] if explicit_limit else [1,1])
    decoded=json.loads(bundle.user_prompt.split('输入载荷（JSON）：\n',1)[1])
    assert decoded==payload and decoded['documents'][0]['excerpt']==text


def test_research_chunks_cover_every_character_with_frozen_call_count(plan):
    source=Path(plan.source_bundle.paper_path)
    text='可信段落与公式。 alpha beta\n'*18000
    source.write_text(text,encoding='utf-8')
    chunks=source_chunks(plan)
    assert ''.join(c['excerpt'] for c in chunks)==text
    assert all(len(c['excerpt'].encode())<=72000 for c in chunks)
    assert chunks[0]['start_char']==0 and chunks[-1]['end_char']==len(text)
    assert all(a['end_char']==b['start_char'] for a,b in zip(chunks,chunks[1:]))
    listing=work_list(plan,'facts')
    assert listing['allowed'][0]['planned_operations']==len(chunks)
    assert listing['totals']['max_sends'] is None
    assert listing['totals']['estimated_sends']==sum(r['estimated_sends'] for r in listing['allowed'])


def test_source_windows_keep_citable_offsets_and_detect_cache_corruption(plan):
    source=Path(plan.source_bundle.paper_path)
    text='a'*10000+'\nMETHOD_UNIQUE_CLAIM: the condition must hold.\n'+'b'*30000
    source.write_text(text,encoding='utf-8')
    document=relevant_documents(plan,'METHOD_UNIQUE_CLAIM',max_bytes=8000)[0]
    assert 'METHOD_UNIQUE_CLAIM' in document['excerpt'] and document['excerpt_truncated'] is True
    assert all(0<=w['start_char']<w['end_char']<=len(text) for w in document['windows'])
    cache_root=Path(plan.runtime_layout.project_context_dir).parent.parent/'cache/source-text'
    cache=next(cache_root.glob('*.json'))
    cached=json.loads(cache.read_text(encoding='utf-8'));cached['documents'][0]['text']='corrupted cached text'
    cache.write_text(json.dumps(cached),encoding='utf-8')
    assert load_source_context(plan)['docs'][0].text==text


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


def test_source_scan_cache_resumes_without_buying_reads_and_invalidates_changed_sources(plan):
    from manimind.stages.summarize import _source_findings_cache
    from manimind.execution_control import digest
    from manimind.runtime_store import _write_json
    chunks=source_chunks(plan)
    path,identity,findings=_source_findings_cache(plan,chunks)
    assert findings is None
    rows=[{key:[] for key in ('document_findings','formula_candidates','glossary_candidates',
        'story_beats','risk_flags','source_highlights')} for _ in chunks]
    _write_json(path,{'identity':identity,'coverage':[{k:v for k,v in c.items() if k!='excerpt'} for c in chunks],
        'findings':rows,'findings_sha256':digest(rows)})
    assert _source_findings_cache(plan,chunks)[2]==rows
    Path(plan.source_bundle.paper_path).write_text('变更后的原始资料。',encoding='utf-8')
    assert _source_findings_cache(plan,source_chunks(plan))[2] is None
    path.write_text('{corrupt',encoding='utf-8')
    assert _source_findings_cache(plan,chunks)[2] is None


def test_source_scan_cache_invalidates_changed_research_contract(plan, monkeypatch):
    from manimind.stages import summarize
    from manimind.execution_control import digest
    from manimind.runtime_store import _write_json

    chunks = source_chunks(plan)
    path, identity, _ = summarize._source_findings_cache(plan, chunks)
    rows = [{key:[] for key in ('document_findings','formula_candidates','glossary_candidates',
             'story_beats','risk_flags','source_highlights')} for _ in chunks]
    _write_json(path, {'identity':identity, 'coverage':[{k:v for k,v in c.items() if k!='excerpt'} for c in chunks],
                      'findings':rows, 'findings_sha256':digest(rows)})
    assert summarize._source_findings_cache(plan, chunks)[2] == rows
    saved = path.read_bytes()
    skill = Path(summarize.__file__).resolve().parents[3]/'src/manimind/contracts/explorer_output.json'
    read = Path.read_bytes
    monkeypatch.setattr(Path, 'read_bytes', lambda p: read(p)+(b'\nchanged research rule' if p==skill else b''))
    assert summarize._source_findings_cache(plan, chunks)[2] is None
    assert path.read_bytes() == saved


def test_five_small_findings_go_directly_to_final_summary(plan,monkeypatch):
    from manimind.stages.summarize import _research_payload_fits
    from manimind.prompt_system import lead_summary_recipe
    from manimind.context_assembly import PromptSectionCache
    assert _research_payload_fits(plan,'offline',{'explorer_findings':[{'summary':'事实'}]*5},
        lead_summary_recipe(),PromptSectionCache())


def test_reported_legacy_json_failure_can_reuse_finished_scans_only_with_matching_rules(plan):
    from manimind.stages.summarize import _source_findings_cache
    from manimind.models import TaskStatus
    from manimind.runtime_store import _write_json
    from manimind.production_control import state_path
    chunks=source_chunks(plan)
    path,_,_=_source_findings_cache(plan,chunks)
    rows=[{key:[] for key in ('document_findings','formula_candidates','glossary_candidates',
        'story_beats','risk_flags','source_highlights')} for _ in chunks]
    _write_json(path,{'coverage':[{k:v for k,v in c.items() if k!='excerpt'} for c in chunks],'findings':rows})
    failure=Path(plan.runtime_layout.session_context_root)/'old'/'failures'/'json.json'
    record={'detail':'model_output_not_json_object','work':work_list(plan,'facts')}
    contract = Path(__file__).resolve().parents[1]/'src/manimind/contracts/explorer_output.json'
    record['work']['bindings'].pop(str(contract),None)
    _write_json(failure,record)
    _write_json(state_path(plan),{'error_ref':str(failure)})
    next(t for t in plan.execution_tasks if t.id=='explore.references').status=TaskStatus.COMPLETED
    assert _source_findings_cache(plan,chunks)[2] is None
    import hashlib
    skill = contract
    record['work']['bindings'][str(skill)] = hashlib.sha256(skill.read_bytes()).hexdigest()
    _write_json(failure,record)
    assert _source_findings_cache(plan,chunks)[2]==rows
    key=next(k for k in record['work']['bindings'] if k.endswith('prompt_system.py'))
    record['work']['bindings'][key]='changed'
    _write_json(failure,record)
    assert _source_findings_cache(plan,chunks)[2] is None


@pytest.mark.parametrize('merge',[False,True])
def test_summarize_five_materials_needs_one_final_lead_call(plan,tmp_path,monkeypatch,merge):
    import threading
    from manimind.models import SourceBundle
    from manimind.context_assembly import PromptSectionCache
    from manimind.ingest import run_ingest_stage
    from manimind.stages.summarize import run_summarize_stage
    from production_fixtures import wrap_role
    files=[]
    for index in range(5):
        path=tmp_path/f'raw-{index}.md';path.write_text(f'条件{index}给出构造与对应结果。',encoding='utf-8')
        files.append({'path':str(path),'role':'raw_material'})
    plan.source_bundle=SourceBundle(documents=files)
    calls=[]
    caches=[]
    barrier=threading.Barrier(3,timeout=3)
    merge_barrier=threading.Barrier(2,timeout=3)
    monkeypatch.setenv('MANIMIND_RESEARCH_MAX_WORKERS','3')
    if merge:
        monkeypatch.setattr('manimind.stages.summarize._research_payload_fits',lambda *args:False)
    def call(**kwargs):
        calls.append(kwargs['role_id'])
        if kwargs['role_id']=='explorer':
            caches.append(kwargs['prompt_cache'])
            path=kwargs['payload']['documents'][0]['path']
            if path in [f['path'] for f in files[:3]]:
                barrier.wait()
            return {**{key:[] for key in ('formula_candidates','glossary_candidates',
                'story_beats','risk_flags','source_highlights')},'document_findings':[{'path':path}]},{'source':'offline-fixture'}
        assert kwargs['role_id']=='lead'
        findings=kwargs['payload']['explorer_findings']
        paths=[row['path'] for finding in findings for row in finding['document_findings']]
        if merge and len(findings) in (1,4):
            merge_barrier.wait()
            return {'research_summary':'同层材料归并。','document_findings':[{'path':p} for p in paths]},{}
        assert len(findings)==(2 if merge else 5)
        assert paths==[f['path'] for f in files]
        assert kwargs['payload']['documents'][0]['windows']
        return {'research_summary':'这些材料展示构造的条件与结果。','glossary_terms':[],
            'formula_catalog':[],'style_guide':[]},{'source':'offline-fixture'}
    monkeypatch.setattr('manimind.role_executor.call_json_role',wrap_role(call))
    run_ingest_stage(plan=plan,session_id='offline')
    run_summarize_stage(plan=plan,session_id='offline',cfg=object(),prompt_cache=PromptSectionCache(),call_role=role_executor.call_json_role)
    assert calls==['explorer']*5+['lead']*(3 if merge else 1)
    assert len({id(c) for c in caches})==5
