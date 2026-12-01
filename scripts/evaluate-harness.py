"""Build a local, read-only evaluation report; never send models or approve media."""
import argparse
import csv
import hashlib
import json
import math
from pathlib import Path


CRITERIA = ['shot_goal','math_and_data','readability','audio_timing','user_requirements']


def evaluate(corpus, *, historical_csv=None, session=None, acceptance=None, calibrations=(), crash_root=None):
    entries = corpus['entries']
    history = list(csv.DictReader(Path(historical_csv).open(encoding='utf-8-sig'))) if historical_csv else []
    reviews = (acceptance or {}).get('reviews', [])
    candidates, forms = [], []
    for entry in entries:
        initial = Path(entry['source_file'])
        if hashlib.sha256(initial.read_bytes()).hexdigest()!=entry['source_sha256']:
            raise ValueError('frozen_source_changed:'+entry['id'])
        rows = [row for row in history if row['task'].split('.')[1]==entry['id']]
        final = initial
        if rows and session:
            final = next(Path(session).glob('agent-work/*/'+rows[-1]['work_id']))/'candidate.txt'
        for stage,path in [('initial',initial),('final_ds_candidate',final)]:
            sha = hashlib.sha256(path.read_bytes()).hexdigest()
            records = [r for r in reviews if r.get('shot_id')==entry['id'] and r.get('source_sha256')==sha]
            human = next((r for r in reversed(records) if r.get('authority')=='human'), None)
            status = human.get('status','unverified') if human else 'unverified'
            if status not in {'pass','fail','unverified'}:
                raise ValueError('invalid_content_status')
            if status=='pass' and any(human.get('checks',{}).get(key)!='pass' for key in CRITERIA):
                raise ValueError('content_pass_requires_all_criteria')
            if status=='fail' and (not human.get('issues') or any(
                    issue.get('time_seconds') is None and not issue.get('object') for issue in human['issues'])):
                raise ValueError('content_failure_requires_time_or_object')
            forms.append({'shot_id':entry['id'],'stage':stage,'source_sha256':sha,'authority':'human',
                          'status':status,'checks':human.get('checks',{}) if human else {key:'unverified' for key in CRITERIA},
                          'issues':human.get('issues',[]) if human else [],
                          'human_seconds':human.get('human_seconds') if human else None,
                          'title_change_origin':human.get('title_change_origin','untraceable') if human else 'untraceable'})
            candidates.append({'shot_id':entry['id'],'stage':stage,'source_file':str(path),'source_sha256':sha,
                               'content_status':status,'human_seconds':human.get('human_seconds') if human else None})
    comparisons=[]
    for path in calibrations:
        data=json.loads(Path(path).read_text(encoding='utf-8-sig'))
        runs=[]
        for run in data['runs']:
            completed=[row['batch_finished_seconds'] for row in run['jobs']]
            runs.append({key:run[key] for key in ('workers','threads','elapsed_seconds','success')}
                        | {'technical_pass':sum(row.get('technical_status')=='pass' for row in run['jobs']),
                           'tasks':len(run['jobs']), 'batch_entry_to_completion_p95_seconds':sorted(completed)[math.ceil(.95*len(completed))-1]})
        comparisons.append({'evidence':str(path),'manifest_sha256':data['manifest_sha256'],
                            'runs':runs,'recommended_workers':data.get('recommended_workers')})
    faults=[]
    if crash_root:
        for path in Path(crash_root).rglob('restart-result.json'):
            row=json.loads(path.read_text(encoding='utf-8'))
            if not row.get('window'):
                continue
            effects=json.loads((path.parent/'render-effects.json').read_text(encoding='utf-8'))['count']
            auto=row['window'] in {'validated','completed','submitted'}
            expected='submitted' if auto else 'blocked'
            faults.append({'window':row['window'],'media_mode':row['media_mode'],'status':row['status'],
                'safety_pass':effects==1 and row['status']==expected, 'automatic_completion_applicable':auto,
                'automatically_completed':auto and row['status']=='submitted','evidence':str(path)})
    accepted=sum(c['stage']=='final_ds_candidate' and c['content_status']=='pass' for c in candidates)
    return {'scope':'offline source replay and local fault verification',
        'model_pair_experiment':{'status':'not_executed_by_user_instruction','new_model_requests':0},
        'candidates':candidates,'acceptance_template':{'criteria':CRITERIA,'reviews':forms},
        'content_success':{'accepted_unique_shots':accepted,'total_unique_shots':len(entries),
            'unverified_final_shots':sum(c['stage']=='final_ds_candidate' and c['content_status']=='unverified' for c in candidates)},
        'cost_per_accepted_shot':None, 'cost_status':'no priced paired generation baseline',
        'render_comparisons':comparisons,'faults':faults,
        'fault_safety':{'passed':sum(f['safety_pass'] for f in faults),'total':len(faults)},
        'automatic_recovery':{'completed':sum(f['automatically_completed'] for f in faults),
                              'applicable':sum(f['automatic_completion_applicable'] for f in faults)},
        'overall_harness_verdict':'INCONCLUSIVE',
        'limitations':['technical pass is not content acceptance','historical generation mixed implementations',
                      'no actual DS image or paired generation experiment was authorized',
                      '18 dependent shots are not 18 independent batches; nearest-rank P95 is their maximum']}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('corpus',type=Path)
    parser.add_argument('--historical-csv',type=Path)
    parser.add_argument('--session',type=Path)
    parser.add_argument('--acceptance',type=Path)
    parser.add_argument('--calibration',type=Path,nargs='*',default=[])
    parser.add_argument('--crash-root',type=Path)
    parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args()
    corpus=json.loads(args.corpus.read_text(encoding='utf-8-sig'))
    acceptance=json.loads(args.acceptance.read_text(encoding='utf-8-sig')) if args.acceptance else None
    report=evaluate(corpus,historical_csv=args.historical_csv,session=args.session,acceptance=acceptance,
                    calibrations=args.calibration,crash_root=args.crash_root)
    args.output.mkdir(parents=True,exist_ok=True)
    template=report.pop('acceptance_template')
    (args.output/'acceptance-template.json').write_text(json.dumps(template,ensure_ascii=False,indent=2),encoding='utf-8')
    (args.output/'report.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    lines=['# Harness 离线评估','',f"总体验证：{report['overall_harness_verdict']}",'',
           '本次仅做冻结源码渲染、技术完整性、缓存与故障验证。按用户选择未执行 DS 请求及18×2生成实验。',
           '内容验收未提供人工记录时保留 unverified；每已验收镜头成本为未知。','',
           '| 镜头 | 初始内容 | 最终DS候选内容 |','| --- | --- | --- |']
    for entry in corpus['entries']:
        rows=[r for r in report['candidates'] if r['shot_id']==entry['id']]
        lines.append(f"| {entry['id']} | {rows[0]['content_status']} | {rows[1]['content_status']} |")
    lines.extend(['','## 同源码渲染对照','', '| Workers | Threads | 批次秒数 | 技术通过 |', '| --- | --- | --- | --- |'])
    for comparison in report['render_comparisons']:
        for row in comparison['runs']:
            lines.append(f"| {row['workers']} | {row['threads']} | {row['elapsed_seconds']:.3f} | {row['technical_pass']}/{row['tasks']} |")
    safety,auto=report['fault_safety'],report['automatic_recovery']
    lines.extend(['','## 恢复','',f"安全性 {safety['passed']}/{safety['total']}；可自动恢复场景完成 {auto['completed']}/{auto['applicable']}。",'',
        '正确阻断的未知副作用只计安全性，不计自动完成。请求对账时间与人工处理时间没有数据时不填0。'])
    (args.output/'report.md').write_text('\n'.join(lines)+'\n',encoding='utf-8')
    print(json.dumps({'verdict':report['overall_harness_verdict'],'content':report['content_success'],
                      'safety':safety,'automatic_recovery':auto},ensure_ascii=False))


if __name__=='__main__':
    main()
