"""Replay frozen HTML/Manim sources without model calls or production writes."""
from concurrent.futures import ThreadPoolExecutor
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import statistics
import time
from types import SimpleNamespace

from manimind.execution_control import _task, digest
from manimind.performance import RenderScheduler, available_resources, render_event
from manimind.runtime_store import _write_json
from manimind.swiss_production import SKILL, compose_shot, KEY_FRACTIONS
from manimind.worker_adapters import render_html_to_video, _render_scene, _manim_executable, _inspect_video, _render_environment_key


def run_batch(entries, folder, workers, threads, *, preflight=False):
    folder.mkdir(parents=True, exist_ok=False)
    (folder/'project').mkdir()
    os.environ['MANIMIND_RENDER_MAX_WORKERS'] = str(workers)
    os.environ['MANIMIND_RENDER_THREADS'] = str(threads)
    os.environ['MANIMIND_PERFORMANCE_PROFILE'] = str(folder/'profile.json')
    scheduler = RenderScheduler(len(entries), log_path=folder/'performance.jsonl')
    config = dict(scheduler.allocation)
    batch_start = time.perf_counter()
    def render(entry):
        task = entry['id']
        target = folder/task
        target.mkdir()
        token = _task.set({'root':folder/'project', 'session_id':'benchmark',
            'plan':SimpleNamespace(runtime_layout=SimpleNamespace(session_context_root=str(folder/'sessions'))),
            'identity':{'task_id':task}, 'agent_work_id':digest(entry), 'invocation_id':folder.name,
            'render_event_path':str(scheduler.event_path),
            'render_measurement':{'render_job_id':digest([folder.name, task]),
                'source_sha256':entry['source_sha256'], 'backend':entry['backend'],
                'render_key':digest([entry['source_sha256'],entry.get('shot'),_render_environment_key(entry['backend'])])}})
        try:
            render_event('task_eligible', log_path=scheduler.event_path, eligible_batch_seconds=0)
            source = Path(entry['source_file'])
            priority = entry.get('duration_seconds', 0)
            started = time.perf_counter()
            if entry['backend']=='html':
                (target/'index.html').write_text(compose_shot(json.loads(source.read_text(encoding='utf-8-sig')), entry['shot']),encoding='utf-8')
                shutil.copytree(SKILL/'fonts',target/'fonts')
                if preflight:
                    render_html_to_video(target,target/'preflight/scene.mp4',fps=1,sample_fractions=KEY_FRACTIONS,
                                         scheduler=scheduler,task_id=task,priority=priority)
                video = render_html_to_video(target,target/'scene.mp4',scheduler=scheduler,task_id=task,priority=priority)
            else:
                scene = target/'scene.py'
                scene.write_bytes(source.read_bytes())
                scene_class = entry.get('scene_class') or re.search(r'class\s+(\w+)\([^)]*Scene[^)]*\)',source.read_text(encoding='utf-8-sig'))[1]
                success, log = _render_scene(manim_bin=_manim_executable(entry['backend']), scene_file=scene,
                    scene_class=scene_class, quality=entry.get('quality','ql'), timeout=1200, media_dir=target/'media',
                    backend=entry['backend'], scheduler=scheduler,task_id=task,priority=priority)
                (target/'render.log').write_text(log,encoding='utf-8')
                if not success:
                    raise RuntimeError('manim_replay_failed:'+task)
                videos = [p for p in (target/'media').rglob(scene_class+'.mp4') if 'partial_movie_files' not in p.parts]
                if len(videos)!=1:
                    raise RuntimeError('completed_video_ambiguous:'+task)
                video = videos[0]
            quality = _inspect_video(video,{'render_scheduler':scheduler},key_times=[entry['duration_seconds']*f for f in KEY_FRACTIONS])
            return {'id':task,'elapsed_seconds':time.perf_counter()-started,'batch_finished_seconds':time.perf_counter()-batch_start,
                'source_sha256':entry['source_sha256'],'video_sha256':quality['video_sha256'],
                'fps':quality['fps'],
                'technical_status':quality.get('technical_status'),'qa_report':quality['report_path']}
        except Exception as exc:
            return {'id':task,'error':type(exc).__name__+':'+str(exc),'batch_finished_seconds':time.perf_counter()-batch_start}
        finally:
            _task.reset(token)
    with ThreadPoolExecutor(max_workers=len(entries)) as pool:
        rows = list(pool.map(render,entries))
    result = {'workers':workers,'threads':threads,'allocation':config,'cache_state':'cold_output_and_manim_cache',
        'elapsed_seconds':time.perf_counter()-batch_start,'jobs':rows,'generating_model_requests':0,
        'success':all(row.get('technical_status')=='pass' for row in rows)}
    _write_json(folder/'result.json',result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('manifest',type=Path)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--workers',type=int,nargs='+',default=[1,2,3])
    parser.add_argument('--repetitions',type=int,default=2)
    parser.add_argument('--preflight',action='store_true')
    args = parser.parse_args()
    os.environ['MANIMIND_RENDER_FPS'] = '30'
    manifest = json.loads(args.manifest.read_text(encoding='utf-8-sig'))
    entries = manifest['entries']
    if args.repetitions<1 or not entries or any(w<1 for w in args.workers):
        raise ValueError('invalid_benchmark_configuration')
    for entry in entries:
        if hashlib.sha256(Path(entry['source_file']).read_bytes()).hexdigest()!=entry['source_sha256']:
            raise ValueError('frozen_source_changed:'+entry['id'])
    args.output.mkdir(parents=True,exist_ok=False)
    hardware = available_resources()
    report = {'manifest_sha256':hashlib.sha256(args.manifest.read_bytes()).hexdigest(),'hardware':hardware,
        'renderer_keys':{backend:_render_environment_key(backend) for backend in {e['backend'] for e in entries}},
        'runs':[], 'quality_scope':'technical integrity; content acceptance is separate'}
    for repeat in range(args.repetitions):
        order = args.workers if repeat%2==0 else list(reversed(args.workers))
        for workers in order:
            threads = max(1,hardware['cpu_count']//workers)
            print(f'START repeat={repeat+1} workers={workers} threads={threads}',flush=True)
            result = run_batch(entries,args.output/f'r{repeat+1}-w{workers}',workers,threads,preflight=args.preflight)
            report['runs'].append(result)
            _write_json(args.output/'results.json',report)
            print(json.dumps({key:result[key] for key in ('workers','threads','elapsed_seconds','success')},ensure_ascii=False),flush=True)
    medians = {w:statistics.median(r['elapsed_seconds'] for r in report['runs'] if r['workers']==w)
               for w in args.workers}
    baseline = medians[min(args.workers)]
    stable = [w for w in args.workers if all(r['success'] for r in report['runs'] if r['workers']==w)
              and all(r['elapsed_seconds']<=baseline*.9 for r in report['runs'] if r['workers']==w)]
    report.update(median_seconds=medians, recommended_workers=min(stable,key=medians.get) if stable else min(args.workers),
                  selection_rule='all repeated batches pass and beat serial median by at least 10%; otherwise retain lower concurrency')
    _write_json(args.output/'results.json',report)


if __name__=='__main__':
    main()
