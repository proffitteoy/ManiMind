"""Freeze a historical 8/32 split and replay scheduling without model calls.

Replay keeps observed service times fixed. It cannot estimate provider capacity,
content quality, token savings from new prompts, or an invoice.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
import csv
from datetime import datetime
import hashlib
import heapq
import json
import math
from pathlib import Path
import re


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def number(value):
    if value in (None, ''):
        return None
    result = float(value)
    if not math.isfinite(result) or result < 0:
        raise ValueError('invalid_observation:'+str(value))
    return result


def freeze(folder):
    requests, tools, invocations = [folder/name for name in ('requests.csv','tool_calls.csv','invocations.csv')]
    jobs = defaultdict(lambda: {'operations':[], 'attempt_ids':[], 'input_tokens':0,
                               'unknown_input_tokens':0, 'historical_submitted':False})
    for path in (requests, tools, invocations):
        with path.open(encoding='utf-8-sig', newline='') as handle:
            for row in csv.DictReader(handle):
                task = row['task_id']
                if not re.fullmatch(r'render\.s\d{2}\.(html|manim)',task):
                    continue
                job = jobs[task]
                job.update(id=task, backend=task.rsplit('.',1)[1])
                if path==requests:
                    job['attempt_ids'].append(int(row['attempt_id']))
                    tokens = number(row.get('input_tokens'))
                    job['unknown_input_tokens'] += tokens is None
                    job['input_tokens'] += int(tokens or 0)
                    job['operations'].append({'at':row['start'], 'pool':'model',
                        'seconds':number(row.get('elapsed_seconds')), 'status':row['status']})
                elif path==tools:
                    seconds = number(row.get('elapsed_seconds'))
                    at = datetime.fromisoformat(row['at']).timestamp()-(seconds or 0)
                    job['operations'].append({'at':datetime.fromtimestamp(at).astimezone().isoformat(),
                        'pool':'render' if row['tool'] in {'render_candidate','evaluate_candidate'} else 'local',
                        'seconds':seconds, 'status':row['status']})
                else:
                    job['historical_submitted'] |= row.get('candidate_submitted','').lower()=='true'
    if len(jobs)!=40:
        raise ValueError('expected_exactly_40_historical_shots:'+str(len(jobs)))
    development = []
    for backend in ('html','manim'):
        ordered = sorted((job for job in jobs.values() if job['backend']==backend),
                         key=lambda job:(len(job['attempt_ids']),job['id']))
        if len(ordered)<4:
            raise ValueError('insufficient_backend_coverage:'+backend)
        normal, difficult = ordered[:2], ordered[-2:]
        for bucket, entries in (('normal',normal),('high_retry' if backend=='html' else 'complex',difficult)):
            for job in entries:
                job['stratum'] = backend+':'+bucket
                development.append(job['id'])
    for job in jobs.values():
        job['split'] = 'development' if job['id'] in development else 'holdout'
        job['operations'].sort(key=lambda op:datetime.fromisoformat(op['at']).timestamp())
    return {'schema_version':1, 'measurement_kind':'historical_fixed_service_time_replay',
        'provenance':{str(path.resolve()):sha(path) for path in (requests,tools,invocations)},
        'selection_rule':'2 lowest and 2 highest attempt-count shots per backend; fixed before tuning',
        'development':sorted(development), 'holdout':sorted(set(jobs)-set(development)),
        'quality_scope':'historical technical submission only; no new content acceptance',
        'jobs':[jobs[key] for key in sorted(jobs)]}


def replay(jobs, *, wip, admission, batch=False, render=1):
    """Deterministic FIFO resources; only the batch/commit barrier changes in A/B."""
    if min(wip,admission,render)<1:
        raise ValueError('invalid_replay_capacity')
    pending = list(range(len(jobs)))
    positions, waiting, events, finished, commits, missing = {}, [], [], {}, {}, []
    active = {'model':0,'render':0,'local':0}
    limits = {'model':admission,'render':render,'local':max(1,len(jobs))}
    peak = dict.fromkeys(active,0)
    queue_wait = defaultdict(list)
    clock, serial, batch_members = 0., 0, set()
    def launch():
        nonlocal serial, batch_members
        if batch and positions:
            return
        if batch:
            batch_members = set(pending[:wip])
        while pending and len(positions)<wip:
            index = pending.pop(0)
            positions[index] = 0
            waiting.append((serial,index,clock))
            serial += 1
    launch()
    while positions:
        for item in sorted(waiting.copy()):
            _, index, eligible = item
            operations = jobs[index]['operations']
            if positions[index]>=len(operations):
                waiting.remove(item)
                positions.pop(index)
                finished[index] = clock
                if not batch:
                    commits[index] = clock
                continue
            op = operations[positions[index]]
            if op['seconds'] is None:
                waiting.remove(item)
                positions.pop(index)
                missing.append(jobs[index]['id'])
                continue
            pool = op['pool']
            if active[pool]>=limits[pool]:
                continue
            waiting.remove(item)
            active[pool] += 1
            peak[pool] = max(peak[pool],active[pool])
            queue_wait[pool].append(clock-eligible)
            heapq.heappush(events,(clock+op['seconds'],serial,index,pool))
            serial += 1
        if not positions:
            if batch:
                commits.update({index:clock for index in batch_members if index in finished})
            launch()
            continue
        if not batch:
            before = len(pending)
            launch()
            if len(pending)!=before:
                continue
        if not events:
            if waiting:
                continue
            raise ValueError('replay_deadlock')
        clock, _, index, pool = heapq.heappop(events)
        active[pool] -= 1
        positions[index] += 1
        waiting.append((serial,index,clock))
        serial += 1
    def percentile(values,p):
        values = sorted(values)
        return values[round((len(values)-1)*p)] if values else None
    return {'wip':wip,'admission':admission,'render':render,'batch_barrier':batch,
        'replay_seconds':clock,'first_commit_seconds':min(commits.values(),default=None),
        'completed_operation_chains':len(finished),'unobserved_shots':missing,
        'historical_submitted_shots':sum(jobs[i]['historical_submitted'] for i in finished),
        'commit_delay_seconds':{jobs[i]['id']:commits[i]-end for i,end in finished.items()},
        'peak':peak,'queue_wait_seconds':{pool:{'p50':percentile(v,.5),'p95':percentile(v,.95)}
                                          for pool,v in queue_wait.items()},
        'generating_model_calls':0, 'new_quality_score':None, 'invoice':None}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode',choices=['freeze','replay'])
    parser.add_argument('input',type=Path)
    parser.add_argument('--output',required=True,type=Path)
    parser.add_argument('--split',choices=['development','holdout','all'],default='development')
    args = parser.parse_args()
    if args.output.exists():
        raise ValueError('experiment_output_already_exists')
    if args.mode=='freeze':
        result = freeze(args.input)
    else:
        manifest = json.loads(args.input.read_text(encoding='utf-8-sig'))
        for path, expected in manifest['provenance'].items():
            if sha(path)!=expected:
                raise ValueError('frozen_observations_changed:'+path)
        jobs = [j for j in manifest['jobs'] if args.split=='all' or j['split']==args.split]
        result = {'manifest_sha256':sha(args.input),'measurement_kind':manifest['measurement_kind'],
            'split':args.split,'task_ids':[j['id'] for j in jobs],'runs':{},
            'limitations':['fixed historical service times; no provider saturation model',
                'unknown/failed shots retained; historical submission is not new quality approval'],
            'not_measured':{'D/E':'requires optimized model traces, same frozen inputs and human content review',
                'persistent_codex':'requires app-server protocol and live latency/usage comparison',
                'expert_parallelism':'requires immutable candidate review traces and shared lineage budget'},
            'conditional_defaults':{'persistent_codex':False,'stage_workers':False,'extra_reviewers':False}}
        configs = [('A',3,3,True),('B',3,3,False),('B2-6',6,3,False),('B2-8',8,3,False),
                   *[(f'C-{a}',8,a,False) for a in (3,4,6,8)]]
        for name,wip,admission,batch in configs:
            result['runs'][name] = replay(jobs,wip=wip,admission=admission,batch=batch)
    args.output.parent.mkdir(parents=True,exist_ok=True)
    args.output.write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    print(json.dumps({'output':str(args.output),'measurement_kind':result['measurement_kind']},ensure_ascii=False))


if __name__=='__main__':
    main()
