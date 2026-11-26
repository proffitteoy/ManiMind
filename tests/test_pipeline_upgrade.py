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



def test_child_logs_are_streamed_and_credentials_redacted(tmp_path,monkeypatch,capsys):
    secret='private-test-token-123456789'
    monkeypatch.setenv('MANIMIND_TEST_API_KEY',secret)
    log=tmp_path/'process.log'
    result=run_logged_process([sys.executable,'-u','-c',
        'import os; print("[manimind] stage complete"); print("Bearer "+os.environ["MANIMIND_TEST_API_KEY"])'],log_path=log)
    assert result.returncode==0 and 'stage complete' in capsys.readouterr().out
    assert secret not in log.read_text(encoding='utf-8') and secret not in result.stdout
