"""Offline acceptance of real Humanizer gates and production boundaries."""
import hashlib
import json
from pathlib import Path
import sys

import pytest

from manimind import humanizer
from manimind.ingest import load_source_documents, production_brief
from manimind.models import SourceBundle
from manimind.executor import _load_sources, _document_payloads
from manimind.execution_control import run_logged_process
from test_execution_control import plan
from production_fixtures import understanding_reply


def evidence(tmp_path):
    path=tmp_path/'paper.md'
    path.write_text('给定一个向量，定义投影。投影满足 $P^2=P$，所以重复投影不改变结果。',encoding='utf-8')
    docs=humanizer.source_documents(load_source_documents(SourceBundle(str(path))))
    reply=understanding_reply({}, {'humanizer_sources':docs})
    return humanizer.understanding(docs,reply['humanizer_annotations'])


def review(item,text):
    anchor=item['annotations']['nodes'][0]['anchor']
    return {'document_id':item['document']['document_id'],
        'candidate_sha256':hashlib.sha256(text.encode()).hexdigest(),
        'reconstruction_sha256':item['reconstruction']['reconstruction_sha256'],
        'checks':[{'id':name,'start':0,'end':len(text),'quote':text,'status':'pass',
            'reason':'deterministic source review fixture','evidence':[anchor]}
            for name in ('hypotheses','dependencies','mechanisms','attribution','scope')]}


def test_real_humanizer_measures_current_prose_and_rejects_stale_review(tmp_path):
    item=evidence(tmp_path)
    text='重复投影不改变结果，因为 $P^2=P$。'
    receipt=humanizer.audit(item,text,text,review(item,text))
    assert receipt['statistics']['status']=='measured'
    assert receipt['statistics']['quality_score'] is None
    task=humanizer.stage('editorial',item,baseline=text,candidate=text,audit=receipt)
    assert task['measured_feedback']['text_sha256']==hashlib.sha256(text.encode()).hexdigest()
    humanizer.require_receipt(receipt,item,text,text)
    with pytest.raises(ValueError,match='humanizer_review_binding_mismatch'):
        humanizer.audit(item,text,text+'新条件。',review(item,text))
    with pytest.raises(ValueError,match='protection_blocked'):
        changed=text.replace('P^2=P','P^2=0')
        humanizer.audit(item,text,changed,review(item,changed))


def test_real_graph_rejects_fabricated_source_quote(tmp_path):
    item=evidence(tmp_path)
    annotations=json.loads(json.dumps(item['annotations']))
    annotations['nodes'][0]['anchor']['quote']='并未出现的结论'
    with pytest.raises(ValueError,match='quote_not_in_unchanged_source'):
        humanizer.understanding([item['document']],annotations)


def test_typed_materials_override_legacy_paths_and_focus_is_not_evidence(plan,tmp_path):
    raw=Path(plan.source_bundle.paper_path)
    focus=tmp_path/'重点.md';focus.write_text('重点解释构造为何有用。',encoding='utf-8')
    plan.source_bundle=SourceBundle(paper_path='does-not-exist.pdf',documents=[
        {'path':str(raw),'role':'raw_material'},{'path':str(focus),'role':'focus_points'}])
    docs=_load_sources(plan)['docs']
    assert [d.doc_role for d in docs]==['raw_material','focus_points']
    assert _document_payloads(docs)[1]['doc_role']=='focus_points'
    papers=humanizer.source_documents(docs)
    assert len(papers)==1 and papers[0]['source']==str(raw)
    assert production_brief(docs)[0]['text']==focus.read_text(encoding='utf-8')


def test_full_narration_has_lossless_paragraph_spans_without_scene_quota():
    text='\n\n第一个完整论证。它还需要解释。\n\n第二个论证。\n\n第三个论证。'
    rows=humanizer.text_outline(text,{'central_question':'问题','throughline':'构造','ending_answer':'结果'},segment_ids=['old'])
    assert len(rows)==3
    assert ''.join(text[r['start_char']:r['end_char']] for r in rows)==text
    with pytest.raises(ValueError,match='segmentation'):
        humanizer.bind_text(text,[{**rows[0],'narration':'摘要'}])


def test_focus_coverage_requires_actual_narration_or_explicit_omission():
    brief=[{'path':'重点.md','text':'解释构造。'}]
    check={'path':'重点.md','start_char':0,'end_char':5,'source_quote':'解释构造。','status':'covered','narration_quote':'构造'}
    humanizer.focus_coverage(brief,[check],'这里解释构造。')
    with pytest.raises(ValueError,match='unsupported'):
        humanizer.focus_coverage(brief,[check],'无关正文。')
    humanizer.focus_coverage(brief,[{**check,'status':'omitted','reason':'原始资料不足，留待核对'}],'无关正文。')


def test_child_logs_are_streamed_and_credentials_redacted(tmp_path,monkeypatch,capsys):
    secret='private-test-token-123456789'
    monkeypatch.setenv('MANIMIND_TEST_API_KEY',secret)
    log=tmp_path/'process.log'
    result=run_logged_process([sys.executable,'-u','-c',
        'import os; print("[manimind] stage complete"); print("Bearer "+os.environ["MANIMIND_TEST_API_KEY"])'],log_path=log)
    assert result.returncode==0 and 'stage complete' in capsys.readouterr().out
    assert secret not in log.read_text(encoding='utf-8') and secret not in result.stdout


def test_full_audio_repair_regenerates_only_bad_units_and_keeps_paid_calls_zero(plan,tmp_path,monkeypatch):
    from types import SimpleNamespace
    from manimind.executor import _synthesize_and_build_timing
    from production_fixtures import write_voice
    calls=[];checks=[]
    def synthesize(job):
        calls.append((job.script_text,job.generation_revision))
        return write_voice(Path(job.output_path).with_name(f'{len(calls)}.wav'),job.script_text)
    def inspect(segments,outline,**kwargs):
        checks.append(list(segments))
        return {'status':'block' if len(checks)==1 else 'pass','version':2,'issues':[],
            'segments':{sid:{'status':'block' if len(checks)==1 and sid=='s1' else 'pass'} for sid in segments},
            'adjacent_checks':[]}
    monkeypatch.setenv('MANIMIND_TTS_PROVIDER','pocket_tts')
    monkeypatch.setattr('manimind.tts.build_tts_adapter',lambda _:SimpleNamespace(synthesize=synthesize))
    monkeypatch.setattr('manimind.audio_quality.check_production_audio',inspect)
    monkeypatch.setattr('manimind.executor.generate_json_for_role',lambda **_:pytest.fail('local repair must not buy model calls'))
    rows=[{'segment_id':'s1','narration':'第一个完整句子。'},{'segment_id':'s2','narration':'第二个完整句子。'}]
    result=_synthesize_and_build_timing(plan=plan,session_id='offline',storyboard_outline=rows,handoff_notes={},cfg=None)
    assert calls==[('第一个完整句子。',0),('第二个完整句子。',0),('第一个完整句子。',1)]
    assert len(checks)==2 and result['audio_quality']['status']=='pass'


def test_pending_full_manuscript_matches_current_audit_without_legacy_scene_body(plan,tmp_path):
    from manimind.simple_console import _pending_script
    from manimind.runtime_store import _write_json
    from manimind.production_quality import script_content,fingerprint
    text='这是完整待审正文。\n\n后段承接前段结果。'
    narrative={'central_question':'问题','throughline':'推理','ending_answer':'结论'}
    rows=humanizer.text_outline(text,narrative,segment_ids=[s.id for s in plan.segments])
    folder=Path(plan.runtime_layout.session_context_root)/'new'/ 'script-preparation'
    _write_json(folder/'draft.json',{'recipe':'humanizer-editorial','writing_version':3,
        'response':{'full_narration':text,'narrative_contract':narrative,'script_outline':[]}})
    _write_json(folder/'audit.json',{'recipe':'script-preflight','response':{
        'candidate_sha256':fingerprint(script_content(rows,narrative)),'summary':'待核条件'}})
    draft,audit=_pending_script(plan,{'session_id':'new'})
    assert draft['full_narration']==text and audit['summary']=='待核条件'


def test_legacy_resume_previews_reaudit_and_keeps_original_decisions_on_disk(plan):
    from manimind.production_control import load_control,state_path
    from manimind.runtime_store import _write_json
    from manimind.artifact_store import output_path_for_key
    original={'version':1,'status':'blocked','action':'audio',
        'approvals':[{'checkpoint':'script','binding':'historical'}]}
    _write_json(state_path(plan),original)
    _write_json(output_path_for_key(plan,'old',f'{plan.project_id}.narration.script'),
        {'project_id':plan.project_id,'planner_brief':{},'script_outline':[]})
    before=state_path(plan).read_bytes()
    preview=load_control(plan)
    assert preview['action']=='facts' and preview['approvals']==[]
    assert preview['legacy_approvals']==original['approvals']
    assert preview['script_draft'] and state_path(plan).read_bytes()==before
