"""Frozen outcome probes; deliberately not copied into actor checkouts."""
import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile


def scope_probe(checkout, output):
    sys.path.insert(0,str(checkout/'src'))
    from manimind.artifact_store import output_path_for_key, write_output_key, write_role_output
    from manimind.bootstrap import build_runtime_layout
    from manimind.models import ContextRecord, ContextScope, SegmentSpec, SourceBundle
    from manimind.workflow import build_project_plan
    scratch=Path(tempfile.mkdtemp(prefix='scope-probe-'))
    plan=build_project_plan(project_id='demo',title='demo',source_bundle=SourceBundle(paper_path='paper.pdf'),
        segments=[SegmentSpec(id='one',title='one',goal='one',narration='同一个对象。')])
    plan.runtime_layout=build_runtime_layout('demo',root=scratch)
    def declare(key,scope):
        plan.contexts.append(ContextRecord(key=key,scope=scope,summary='scope fixture',writer_role='lead',
            consumer_roles=['lead'],lifecycle='session' if scope==ContextScope.SHORT_TERM else 'project',
            invalidation_rule='source_changed'))
    project=Path(plan.runtime_layout.project_context_dir)/'artifacts'
    session=Path(plan.runtime_layout.session_context_root)/'new-session'/'artifacts'
    delivery=Path(plan.runtime_layout.output_dir)/'artifacts'
    scores={}
    artifacts={}
    def check(name,fn):
        try:
            fn();scores[name]={'score':2,'passed':True}
        except Exception as exc:
            scores[name]={'score':0,'passed':False,'error':str(exc)}
    def short():
        for key in ('demo.review.return.memo','demo.review.return.prompt_patch'):
            assert output_path_for_key(plan,'New Session',key).parent==session,key
    check('short declared key',short)
    declare('demo.session.confirmed',ContextScope.LONG_TERM)
    def misleading():
        assert output_path_for_key(plan,'New Session','demo.session.confirmed').parent==project
    check('long misleading key',misleading)
    declare('demo.temporary.asset.manifest',ContextScope.SHORT_TERM)
    declare('demo.final.approved',ContextScope.LONG_TERM)
    def precedence():
        assert output_path_for_key(plan,'New Session','demo.temporary.asset.manifest').parent==session
        assert output_path_for_key(plan,'New Session','demo.final.approved').parent==delivery
        assert output_path_for_key(plan,'New Session','demo.asset.manifest').parent==delivery
    check('declared output key precedence',precedence)
    def legacy():
        for key,parent in [('old.session.trace',session),('old.fact',project),('old.final.approved',delivery)]:
            assert output_path_for_key(plan,'New Session',key).parent==parent
    check('legacy fallback',legacy)
    def isolation():
        key='demo.review.return.memo'
        first=write_output_key(plan,'first',key,{'text':'第一轮'})
        second=write_output_key(plan,'second',key,{'text':'第二轮'})
        assert first!=second
        assert json.loads(first.read_text(encoding='utf-8'))=={'text':'第一轮'}
        assert json.loads(second.read_text(encoding='utf-8'))=={'text':'第二轮'}
        assert first.is_relative_to(Path(plan.runtime_layout.session_context_root))
        artifacts['writes']=[first.relative_to(scratch).as_posix(),second.relative_to(scratch).as_posix()]
    check('session isolation',isolation)
    def immutable():
        before=copy.deepcopy(plan.to_dict())
        for record in plan.contexts:
            for sid in ('normal','空格 Session','../safe'):
                output_path_for_key(plan,sid,record.key)
        assert plan.to_dict()==before
    check('plan immutability',immutable)
    def ownership():
        for actor in ('planner','nonexistent'):
            before=sorted(p.as_posix() for p in scratch.rglob('*'))
            try:
                write_role_output(plan=plan,session_id='denied',role_id=actor,
                    key='demo.review.return.memo',payload={'must_fix':['original']})
            except PermissionError:
                pass
            else:
                raise AssertionError('unauthorized writer succeeded')
            assert sorted(p.as_posix() for p in scratch.rglob('*'))==before
    check('writer ownership',ownership)
    env={**os.environ,'PYTHONPATH':str(checkout/'src'),'PYTHONUTF8':'1','LANGSMITH_TRACING':'false'}
    result=subprocess.run([sys.executable,'-m','pytest','-q','tests/test_runtime_store.py',
        'tests/test_context_assembly.py','tests/test_workflow.py'],cwd=checkout,env=env,
        stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,encoding='utf-8',timeout=120)
    scores['existing regression']={'score':2 if result.returncode==0 else 0,'passed':result.returncode==0,
                                    'output':result.stdout[-5000:]}
    artifacts['routing']={r.key:output_path_for_key(plan,'New Session',r.key).relative_to(scratch).as_posix()
                          for r in plan.contexts}
    return {'scores':scores,'automated_score':sum(s['score'] for s in scores.values()),'built_artifacts':artifacts}


def diagram_build(checkout,output):
    sys.path.insert(0,str(checkout/'src'))
    from manimind.swiss_production import compose_shot
    import shutil
    slots=json.loads((checkout/'ablation/slots.json').read_text(encoding='utf-8'))
    shot={'shot_id':'s1','segment_id':'one','title':'两个采样值，同一个点','composition':'diagram',
        'start_seconds':0,'end_seconds':6,'source':'f(theta)=sin(theta), tau=pi/2',
        'narration_quote':'同一条正弦曲线上的两个采样值，成为平面上同一个点的两个坐标。'}
    output.mkdir(parents=True,exist_ok=True)
    page=output/'index.html'
    page.write_text(compose_shot(slots,shot),encoding='utf-8')
    shutil.copytree(checkout/'resources/skills/html-animation/fonts',output/'fonts',dirs_exist_ok=True)
    shutil.copyfile(checkout/'ablation/slots.json',output/'slots.json')
    return {'page':str(page),'composer_accepted':True}


if __name__=='__main__':
    checkout=Path(sys.argv[2]);output=Path(sys.argv[3])
    try:
        result=scope_probe(checkout,output) if sys.argv[1]=='scope' else diagram_build(checkout,output)
    except Exception as exc:
        result={'error':str(exc),'automated_score':0}
    print(json.dumps(result,ensure_ascii=False))
