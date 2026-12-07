"""Durable request accounting, explicit policies and exact-response reuse.

The project ledger is authoritative across threads, processes and sessions.  A
successful HTTP response is stored before parsing; an interrupted send remains
unknown and retains its reservation.  No transport retries outside this module.
"""
from __future__ import annotations

from contextlib import contextmanager
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextvars import ContextVar, copy_context
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
import time
from typing import Any, Callable
from functools import wraps
from threading import RLock
from uuid import uuid4


PART_LABELS = {
    'facts': '资料研究', 'narrative': '叙事路线选择', 'script': '讲稿编写与复核',
    'audio': '配音与实测对齐', 'storyboard': '镜头规划', 'samples': '代表样片制作',
    'batch': '画面批量制作', 'repair': '局部返工', 'captions': '字幕制作',
    'final': '交付准备', 'delivery': '成片交付',
    'spoken-reading': '数学读法转换', 'spoken-reading-audit': '数学读法独立审核',
    'prosody': '配音断句与停顿', 'prosody-audit': '断句独立审核',
    'explorer-findings': '读取资料', 'lead-summary': '汇总研究', 'planner-brief': '讲解规划',
    'narrative-options': '拟定叙事路线', 'continuous-script': '撰写完整讲稿',
    'humanizer-editorial': '讲稿语言编辑', 'script-preflight': '讲稿独立审核',
    'script-repair': '讲稿定向修订', 'coordinator-storyboard': '讲稿结构整理',
    'approved-visual-plan': '视觉规划', 'audio-visual-plan': '按实测录音规划镜头',
    'visual-preparation': '画面方案与代码准备',
    'swiss-shot-plan': '卡片墙镜头设计', 'review-draft': '汇总全片审核',
    'visual-unit-review': '镜头图片独立审核', 'html-worker': 'HTML 画面制作',
    'svg-worker': 'SVG 画面制作', 'manim-generate': 'Manim 动画制作',
    'manim-repair': 'Manim 动画修复', 'ingest': '导入资料', 'humanizer': '核对原文证据',
    'run-to-review': '推进制作',
}
_progress_lock = RLock()
_progress_context = ContextVar('production_progress', default={})


@contextmanager
def progress_scope(**values):
    token = _progress_context.set({**_progress_context.get(), **values})
    try:
        yield
    finally:
        _progress_context.reset(token)


@contextmanager
def progress_operation(task, label, **values):
    """Observe an actual local operation; exceptions always win over counters."""
    parent = _progress_context.get().get('execution_id')
    with progress_scope(execution_id=uuid4().hex, parent_id=parent, **values):
        started = time.perf_counter()
        progress_event('operation', task, label, state='started')
        try:
            yield
        except BaseException as exc:
            progress_event('operation', task, label, state='failed', detail=str(exc)[:600],
                           elapsed_seconds=time.perf_counter()-started)
            raise
        else:
            progress_event('operation', task, label, state='completed',elapsed_seconds=time.perf_counter()-started)


def progress_event(kind, task, label, *, state='progress', **data):
    """Versioned observations; checkpoints, receipts and the ledger own truth."""
    try:
        context = json.loads(os.environ.get('MANIMIND_PROGRESS_CONTEXT', '{}'))
    except ValueError:
        context = {}
    context.update(_progress_context.get())
    scope = current_task()
    if scope:
        context.setdefault('execution_id', scope['invocation_id'])
        context.setdefault('object_id', scope['identity']['target'] or scope['identity']['task_id'])
        context.setdefault('event_path', str(scope['root']/'progress-events.jsonl'))
    if kind == 'phase' and state == 'started':
        context.update(part=data.get('action') or data.get('part'), stage_run_id=uuid4().hex)
        _progress_context.set(dict(context))
    path = context.pop('event_path', None) or os.environ.get('MANIMIND_PROGRESS_PATH')
    row = {'schema_version': 2, 'event_id': uuid4().hex, 'at': now(),
           'run_id': os.environ.get('MANIMIND_RUN_ID', str(os.getpid())),
           **context, 'kind': kind, 'task': task, 'label': label, 'state': state, **data}
    if scope and kind == 'task' and row.get('execution_id') == scope['invocation_id']:
        scope['_progress_label'], scope['_progress_state'] = label, state
    raw = redact_log(json.dumps(row, ensure_ascii=False))
    with _progress_lock:
        if path:
            destination = Path(path)
            destination.parent.mkdir(parents=True, exist_ok=True)
            with destination.open('a', encoding='utf-8') as handle:
                handle.write(raw+'\n')
        if data.get('display') is False or os.environ.get('MANIMIND_PROGRESS_LOG', '1').lower() in {'0', 'false', 'off', 'no'}:
            return
        if kind == 'heartbeat':
            return
        if os.environ.get('MANIMIND_PROGRESS_EVENTS') == '1':
            print('[manimind-progress] ' + raw, flush=True)
        else:
            counts = (f" {data['completed']:g}/{data['total']:g}{data.get('unit', '项')}"
                      if data.get('total') else '')
            detail = (' · ' + str(data['detail'])) if data.get('detail') else ''
            if kind=='resources':
                detail = f" · 运行 {data.get('active',0)}/{data.get('workers',0)} · 排队 {data.get('queued',0)}"
            verb = {'started': '开始', 'completed': '完成', 'failed': '失败'}.get(state, '进行中')
            print(f'[manimind] {verb} · {label}{counts}{detail}', flush=True)


def worker_limit(name: str, default: int = 3) -> int:
    try:
        return max(1, int(os.environ.get(name, str(default))))
    except ValueError:
        return default


def bounded_map(function, items, *, max_workers: int = 3, progress_label=None,
                before_submit=None, on_completed=None) -> list:
    """Keep input order, with only one in-flight item per worker."""
    items = list(items)
    completed = 0
    def report(state='progress', active=0):
        if progress_label:
            progress_event('group', progress_label, progress_label, state=state,
                completed=completed, total=len(items), active=active,
                workers=min(max_workers, len(items)))
    report('started')
    if max_workers <= 1 or len(items) <= 1:
        results = []
        try:
            for index, item in enumerate(items):
                report(active=1)
                if before_submit:
                    before_submit(index,item)
                results.append(function(item))
                if on_completed:
                    on_completed(index,results[-1])
                completed += 1
                report(active=0)
        except BaseException:
            report('failed')
            raise
        report('completed')
        return results
    results = [None] * len(items)
    remaining = iter(enumerate(items))
    with ThreadPoolExecutor(max_workers=min(max_workers, len(items))) as pool:
        pending = {}
        try:
            for _ in range(min(max_workers, len(items))):
                index, item = next(remaining)
                if before_submit:
                    before_submit(index,item)
                pending[pool.submit(copy_context().run, function, item)] = index
            report(active=len(pending))
            while pending:
                done, _ = wait(pending, return_when=FIRST_COMPLETED)
                for future in done:
                    index = pending.pop(future)
                    results[index] = future.result()
                    if on_completed:
                        on_completed(index,results[index])
                    completed += 1
                for _ in done:
                    entry = next(remaining, None)
                    if entry is not None:
                        index, item = entry
                        if before_submit:
                            before_submit(index,item)
                        pending[pool.submit(copy_context().run, function, item)] = index
                report(active=len(pending))
        except BaseException:
            for future in pending:
                future.cancel()
            report('failed')
            raise
    report('completed')
    return results


def redact_log(text: str) -> str:
    import re
    for key, value in os.environ.items():
        if any(part in key.upper() for part in ('API_KEY','TOKEN','SECRET','PASSWORD')) and len(value)>=8:
            text = text.replace(value, '<redacted>')
    return re.sub(r'(?i)(Bearer\s+)[A-Za-z0-9._~+/-]+', r'\1<redacted>', text)


def _create_windows_process_job():
    """Return a non-inheritable job that owns this invocation's process tree."""
    import ctypes
    from ctypes import wintypes

    class BasicLimits(ctypes.Structure):
        _fields_ = [('PerProcessUserTimeLimit', ctypes.c_longlong),
            ('PerJobUserTimeLimit', ctypes.c_longlong), ('LimitFlags', wintypes.DWORD),
            ('MinimumWorkingSetSize', ctypes.c_size_t), ('MaximumWorkingSetSize', ctypes.c_size_t),
            ('ActiveProcessLimit', wintypes.DWORD), ('Affinity', ctypes.c_size_t),
            ('PriorityClass', wintypes.DWORD), ('SchedulingClass', wintypes.DWORD)]

    class IOCounters(ctypes.Structure):
        _fields_ = [(name, ctypes.c_ulonglong) for name in (
            'ReadOperationCount', 'WriteOperationCount', 'OtherOperationCount',
            'ReadTransferCount', 'WriteTransferCount', 'OtherTransferCount')]

    class ExtendedLimits(ctypes.Structure):
        _fields_ = [('BasicLimitInformation', BasicLimits), ('IoInfo', IOCounters),
            ('ProcessMemoryLimit', ctypes.c_size_t), ('JobMemoryLimit', ctypes.c_size_t),
            ('PeakProcessMemoryUsed', ctypes.c_size_t), ('PeakJobMemoryUsed', ctypes.c_size_t)]

    api = ctypes.WinDLL('kernel32', use_last_error=True)
    for name, args, result in (
        ('CreateJobObjectW', [ctypes.c_void_p, wintypes.LPCWSTR], wintypes.HANDLE),
        ('SetInformationJobObject', [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD], wintypes.BOOL),
        ('AssignProcessToJobObject', [wintypes.HANDLE, wintypes.HANDLE], wintypes.BOOL),
        ('TerminateJobObject', [wintypes.HANDLE, wintypes.UINT], wintypes.BOOL),
        ('QueryInformationJobObject', [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)], wintypes.BOOL),
        ('IsProcessInJob', [wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL)], wintypes.BOOL),
        ('CloseHandle', [wintypes.HANDLE], wintypes.BOOL),
    ):
        function = getattr(api, name)
        function.argtypes, function.restype = args, result
    job = api.CreateJobObjectW(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    limits = ExtendedLimits()
    limits.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not api.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
        error = ctypes.WinError(ctypes.get_last_error())
        api.CloseHandle(job)
        raise error
    return job, api


def _windows_job_process_ids(job, api, deadline):
    import ctypes
    from ctypes import wintypes

    capacity = 16
    while True:
        class ProcessIds(ctypes.Structure):
            _fields_ = [('assigned', wintypes.DWORD), ('count', wintypes.DWORD),
                        ('pids', ctypes.c_size_t * capacity)]

        ids = ProcessIds()
        if api.QueryInformationJobObject(job, 3, ctypes.byref(ids), ctypes.sizeof(ids), None):
            if ids.count >= ids.assigned:
                return ids.pids[:ids.count]
        else:
            error = ctypes.get_last_error()
            if error not in (122, 234):  # ERROR_INSUFFICIENT_BUFFER, ERROR_MORE_DATA
                raise ctypes.WinError(error)
        if time.monotonic() >= deadline:
            raise TimeoutError('owned_process_job_snapshot_timeout')
        capacity = max(capacity * 2, ids.assigned)


def _terminate_windows_process_job(job, api):
    """Terminate the job and wait for the process objects, not just job accounting."""
    import _winapi
    import ctypes
    from ctypes import wintypes

    class Accounting(ctypes.Structure):
        _fields_ = [(name, ctypes.c_longlong) for name in (
            'TotalUserTime', 'TotalKernelTime', 'ThisPeriodTotalUserTime', 'ThisPeriodTotalKernelTime')]
        _fields_ += [(name, wintypes.DWORD) for name in (
            'TotalPageFaultCount', 'TotalProcesses', 'ActiveProcesses', 'TotalTerminatedProcesses')]

    deadline = time.monotonic() + 5
    handles = []
    try:
        # The job may report zero active members before their process handles
        # signal. Open handles while the job still exposes the descendant PIDs.
        try:
            for pid in _windows_job_process_ids(job, api, deadline):
                try:
                    synchronize, query_limited = 0x00100000, 0x1000
                    handle = _winapi.OpenProcess(synchronize | query_limited, False, pid)
                except OSError as exc:
                    if exc.winerror == 87:  # The process disappeared during the snapshot.
                        continue
                    raise
                handles.append(handle)
                in_job = wintypes.BOOL()
                if not api.IsProcessInJob(handle, job, ctypes.byref(in_job)):
                    raise ctypes.WinError(ctypes.get_last_error())
                if not in_job.value:  # The PID was recycled before OpenProcess.
                    handles.pop()
                    _winapi.CloseHandle(handle)
        finally:
            # Terminate the entire job even if collecting a handle failed or
            # another child was launched after the PID snapshot.
            if not api.TerminateJobObject(job, 1):
                raise ctypes.WinError(ctypes.get_last_error())

        for handle in handles:
            remaining_ms = max(0, int((deadline - time.monotonic()) * 1000))
            if _winapi.WaitForSingleObject(handle, remaining_ms) != _winapi.WAIT_OBJECT_0:
                raise TimeoutError('owned_process_job_exit_timeout')

        while True:
            accounting = Accounting()
            if not api.QueryInformationJobObject(job, 1, ctypes.byref(accounting), ctypes.sizeof(accounting), None):
                raise ctypes.WinError(ctypes.get_last_error())
            if accounting.ActiveProcesses == 0:
                return
            if time.monotonic() >= deadline:
                raise TimeoutError('owned_process_job_exit_timeout')
            time.sleep(.01)
    finally:
        for handle in handles:
            _winapi.CloseHandle(handle)


def run_logged_process(command, *, log_path=None, env=None, timeout=None, stop_path=None,
                       stdin_path=None, cwd=None, progress_label=None, on_output=None, progress_task=None):
    """Stream diagnostics to disk; show real progress and a 15 second heartbeat."""
    import queue
    import subprocess
    import threading
    from collections import deque
    from .performance import render_event
    if stop_path is None and current_task() is not None:
        stop_path = current_task()['root']/'stop-requested'
    if stop_path is not None and Path(stop_path).exists():
        raise RequestBlocked('execution_stop_requested')
    context = _progress_context.get()
    if context:
        env = dict(os.environ if env is None else env)
        env['MANIMIND_PROGRESS_CONTEXT'] = json.dumps({k:v for k,v in context.items() if k != 'execution_id'})
    started, last = time.monotonic(), time.monotonic()
    messages, lines = queue.Queue(maxsize=2048), deque(maxlen=16000)
    flags = subprocess.CREATE_NO_WINDOW if os.name=='nt' else 0
    job, job_api, child = None, None, None
    handle, input_handle = None, None
    if log_path:
        Path(log_path).parent.mkdir(parents=True,exist_ok=True)
        handle = Path(log_path).open('a',encoding='utf-8')
    try:
        if os.name=='nt':
            import ctypes
            import psutil
            job, job_api = _create_windows_process_job()
            flags |= 0x4  # CREATE_SUSPENDED: assign ownership before the child can spawn.
        if stdin_path is not None:
            input_handle = Path(stdin_path).open('rb')
        child = subprocess.Popen(command,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,
            stdin=input_handle, cwd=cwd,
            text=True,encoding='utf-8',errors='replace',env=env,creationflags=flags,
            start_new_session=os.name!='nt')
        if job is not None:
            if not job_api.AssignProcessToJobObject(job, int(child._handle)):
                raise ctypes.WinError(ctypes.get_last_error())
            psutil.Process(child.pid).resume()
        process_started = time.monotonic()
        process_started_at = now()
        render_event('process_started', process_pid=child.pid)
    except BaseException:
        if job is not None:job_api.CloseHandle(job)
        if child is not None:
            child.kill()
            child.wait()
            child.stdout.close()
        if handle:handle.close()
        raise
    finally:
        if input_handle:input_handle.close()
    output_closed = threading.Event()
    def enqueue(line):
        while not output_closed.is_set():
            try:
                messages.put(line, timeout=.2)
                return
            except queue.Full:
                pass
    def collect():
        try:
            for line in child.stdout:
                enqueue(line)
                if output_closed.is_set():
                    break
        finally:
            enqueue(None)
    collector = threading.Thread(target=collect,daemon=True)
    collector.start()
    peak_memory, last_memory, peak_threads = 0, 0, 0
    sampled_cpu = {}
    minimum_available_memory = None
    try:
        import psutil
    except ImportError:
        observed_process = None
    else:
        try:
            observed_process = psutil.Process(child.pid)
        except psutil.Error:
            observed_process = None
    host_cpu_start = psutil.cpu_times() if observed_process is not None else None
    def terminate_tree():
        if job is not None:
            _terminate_windows_process_job(job, job_api)
        else:
            import signal
            # The new session belongs to this invocation, including children
            # whose parent has exited before cancellation is observed.
            try:
                os.killpg(child.pid, signal.SIGTERM)
                time.sleep(.2)
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
    try:
        finished = False
        while not finished or child.poll() is None:
            if stop_path is not None and Path(stop_path).exists():
                raise RequestBlocked('execution_stop_requested')
            if observed_process is not None and time.monotonic()-last_memory >= .5:
                last_memory = time.monotonic()
                try:
                    processes = [p for p in [observed_process, *observed_process.children(recursive=True)] if p.is_running()]
                    peak_memory = max(peak_memory, sum(p.memory_info().rss for p in processes))
                    peak_threads = max(peak_threads, sum(p.num_threads() for p in processes))
                    for process in processes:
                        cpu = process.cpu_times()
                        sampled_cpu[process.pid] = max(sampled_cpu.get(process.pid,0), cpu.user+cpu.system)
                    free_memory = psutil.virtual_memory().available
                    minimum_available_memory = min(minimum_available_memory or free_memory, free_memory)
                except (psutil.Error, OSError):
                    pass
            if timeout and time.monotonic()-started>timeout:
                raise subprocess.TimeoutExpired(command,timeout)
            try:
                line = messages.get(timeout=.2)
            except queue.Empty:
                line = ''
            if line is None:
                finished = True
            elif line:
                safe = redact_log(line)
                lines.append(safe)
                if handle:
                    handle.write(safe); handle.flush()
                handled = on_output(safe) if on_output else False
                if progress_task and not safe.startswith('[manimind-progress]'):
                    import re
                    match = re.search(r'(\d+)\s*/\s*(\d+)', safe)
                    if match and ('Animation ' in safe or 'frame ' in safe):
                        animation=re.search(r'Animation\s+(\d+)',safe)
                        progress_event('task', progress_task, progress_label or '渲染',
                            step='manim.animation.'+animation.group(1) if animation else 'render.frames',
                            completed=int(match.group(1)),total=int(match.group(2)),unit='帧',
                            detail=('动画 '+str(int(animation.group(1))+1)+' · ' if animation else '')+safe.strip()[:180])
                if not handled and safe.startswith('[manimind-progress] '):
                    if os.environ.get('MANIMIND_PROGRESS_EVENTS')=='1':
                        print(safe.rstrip(),flush=True)
                    else:
                        try:
                            event=json.loads(safe[len('[manimind-progress] '):])
                            progress_event(**event)
                        except (ValueError,TypeError,KeyError):
                            pass
                elif not handled and safe.startswith('[manimind]'):
                    print(safe.rstrip(),flush=True)
                elif not handled and safe.startswith('{'):
                    try:
                        row = json.loads(safe)
                        if 'chunk' in row and 'quality' in row:
                            print(f'[manimind] 配音块 {row["chunk"]+1}，候选 {row.get("attempt",0)+1}：'
                                  +('通过' if row['quality']['status']=='pass' else '自动返修'),flush=True)
                    except (ValueError,KeyError,TypeError):
                        pass
            if on_output:
                on_output(None)
            if not finished and child.poll() is None and time.monotonic()-last>=15:
                elapsed=int(time.monotonic()-started)
                clock=f'{elapsed//3600:02d}:{elapsed//60%60:02d}:{elapsed%60:02d}'
                if not on_output:
                    print(f'[manimind][{progress_label or "外部任务"}] 仍在处理，已用时 {clock}',flush=True)
                progress_event('heartbeat', f'process.{child.pid}', '已观测本地执行进程', process_id=child.pid)
                last=time.monotonic()
        result = subprocess.CompletedProcess(command,child.wait(),''.join(lines),'')
        process_finished_at = now()
        process_seconds = time.monotonic()-process_started
        render_event('process_finished', process_pid=child.pid, returncode=result.returncode,
                     process_seconds=process_seconds)
        result.metrics = {'elapsed_seconds':time.monotonic()-started, 'peak_memory_bytes':peak_memory,
                          'process_started_at':process_started_at, 'process_finished_at':process_finished_at,
                          'process_startup_seconds':process_started-started,
                          'process_seconds':process_seconds, 'peak_process_threads':peak_threads,
                          'sampled_process_cpu_seconds':sum(sampled_cpu.values()),
                          'system_memory_available_min_bytes':minimum_available_memory}
        if host_cpu_start is not None:
            host_cpu_end = psutil.cpu_times()
            total = sum(host_cpu_end)-sum(host_cpu_start)
            idle = host_cpu_end.idle-host_cpu_start.idle
            result.metrics['system_cpu_utilization_percent'] = (100*(1-idle/total) if total>0 else None)
        return result
    except BaseException as exc:
        if stop_path and isinstance(exc, KeyboardInterrupt):
            Path(stop_path).write_text('stop',encoding='utf-8')
        if isinstance(exc, KeyboardInterrupt):
            print('正在停止；等待本轮执行进程退出。', flush=True)
        terminate_tree()
        try:
            child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            child.kill(); child.wait()
        render_event('process_finished', process_pid=child.pid, returncode=child.returncode,
                     process_seconds=time.monotonic()-process_started, error_type=type(exc).__name__)
        exc.metrics = {'process_started_at': process_started_at, 'process_finished_at': now(),
                       'process_startup_seconds': process_started-started,
                       'process_seconds': time.monotonic()-process_started,
                       'elapsed_seconds': time.monotonic()-started}
        raise
    finally:
        output_closed.set()
        try:
            if job is not None:
                try:
                    _terminate_windows_process_job(job, job_api)
                finally:
                    job_api.CloseHandle(job)
            else:
                terminate_tree()
        finally:
            collector.join(timeout=1)
            child.stdout.close()
            if handle:
                handle.close()


def run_ffmpeg(command, *, task, label, duration=None, log_path=None, stop_path=None, timeout=7200):
    """FFmpeg's end marker is a counter, not proof of a successful exit."""
    with progress_scope(execution_id=uuid4().hex, object_id=task, object_label=label):
        progress_event('operation', task, label, state='started')
        def observe(line):
            if not line:
                return True
            key, _, value = line.strip().partition('=')
            if key in {'out_time_us', 'out_time_ms'}:
                try:
                    position = int(value)/1_000_000
                except ValueError:
                    return True
                counts = {'completed': position, 'total': duration, 'unit': '秒'} if duration else {}
                progress_event('operation', task, label, step=task, **counts,
                               detail=f'当前操作处理至 {position:.2f} 秒')
            elif key == 'progress' and value == 'end':
                progress_event('operation', task, label, state='checking', detail='编码输出结束，等待退出与文件校验')
            return True
        try:
            result = run_logged_process([command[0], '-progress', 'pipe:1', '-nostats', *command[1:]],
                log_path=log_path, stop_path=stop_path, timeout=timeout, on_output=observe)
        except BaseException as exc:
            progress_event('operation', task, label, state='failed', detail=str(exc)[:600])
            raise
        progress_event('operation', task, label, state='failed' if result.returncode else 'completed',
                       detail=f'进程退出码 {result.returncode}；产物有效性由后续校验确认')
        result.stderr = result.stdout
        return result


class RequestBlocked(RuntimeError):
    pass


_task: ContextVar[dict | None] = ContextVar('request_task', default=None)

# Input/image sizes guide batching and lossless packing, not default admission.
# Output length belongs to the provider unless the project explicitly sets it.
PROFILES = {
    'research': dict(input_bytes=300_000, output_tokens=None, images=0, effort='low'),
    'script': dict(input_bytes=240_000, output_tokens=None, images=0, effort='low'),
    'text_audit': dict(input_bytes=200_000, output_tokens=None, images=0, effort='high'),
    'audit': dict(input_bytes=200_000, output_tokens=None, images=8, effort='high'),
    'visual_audit': dict(input_bytes=160_000, output_tokens=None, images=8, effort='low'),
    'html': dict(input_bytes=100_000, output_tokens=None, images=0, effort='low'),
    'manim': dict(input_bytes=120_000, output_tokens=None, images=0, effort='low'),
    'svg': dict(input_bytes=100_000, output_tokens=None, images=0, effort='low'),
    'tts': dict(input_bytes=30_000, output_tokens=0, images=0, effort=None),
}


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                    separators=(',', ':')).encode()).hexdigest()


def work_input_sha256(name: str) -> str | None:
    """Hash frozen file inputs or the explicitly named local speech settings."""
    if name == 'local_speech_configuration':
        return digest({key:os.environ.get(key) for key in (
            'MANIMIND_LOCAL_SPEECH_PYTHON','MANIMIND_LOCAL_TTS_MODEL_DIR','MANIMIND_LOCAL_ASR_MODEL_DIR',
            'MANIMIND_LOCAL_SPEECH_REFERENCE_AUDIO','MANIMIND_AUDIO_TRANSCRIPT_COMMAND','MANIMIND_LOCAL_SPEECH_TIMEOUT',
            'MANIMIND_TTS_CPU_THREADS','MANIMIND_ASR_CPU_THREADS','MANIMIND_TTS_ATTENTION',
            'MANIMIND_PERFORMANCE_PROFILE','MANIMIND_STREAM_AUDIO',
            'MANIMIND_STREAM_WINDOW_SECONDS','MANIMIND_STREAM_OVERLAP_SECONDS',
            'MANIMIND_STREAM_STEP_SECONDS','MANIMIND_STREAM_TTS_MEMORY_MB','MANIMIND_STREAM_ASR_MEMORY_MB')})
    if name == 'stream_speech_settings':
        from .streaming_audio import settings
        return digest(settings())
    path = Path(name)
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def current_task() -> dict | None:
    return _task.get()


def repair_limit(plan=None) -> int:
    """Corrections per invocation; explicit project send and cost limits still apply."""
    scope = current_task()
    if scope is not None and (plan is None or scope['root'] == Path(plan.runtime_layout.project_context_dir)):
        policy = scope['policy']
    elif plan is not None:
        path = Path(plan.runtime_layout.project_context_dir)/'execution-policy.json'
        policy = json.loads(path.read_text(encoding='utf-8')) if path.is_file() else {}
    else:
        policy = {}
    limit = policy.get('max_repair_rounds', 3)
    if type(limit) is not int or limit < 0:
        raise RequestBlocked('invalid_repair_limit')
    return limit


def _revision(plan) -> Any:
    from .production_control import load_control
    state = load_control(plan)
    return state.get('revisions', {})


def controlled_role(function):
    """Scope initial generation and schema repair to the same durable allowance."""
    @wraps(function)
    def call(*args, **kwargs):
        plan, session = kwargs['plan'], kwargs['session_id']
        role = kwargs.get('role_id') or args[0].role_id
        stage = kwargs['stage'].value
        recipe = kwargs.get('recipe') or args[0].recipe
        payload = kwargs.get('payload', {})
        if not kwargs.get('role_id') and plan.production_context is None:
            raise RequestBlocked('role_execution_requires_frozen_production_work')
        phase = 'final' if payload.get('mathematical_audit') and payload.get('baseline') else 'initial'
        paths = plan.source_bundle.source_paths()
        sources = {str(p): hashlib.sha256(Path(p).read_bytes()).hexdigest() for p in paths if Path(p).is_file()}
        # Candidate edits constitute a new audit task; transport/format repair
        # of the same candidate remains in the original allowance.
        revisions = _revision(plan)
        # Audio/visual feedback cannot create a newly purchasable facts task.
        revision = {'facts':revisions.get('facts',0)} if stage=='summarize' else revisions
        deps = {'sources': sources, 'revision': revision,
                'candidate': payload.get('candidate_sha256'),
                'operation_key':payload.get('operation_key'),
                'segments': [(s.id, s.narration, s.formulas) for s in plan.segments]}
        if (plan.production_context or {}).get('stream_candidate'):
            from .streaming_audio import require_candidate
            deps['stream_candidate'] = require_candidate(plan)
        if plan.source_bundle.creative_brief:
            deps['creative_brief'] = plan.source_bundle.creative_brief
            deps['narrative'] = (plan.production_context or {}).get('versions', {}).get('narrative')
        if payload.get('audit_scope') is not None:
            deps['audit_scope'] = payload['audit_scope']
        profile=profile_for(role,stage,recipe.name)
        if recipe.name=='visual-unit-review' and payload.get('requires_math_review'):
            profile='audit'
        partition = None
        if payload.get('operation_key') is not None and (stage=='summarize' or recipe.name=='visual-unit-review'):
            keys = ([payload['operation_key']] if stage=='summarize' else
                    [unit['unit_id'] for unit in payload.get('units',[])])
            if keys:
                partition = {'context':digest({key:value for key,value in deps.items() if key!='operation_key'}),
                             'keys':keys}
        documents = payload.get('documents', [])
        chunk = documents[0] if len(documents) == 1 and isinstance(documents[0], dict) else {}
        research = stage == 'summarize'
        label = (Path(chunk['path']).name + f" · {chunk.get('start_char', 0)}–{chunk.get('end_char', '?')} 字符"
                 if research and chunk.get('path') and payload.get('operation_key') else
                 '研究归并 / 证据核对' if research else
                 '完整讲稿' if recipe.name in {'continuous-script', 'script-preflight', 'script-repair', 'humanizer-editorial'} else
                 PART_LABELS.get(recipe.name, recipe.name))
        with progress_scope(object_id=payload.get('operation_key') or ('research.summary' if research else
                            'narration.script' if 'script' in recipe.name or recipe.name == 'humanizer-editorial' else recipe.name),
                            object_label=label, object_kind='source_chunk' if chunk and research else 'work'):
            with request_task(plan, session, task_id=kwargs.get('task_id', 'role-exec'), stage=stage,
                              profile=profile, dependencies=deps,
                              recipe=recipe.name + ':' + phase, partition=partition,
                              lineage_target=payload.get('lineage_target') or payload.get('shot_id')):
                return function(*args, **kwargs)
    return call


def profile_for(role: str, stage: str = '', recipe: str = '') -> str:
    if role == 'reviewer':
        return 'visual_audit' if recipe=='visual-unit-review' else 'text_audit'
    if role.endswith('_worker'):
        return role.removesuffix('_worker')
    return 'research' if stage == 'summarize' else 'script'


@contextmanager
def request_task(plan, session_id: str, *, task_id: str, stage: str,
                 profile: str, dependencies: Any, target: str = '', recipe: str = '',
                 partition: dict | None = None, lineage_target: str | None = None):
    root = Path(plan.runtime_layout.project_context_dir)
    if (getattr(plan,'production_context',None) or {}).get('stream_candidate'):
        from .streaming_audio import require_candidate
        root = Path(require_candidate(plan)['parent_project_dir'])
    if (root/'stop-requested').exists():
        raise RequestBlocked('execution_stop_requested')
    policy_path = root / 'execution-policy.json'
    policy = json.loads(policy_path.read_text(encoding='utf-8')) if policy_path.exists() else {}
    resources = {**PROFILES[profile], **policy.get('profiles', {}).get(profile, {})}
    for key,minimum in [('input_bytes',1),('output_tokens',0),('images',0)]:
        value=resources.get(key)
        if key=='output_tokens' and value is None:
            continue
        if isinstance(value,bool) or not isinstance(value,int) or value<minimum:
            raise RequestBlocked('invalid_execution_resource:'+key)
    from .production_graph import database_path
    if getattr(plan,'production_context',None) is not None or database_path(plan).exists():
        if getattr(plan,'production_context',None) is None:
            raise RequestBlocked('production_work_not_running')
        from .production_control import load_control
        control = load_control(plan)
        work = control.get('active_work')
        if not work:
            raise RequestBlocked('production_work_not_running')
        if work:
            allowed = work.get('allowed', [])
            matched = next((row for row in allowed if row['stage'] == stage and row['task_id'] == task_id
                            and row['profile'] == profile and target in row.get('targets', [target])
                            and (not row.get('recipes') or recipe.split(':')[0] in row['recipes'])),None)
            if matched is None:
                raise RequestBlocked(f'unplanned_task:{stage}:{task_id}:{target}')
            if matched.get('resources') != resources:
                raise RequestBlocked('execution_policy_changed_during_work')
            for name,sha in work.get('bindings',{}).items():
                if work_input_sha256(name)!=sha:
                    raise RequestBlocked('work_inputs_changed:'+name)
        else:
            matched = None
    else:
        work, matched = None, None
    repo=Path(__file__).resolve().parents[2]
    role=('reviewer' if profile in {'audit','text_audit','visual_audit'} else profile+'_worker' if profile in {'html','manim','svg'}
          else 'lead' if task_id=='summarize.research' else 'explorer' if profile=='research' else 'coordinator')
    prompt_paths=[repo/'src/manimind/prompt_system.py',repo/'src/manimind/contract_store.py']
    from .contract_store import contract_path_for_role
    contract = contract_path_for_role(role)
    if contract:
        prompt_paths.append(contract)
    version=digest({str(p):hashlib.sha256(p.read_bytes()).hexdigest() for p in prompt_paths if p.is_file()})
    identity = {'task_id': task_id, 'stage': stage, 'target': target, 'prompt_version':version,
                'recipe': recipe, 'dependencies': digest(dependencies)}
    invocation = uuid4().hex
    if stage == 'dispatch' and target and lineage_target not in {None, target}:
        raise RequestBlocked('shot_lineage_target_mismatch')
    parent_scope = current_task()
    if stage == 'dispatch' and target:
        lineage_target = target
    elif not lineage_target and parent_scope and parent_scope['root'] == root:
        lineage_target = parent_scope.get('lineage_target')
        if not lineage_target and parent_scope['identity']['stage'] == 'dispatch':
            lineage_target = parent_scope['identity'].get('target')
    token = _task.set({'root': root, 'session_id': session_id, 'identity': identity, 'invocation_id': invocation,
                       'profile': resources, 'policy': policy, 'plan': plan,
                       'lineage_target': lineage_target or (target if stage == 'dispatch' else None),
                       'explicit_limits':policy.get('profiles',{}).get(profile,{}),
                       'work':work, 'allowance':matched, 'partition':partition})
    failure = None
    try:
        parent = _progress_context.get().get('execution_id')
        with progress_scope(execution_id=invocation, parent_id=parent):
            yield
    except BaseException as exc:
        failure = exc
        raise
    finally:
        observed = current_task()
        if (observed.get('_progress_label') and observed.get('_progress_state') not in
                {'completed', 'failed', 'cancelled', 'unknown', 'rejected'}):
            progress_event('task', task_id, observed['_progress_label'], execution_id=invocation,
                parent_id=parent, state='failed' if failure else 'completed',
                detail=str(failure)[:600] if failure else '本次执行结束；产物回执另行确认')
        _task.reset(token)


def _connect(root: Path) -> sqlite3.Connection:
    root.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(root / 'request-ledger.sqlite3', timeout=30, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.executescript('''
      CREATE TABLE IF NOT EXISTS operations (
        id TEXT PRIMARY KEY, identity TEXT NOT NULL, sends INTEGER NOT NULL DEFAULT 0);
      CREATE TABLE IF NOT EXISTS attempts (
        id INTEGER PRIMARY KEY, operation_id TEXT NOT NULL, request_hash TEXT NOT NULL,
        session_id TEXT NOT NULL, status TEXT NOT NULL, reservation REAL,
        reserved_input INTEGER NOT NULL, reserved_output INTEGER NOT NULL,
        cost REAL, currency TEXT, response TEXT, usage TEXT, metadata TEXT,
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
      CREATE INDEX IF NOT EXISTS request_cache ON attempts(operation_id,request_hash,status);
      CREATE TABLE IF NOT EXISTS work_operations (
        work_id TEXT NOT NULL, slot TEXT NOT NULL, operation_id TEXT NOT NULL,
        PRIMARY KEY(work_id,slot,operation_id));
      CREATE TABLE IF NOT EXISTS request_reconciliations (
        attempt_id INTEGER NOT NULL, decision_id TEXT PRIMARY KEY, kind TEXT NOT NULL, record TEXT NOT NULL);
      CREATE INDEX IF NOT EXISTS reconciliation_attempt ON request_reconciliations(attempt_id,kind);
      CREATE TABLE IF NOT EXISTS shot_lineages (
        id TEXT PRIMARY KEY, shot_id TEXT NOT NULL, state TEXT NOT NULL, updated_at TEXT NOT NULL);
      CREATE TABLE IF NOT EXISTS shot_events (
        lineage_id TEXT NOT NULL, event_key TEXT NOT NULL, metric TEXT NOT NULL, value INTEGER NOT NULL,
        PRIMARY KEY(lineage_id,event_key,metric));
      CREATE TABLE IF NOT EXISTS shot_attempts (
        attempt_id INTEGER PRIMARY KEY, lineage_id TEXT NOT NULL);
      CREATE INDEX IF NOT EXISTS shot_attempt_lineage ON shot_attempts(lineage_id);
    ''')
    return db


def normalize_usage(raw: dict | None) -> dict:
    raw = raw or {}
    inputs = raw.get('input_tokens', raw.get('prompt_tokens'))
    outputs = raw.get('output_tokens', raw.get('completion_tokens'))
    in_details = raw.get('input_tokens_details') or raw.get('prompt_tokens_details') or {}
    out_details = raw.get('output_tokens_details') or raw.get('completion_tokens_details') or {}
    cached = raw.get('prompt_cache_hit_tokens', in_details.get('cached_tokens'))
    reasoning = out_details.get('reasoning_tokens', raw.get('reasoning_tokens'))
    counts=[inputs,outputs,cached,reasoning,raw.get('total_tokens'),raw.get('input_characters')]
    valid=all(value is None or (isinstance(value,int) and not isinstance(value,bool) and value>=0) for value in counts)
    valid=valid and not (cached is not None and inputs is not None and cached>inputs)
    valid=valid and not (reasoning is not None and outputs is not None and reasoning>outputs)
    return {'input_tokens': inputs, 'output_tokens': outputs, 'cached_tokens': cached,
            'reasoning_tokens': reasoning, 'total_tokens': raw.get('total_tokens'),
            'input_characters': raw.get('input_characters'), 'valid':valid, 'raw': raw}


def _price(policy: dict, route: str, model: str, endpoint: str) -> dict | None:
    # Include the actual endpoint: a reseller must never inherit direct pricing.
    return policy.get('prices', {}).get(f'{endpoint}|{route}|{model}')


def _cost(usage: dict, price: dict | None) -> float | None:
    if usage.get('valid') is False:
        return None
    if price and price.get('unit') == 'characters':
        units = usage.get('input_characters')
        return units * price['input_per_million'] / 1_000_000 if units is not None else None
    if price is None or usage.get('input_tokens') is None or usage.get('output_tokens') is None:
        return None
    cached = usage.get('cached_tokens')
    if cached is None and price.get('cached_input_per_million',price['input_per_million']) != price['input_per_million']:
        return None
    cached = cached or 0
    # Cached input is a subset of input; reasoning is a subset of output.
    return ((usage['input_tokens'] - cached) * price['input_per_million']
            + cached * price.get('cached_input_per_million', price['input_per_million'])
            + usage['output_tokens'] * price['output_per_million']) / 1_000_000


def _usage_complete(usage):
    return usage.get('valid') is not False and (usage.get('input_characters') is not None or
        usage.get('input_tokens') is not None and usage.get('output_tokens') is not None)


def request_reservation(limits: dict, text_bytes: int, image_count: int, price: dict | None) -> tuple[int, float | None]:
    # UTF-8 bytes conservatively bound text tokens; provider-specific image
    # expansion must be configured before claiming any monetary upper bound.
    input_bound=text_bytes+256
    image_bound=(price or {}).get('image_token_upper_bound')
    if image_count and not image_bound:
        return input_bound,None
    input_bound+=image_count*int(image_bound or 0)
    upper_price=({**price,'input_per_million':max(price['input_per_million'],price.get('cached_input_per_million',0)),
                  'cached_input_per_million':max(price['input_per_million'],price.get('cached_input_per_million',0))}
                 if price else None)
    return input_bound,_cost({'input_tokens':input_bound,'input_characters':input_bound,
                              'output_tokens':limits['output_tokens'],'cached_tokens':0},upper_price)


def _valid_policy(policy: dict) -> None:
    from .shot_budget import validate_policy
    validate_policy(policy.get('shot_budget'))
    repair_rounds = policy.get('max_repair_rounds', 3)
    if type(repair_rounds) is not int or repair_rounds < 0:
        raise RequestBlocked('invalid_repair_limit')
    send_limit=policy.get('max_sends_per_operation')
    if send_limit is not None and (type(send_limit) is not int or send_limit<1):
        raise RequestBlocked('invalid_operation_send_limit')
    budget = policy.get('budget')
    if budget is not None and (not isinstance(budget,dict) or isinstance(budget.get('amount'),bool)
                   or not isinstance(budget.get('amount'), (int, float))
                   or not math.isfinite(budget['amount']) or budget['amount'] < 0
                   or not budget.get('currency')):
        raise RequestBlocked('invalid_execution_budget')
    for price in policy.get('prices', {}).values():
        for name in ('input_per_million', 'output_per_million', 'cached_input_per_million'):
            value = price.get(name, price.get('input_per_million') if name.startswith('cached') else None)
            if isinstance(value,bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
                raise RequestBlocked('invalid_execution_price')
        if not price.get('currency'):
            raise RequestBlocked('price_currency_required')
        bound=price.get('image_token_upper_bound')
        if bound is not None and (isinstance(bound,bool) or not isinstance(bound,int) or bound<=0):
            raise RequestBlocked('invalid_image_token_upper_bound')


def _log_attempt(scope: dict, payload: dict) -> None:
    from .bootstrap import sanitize_identifier
    from .runtime_store import _append_jsonl
    layout = scope['plan'].runtime_layout
    path = Path(layout.session_context_root) / sanitize_identifier(scope['session_id']) / 'requests.jsonl'
    _append_jsonl(path, payload)


def legacy_trace_index(root: Path, *, project_id: str | None = None, session_root: Path | None = None,
                       persist: bool = True) -> dict:
    """Snapshot visible pre-ledger traces, without pretending they are HTTP sends."""
    path=root/'legacy-trace-index.json'
    if path.exists():
        return json.loads(path.read_text(encoding='utf-8'))
    project_id=project_id or root.name
    session_root=session_root or root.parent.parent/'sessions'
    attributed,ambiguous=[],[]
    if session_root.is_dir():
        for folder in session_root.iterdir():
            traces=folder/'traces'
            if not traces.is_dir():continue
            projects=set()
            events=folder/'events.jsonl'
            if events.is_file():
                with events.open(encoding='utf-8-sig') as handle:
                    for line in handle:
                        try: event=json.loads(line)
                        except json.JSONDecodeError:continue
                        if event.get('project_id'):projects.add(event['project_id'])
            for trace_path in traces.glob('*.json'):
                try: trace=json.loads(trace_path.read_text(encoding='utf-8-sig'))
                except (OSError,json.JSONDecodeError):continue
                # New trace records always have this field, including failures
                # before sending. They must not be imported a second time.
                if 'request_metrics' in trace:continue
                owner=trace.get('project_id')
                reference={'path':str(trace_path),'sha256':hashlib.sha256(trace_path.read_bytes()).hexdigest()}
                if owner==project_id or (owner is None and projects=={project_id}):
                    attributed.append(reference)
                elif owner is None and project_id in projects:
                    ambiguous.append(reference)
    result={'indexed_at':now() if persist else None,'project_id':project_id,'unmetered_traces':attributed,
            'unattributed_traces':ambiguous,'note':'Visible historical traces, not a count of HTTP sends or a zero-cost bill.'}
    from .runtime_store import _write_json
    if persist:
        _write_json(path,result)
    return result


def execute_request(*, payload: dict, route: str, endpoint: str,
                    send: Callable[[], dict], response_usage: Callable[[dict], dict] | None = None,
                    observation_level: str | None = None) -> dict:
    from .shot_budget import persist_stop, record
    scope = current_task()
    if scope and not scope.get('_lineage_decision_key'):
        record(scope, 'decision:'+digest([scope['identity'], route, endpoint, payload]), 'model_decisions')
    # Transport retries belong here, so every entry point uses the same durable
    # allowance. Ambiguous failures must never purchase a second result.
    if observation_level not in {None, 'transport', 'turn', 'exec'}:
        raise ValueError('invalid_request_observation_level')
    request_call_id = uuid4().hex
    for attempt in range(2):
        try:
            return _execute_request_once(payload=payload,route=route,endpoint=endpoint,
                                         send=send,response_usage=response_usage,
                                         observation_level=observation_level,request_call_id=request_call_id)
        except Exception as exc:
            if scope:
                persist_stop(scope, exc)
            if attempt or not getattr(exc,'rejected',False) or not getattr(exc,'retryable',False):
                raise
            if not getattr(exc,'metadata',{}).get('shared_admission'):
                time.sleep(1)
    raise AssertionError('unreachable')


def reject_cached_response(metadata: dict) -> None:
    """Keep failed repair usage, without replaying it as a completed response."""
    scope=current_task()
    if scope is None or not metadata.get('attempt_id'):
        return
    with _connect(scope['root']) as db:
        db.execute("UPDATE attempts SET status='invalid' WHERE id=? AND status='succeeded'",(metadata['attempt_id'],))


def response_truncated(response: dict) -> bool:
    return response.get('status') == 'incomplete' or any(
        isinstance(c,dict) and c.get('finish_reason') == 'length'
        for c in (response.get('choices') if isinstance(response.get('choices'),list) else []))


def request_size(payload: dict) -> dict:
    """Same wire-byte accounting for packing and durable admission."""
    import re
    encoded=json.dumps(payload,ensure_ascii=False,separators=(',',':'),allow_nan=False)
    text=re.sub(r'data:image/[^;]+;base64,[A-Za-z0-9+/=]+','<image>',encoded)
    components = {}
    if payload.get('tools'):
        components['tool_definitions'] = len(json.dumps(payload['tools'],ensure_ascii=False,separators=(',',':')).encode())
    for message in payload.get('messages', payload.get('input', [])) if isinstance(payload.get('messages', payload.get('input', [])),list) else []:
        if not isinstance(message,dict):
            continue
        for key, value in message.items():
            if key in {'role','id','tool_call_id','name','type'}:
                continue
            category = 'reasoning' if key in {'reasoning_content','encrypted_content'} else (
                'tool_arguments' if key in {'tool_calls','arguments'} else message.get('role',message.get('type','other')))
            raw = json.dumps(value,ensure_ascii=False,separators=(',',':'))
            size = len(re.sub(r'data:image/[^;]+;base64,[A-Za-z0-9+/=]+','<image>',raw).encode())
            components[category] = components.get(category,0)+size
    return {'input_bytes':len(text.encode()),'wire_bytes':len(encoded.encode()), 'components':components,
            'images':encoded.count('"type":"input_image"')+encoded.count('"type":"image_url"')}


def _execute_request_once(*, payload: dict, route: str, endpoint: str,
                          send: Callable[[], dict], response_usage: Callable[[dict], dict] | None,
                          observation_level=None, request_call_id=None) -> dict:
    scope = current_task()
    if scope is None:
        raise RequestBlocked('request_task_context_required')
    if (scope['root']/'stop-requested').exists():
        raise RequestBlocked('execution_stop_requested')
    policy, limits = scope['policy'], scope['profile']
    _valid_policy(policy)
    # Text and images are checked separately; base64 is not text context.
    encoded = json.dumps(payload, ensure_ascii=False, separators=(',', ':'),allow_nan=False)
    size=request_size(payload)
    text_bytes,image_count=size['input_bytes'],size['images']
    explicit=scope.get('explicit_limits',{})
    if ((explicit.get('input_bytes') is not None and text_bytes>explicit['input_bytes'])
            or (explicit.get('images') is not None and image_count>explicit['images'])):
        exc=RequestBlocked('request_resource_limit')
        exc.metadata={'input_bytes':text_bytes,'input_limit':limits['input_bytes'],
                      'images':image_count,'image_limit':limits['images'],'sent':False}
        raise exc
    model = str(payload.get('model') or payload.get('model_id') or 'tts')
    planned=(scope.get('allowance') or {}).get('route')
    if planned and planned!={'name':route,'model':model,'endpoint':endpoint}:
        raise RequestBlocked('model_route_changed_during_work')
    profile_identity = {k: v for k, v in limits.items() if k != 'images'}
    operation = digest({'identity': scope['identity'], 'route': route, 'endpoint': endpoint,
                        'model': model, 'profile': profile_identity})
    # Session paths do not change semantic task identity or exact response reuse.
    session_path = str(Path(scope['plan'].runtime_layout.session_context_root) / scope['session_id'])
    canonical = encoded.replace(session_path.replace('\\', '\\\\'), '<session>').replace(session_path, '<session>')
    request_hash = digest(canonical)
    price = _price(policy, route, model, endpoint)
    input_bound,reserve=request_reservation(limits,text_bytes,image_count,price)
    budget = policy.get('budget')
    db = _connect(scope['root'])
    try:
        db.execute('BEGIN IMMEDIATE')
        cached = db.execute("SELECT * FROM attempts WHERE operation_id=? AND request_hash=? AND status='succeeded' ORDER BY id DESC LIMIT 1",
                            (operation, request_hash)).fetchone()
        if cached:
            result = json.loads(cached['response'])
            if 'cache_path' in result:
                path=Path(result['cache_path'])
                if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest()!=result['sha256']:
                    raise RequestBlocked('cached_response_missing_or_changed')
                result=json.loads(path.read_text(encoding='utf-8'))
            metadata = {**json.loads(cached['metadata']), 'cache_hit': True, 'new_sends': 0}
            stored = json.loads(cached['response'])
            metadata['cache'] = {'cache_layer':'response','eligible':True,'hit':True,
                'miss_reason':None,'dependency_key':request_hash,
                'reused_artifact_sha256':stored.get('sha256') if isinstance(stored,dict) else None}
            if response_truncated(result):
                # Legacy rows may call a truncated response successful. Keep
                # the usage, but let an explicit new run request a complete one.
                db.execute("UPDATE attempts SET status='truncated' WHERE id=?",(cached['id'],))
            else:
                db.commit()
                result['_control'] = metadata
                progress_event('request', scope['identity']['task_id'], '复用已确认响应', state='completed',
                    execution_id=f"request:{cached['id']}:reuse:{scope['invocation_id']}",
                    parent_id=scope['invocation_id'], attempt_id=cached['id'], request_result='returned', reused=True)
                return result
        if scope.get('work'):
            work_id = scope['work']['work_id']
            slot = digest(scope['allowance'])
            db.execute('INSERT OR IGNORE INTO work_operations VALUES (?,?,?)',(work_id,slot,operation))
        if db.execute("SELECT 1 FROM attempts WHERE operation_id=? AND status IN ('sent','unknown')", (operation,)).fetchone():
            raise RequestBlocked('request_result_unknown_or_in_flight')
        # A changed prompt, migrated shot ID or dependency digest must not buy
        # a second request while an earlier send in this scope is unresolved.
        pending = db.execute("SELECT o.identity FROM attempts a JOIN operations o ON o.id=a.operation_id WHERE a.status IN ('sent','unknown')").fetchall()
        for row in pending:
            prior = json.loads(row['identity'])
            current = scope['identity']
            if prior.get('stage') != current['stage']:
                continue
            same = prior.get('task_id') == current['task_id']
            previous_partition, partition = prior.get('partition'), scope.get('partition')
            if (same and previous_partition and partition
                    and prior.get('recipe')==current['recipe']
                    and prior.get('prompt_version')==current['prompt_version']
                    and previous_partition['context']==partition['context']
                    and set(previous_partition['keys']).isdisjoint(partition['keys'])):
                same = False
            if prior.get('recipe')==current.get('recipe')=='speech':
                same=True  # Legacy paragraph sends overlap the new full take.
            if current['stage'] == 'dispatch':
                from .production_assets import resolve_shots
                try:
                    mapped = resolve_shots(scope['plan'],prior.get('target') or None)
                    same = current['target'] in mapped
                except (ValueError,KeyError):
                    try:
                        parent=prior.get('task_id','').removeprefix('render.').rsplit('.',1)[0]
                        same=current['target'] in resolve_shots(scope['plan'],parent)
                    except (ValueError,KeyError):
                        same = True  # The old scope cannot be proved disjoint.
            if same:
                raise RequestBlocked('request_result_unknown_in_prior_scope')
        db.execute('INSERT OR IGNORE INTO operations(id,identity) VALUES (?,?)',
                   (operation, json.dumps({**scope['identity'], **({'partition':scope['partition']}
                       if scope.get('partition') else {})}, ensure_ascii=False)))
        count = db.execute('SELECT sends FROM operations WHERE id=?', (operation,)).fetchone()['sends']
        send_limit=policy.get('max_sends_per_operation')
        if send_limit is not None and count>=send_limit:
            raise RequestBlocked('operation_send_limit:'+str(send_limit))
        from .shot_budget import admit_request, bind_attempt
        lineage_info = admit_request(db, scope,
            observation_level=observation_level, reservation=reserve, currency=(price or {}).get('currency'),
            request_call_id=request_call_id)
        if budget:
            historical=legacy_trace_index(scope['root'],project_id=getattr(scope['plan'],'project_id',None),
                                          session_root=Path(scope['plan'].runtime_layout.session_context_root))
            if historical['unmetered_traces'] or historical['unattributed_traces']:
                raise RequestBlocked('budget_has_unmetered_legacy_history')
            if reserve is None or (image_count and not (price or {}).get('image_token_upper_bound')):
                raise RequestBlocked('budget_requires_price_and_resource_bound')
            if price['currency'] != budget['currency']:
                raise RequestBlocked('budget_currency_mismatch')
            rows = db.execute("SELECT status,cost,reservation,currency FROM attempts WHERE COALESCE(json_extract(metadata,'$.reservation_released'),0)!=1").fetchall()
            if any((r['cost'] is None and r['reservation'] is None)
                   or r['currency'] != budget['currency'] for r in rows):
                raise RequestBlocked('budget_has_unpriced_history')
            committed = sum(r['cost'] if r['cost'] is not None else (r['reservation'] or 0) for r in rows)
            if committed + reserve > budget['amount'] + 1e-12:
                raise RequestBlocked('project_budget_exceeded')
        prepared_request = None
        if scope.get('agent_work_dir'):
            from .runtime_store import _write_json
            work_dir = Path(scope['agent_work_dir']).resolve()
            session_root = Path(scope['plan'].runtime_layout.session_context_root).resolve()
            if not work_dir.is_relative_to(session_root):
                raise RequestBlocked('agent_request_evidence_outside_sessions')
            prepared_request = work_dir / 'requests' / f'{request_hash}.json'
            _write_json(prepared_request, {'operation_id': operation, 'request_hash': request_hash,
                        'route': route, 'endpoint': redact_log(endpoint),
                        'payload': json.loads(redact_log(encoded))})
        attempt_info = {**lineage_info, 'request_hash': request_hash, 'route': route, 'endpoint': redact_log(endpoint),
                        'observation_schema_version': 1, 'observation_level': observation_level,
                        'request_call_id': request_call_id,
                        'network_send_started_at': None, 'first_byte_received_at': None,
                        'first_effective_output_at': None, 'first_token_at': None,
                        'headers_received_at': None, 'response_parsed_at': None,
                        'transport_attempt_count': None, 'observed_turn_count': None,
                        'model': model, 'price': price,
                        'cache':{'cache_layer':'response','eligible':True,'hit':False,
                            'miss_reason':'first_request' if count==0 else 'request_changed_or_prior_not_successful',
                            'dependency_key':request_hash,'reused_artifact_sha256':None},
                        'price_provenance': {key: (price or {}).get(key) for key in
                            ('provider', 'source', 'version', 'effective_at', 'currency', 'image_metering')},
                        'input_bytes': text_bytes, 'context_bytes': size['components'],
                        'wire_bytes': size['wire_bytes'], 'image_count': image_count,
                        'image_evidence': scope.get('image_evidence', []) if image_count else [],
                        'wire_api': 'codex_cli' if observation_level=='exec' else 'chat_completions' if 'messages' in payload else
                                    'responses' if 'input' in payload else None}
        if prepared_request is not None:
            attempt_info.update(prepared_request_path=str(prepared_request),
                                prepared_request_sha256=hashlib.sha256(prepared_request.read_bytes()).hexdigest())
        stamp = now()
        correlation = {**attempt_info, **{key: scope[key] for key in ('agent_work_id', 'invocation_id') if key in scope}}
        correlation.update(send_started_at=stamp, request_hash=request_hash)
        # Legacy schema requires an integer; zero means no output reservation.
        # Metadata retains None, and an unbounded monetary reservation is None.
        attempt_id = db.execute('''INSERT INTO attempts(operation_id,request_hash,session_id,status,reservation,
          reserved_input,reserved_output,currency,metadata,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)''',
          (operation, request_hash, scope['session_id'], 'sent', reserve, input_bound, limits['output_tokens'] or 0,
           (price or {}).get('currency'), json.dumps(attempt_info), stamp, stamp)).lastrowid
        bind_attempt(db, scope, attempt_id, observation_level=observation_level, request_call_id=request_call_id)
        db.execute('UPDATE operations SET sends=sends+1 WHERE id=?', (operation,))
        db.execute('UPDATE attempts SET metadata=? WHERE id=?', (json.dumps(correlation), attempt_id))
        db.commit()
        send_started = time.perf_counter()
        def record_headers(transport):
            db.execute('UPDATE attempts SET metadata=?,updated_at=? WHERE id=?',
                (json.dumps({**correlation, **transport}), now(), attempt_id))
        previous_writer = scope.get('record_response_headers')
        scope['record_response_headers'] = record_headers
        from . import request_admission
        shared_lease, send_entered = None, False
        admission_started = time.perf_counter()
        try:
            correlation['shared_admission_state'] = 'queued'
            db.execute('UPDATE attempts SET metadata=? WHERE id=?',(json.dumps(correlation),attempt_id))
            token_bound = (input_bound+limits['output_tokens'] if limits['output_tokens'] is not None
                           and (not image_count or (price or {}).get('image_token_upper_bound')) else None)
            def queued(reference):
                correlation['shared_admission_candidate'] = reference
                correlation['admission_queued_at'] = now()
                db.execute('UPDATE attempts SET metadata=? WHERE id=?',(json.dumps(correlation),attempt_id))
                progress_event('request',scope['identity']['task_id'],'模型请求准入',state='queued',
                    execution_id=f'request:{attempt_id}',parent_id=scope['invocation_id'],
                    attempt_id=attempt_id,detail='等待共享请求位置')
            shared_lease = request_admission.acquire(scope,attempt_id,endpoint=endpoint,route=route,
                model=model,observation_level=observation_level,token_bound=token_bound,on_queued=queued)
            if shared_lease:
                correlation.update(shared_admission=shared_lease,
                    admission_wait_seconds=shared_lease['wait_seconds'],admission_granted_at=now(),
                    shared_admission_state='admitted')
                db.execute('UPDATE attempts SET metadata=? WHERE id=?',(json.dumps(correlation),attempt_id))
            else:
                correlation['shared_admission_state'] = 'disabled'
            if (scope['root']/'stop-requested').exists():
                raise RequestBlocked('execution_stop_requested')
            request_admission.mark_started(shared_lease)
            send_entered = True
            progress_event('request',scope['identity']['task_id'],'模型请求',state='waiting_model',
                execution_id=f'request:{attempt_id}', parent_id=scope['invocation_id'],
                attempt_id=attempt_id, detail='等待 '+route+' 返回')
            response = send()
        except BaseException as exc:
            # Only a received, explicit rejection is known not to have produced
            # an answer. Other failures remain ambiguous across process death.
            rejected = getattr(exc, 'rejected', False)
            status = 'not_executed' if not send_entered else 'rejected' if rejected else 'unknown'
            meta = {**correlation, **getattr(exc, 'metadata', {}),
                    'attempt_id': attempt_id, 'operation_id': operation, 'error_type':type(exc).__name__,
                    'error_sha256':digest(str(exc)),
                    'status': status, 'cache_hit': False, 'sends': count + int(send_entered), 'new_sends':int(send_entered),
                    'sent':send_entered, 'reservation_released':not send_entered,
                    'send_finished_at': now(), 'elapsed_seconds': time.perf_counter() - send_started}
            exc.metadata = meta
            if not send_entered and correlation.get('shared_admission_candidate'):
                meta['admission_wait_seconds'] = time.perf_counter()-admission_started
            db.execute('BEGIN IMMEDIATE')
            if not send_entered:
                from .shot_budget import cancel_send
                cancel_send(db,attempt_id)
                db.execute('UPDATE operations SET sends=sends-1 WHERE id=?',(operation,))
            db.execute('UPDATE attempts SET status=?,cost=?,reservation=CASE WHEN ? THEN reservation ELSE 0 END,metadata=?,updated_at=? WHERE id=?',
                       (status, None, send_entered, json.dumps(meta), now(), attempt_id))
            db.commit()
            request_admission.finish(shared_lease,status=status,error=exc,sent=send_entered)
            _log_attempt(scope, {**meta,'error':str(exc)})
            progress_event('request', scope['identity']['task_id'], '模型请求', state='cancelled' if not send_entered else status,
                execution_id=f'request:{attempt_id}', parent_id=scope['invocation_id'], attempt_id=attempt_id,
                request_result=status,
                detail='请求尚未执行' if not send_entered else '请求被明确拒绝' if rejected else '结果不明，请核对请求账本')
            raise
        finally:
            if previous_writer is None:
                scope.pop('record_response_headers', None)
            else:
                scope['record_response_headers'] = previous_writer
        raw_usage = response_usage(response) if response_usage else response.get('usage')
        usage = normalize_usage(raw_usage)
        cost = _cost(usage, price)
        meta = {**correlation, **response.get('_transport', {}),
                'attempt_id': attempt_id, 'operation_id': operation, 'cache_hit': False,
                'sends': count + 1, 'new_sends': 1, 'usage': usage,
                'send_finished_at': now(), 'elapsed_seconds': time.perf_counter() - send_started,
                'cost': cost, 'currency': (price or {}).get('currency'),
                'calculated_cost': cost, 'cost_basis': 'usage_and_price' if cost is not None else 'unknown',
                'cost_unknown_reason': 'price_missing' if price is None else 'usage_missing_or_incomplete' if cost is None else None,
                'request_id': response.get('_request_id') or response.get('id'),
                'model': response.get('model') or model, 'input_bytes': text_bytes,
                'context_bytes': size['components'], 'wire_bytes': size['wire_bytes'],
                'image_count': image_count, 'reserved_output': limits['output_tokens']}
        from .runtime_store import _write_json
        cache_root=scope['root'].parent.parent/'cache/request-responses'/digest(str(scope['root'].resolve()))[:16]
        cache_path=cache_root/f'{attempt_id}-{digest([operation,request_hash])}.json'
        _write_json(cache_path,response)
        pointer={'cache_path':str(cache_path),'sha256':hashlib.sha256(cache_path.read_bytes()).hexdigest()}
        truncated = response_truncated(response)
        meta['truncated'] = truncated
        db.execute('UPDATE attempts SET status=?,response=?,usage=?,cost=?,metadata=?,updated_at=? WHERE id=?',
                   ('truncated' if truncated else 'succeeded', json.dumps(pointer, ensure_ascii=False), json.dumps(usage), cost,
                    json.dumps(meta), now(), attempt_id))
        request_admission.finish(shared_lease,status='succeeded',usage=usage)
        _log_attempt(scope, meta)
        progress_event('request', scope['identity']['task_id'], '模型请求', state='completed',
            execution_id=f'request:{attempt_id}', parent_id=scope['invocation_id'], attempt_id=attempt_id,
            request_result='returned', detail='响应已保存；业务校验另行记录')
        if scope.get('work'):
            for name,sha in scope['work'].get('bindings',{}).items():
                if work_input_sha256(name)!=sha:
                    exc=RequestBlocked('inputs_changed_during_request:'+name)
                    exc.metadata=meta
                    raise exc
        return {**response, '_control': meta}
    finally:
        if db.in_transaction:
            db.rollback()
        db.close()


def work_request_summary(root: Path, work_id: str, invocation_id: str | None = None) -> dict:
    """Aggregate actual ledger attempts, never a worker's last model response."""
    path = root / 'request-ledger.sqlite3'
    rows = []
    if path.is_file():
        with sqlite3.connect(f'{path.resolve().as_uri()}?mode=ro', uri=True) as db:
            db.row_factory = sqlite3.Row
            rows = [dict(row) for row in db.execute('SELECT * FROM attempts')]
    attempts, usage, costs = [], {}, {}
    unknown_costs, elapsed, missing_timing, unknown_usage, unresolved = 0, 0.0, 0, 0, 0
    for row in rows:
        meta = json.loads(row['metadata'] or '{}')
        if meta.get('agent_work_id') != work_id or (invocation_id and meta.get('invocation_id') != invocation_id):
            continue
        attempts.append(row['id'])
        unresolved += row['status'] in {'sent','unknown'}
        if row['cost'] is None:
            unknown_costs += 1
        else:
            currency = row['currency'] or 'unpriced'
            costs[currency] = costs.get(currency, 0) + row['cost']
        counts = json.loads(row['usage'] or '{}')
        unknown_usage += not _usage_complete(counts)
        if counts.get('valid') is not False:
            for key, value in counts.items():
                if type(value) is int:
                    usage[key] = usage.get(key, 0) + value
        if meta.get('elapsed_seconds') is None:
            missing_timing += 1
        else:
            elapsed += meta['elapsed_seconds']
    return {'attempt_ids': attempts, 'sends': len(attempts), 'usage': usage,
            'known_cost': costs, 'unknown_cost_attempts': unknown_costs,
            'unknown_usage_attempts': unknown_usage, 'unresolved_sends': unresolved,
            'elapsed_seconds': elapsed, 'missing_timing_attempts': missing_timing}



def _local_compute_summary(root: Path) -> dict:
    path=root/'local-compute.jsonl'
    jobs,cache_hits,cache_seconds,invalid,unattributed={},0,0.0,0,0
    providers=set()
    if path.exists():
        for line in path.read_text(encoding='utf-8').splitlines():
            try:record=json.loads(line)
            except json.JSONDecodeError:
                invalid+=1
                continue
            if not isinstance(record,dict):
                invalid+=1;continue
            providers.add(record.get('provider','pocket_tts'))
            if record.get('phase')=='repair':
                continue
            if record.get('phase')=='cache_hit':
                cache_hits+=1;cache_seconds+=record['elapsed_seconds']
            else:
                if not record.get('event_id') or record.get('phase') not in {'started','completed','failed'}:
                    unattributed+=1;continue
                jobs[record['event_id']]=record
    settled=[r for r in jobs.values() if r['phase']!='started']
    return {'provider':next(iter(providers)) if len(providers)==1 else ('mixed' if providers else 'pocket_tts'),
            'providers':sorted(providers),'jobs_started':len(jobs),'full_cache_hits':cache_hits,
            'worker_runs_recorded':sum(r.get('worker_runs',0) for r in settled),
            'model_generations_recorded':sum(r.get('model_generations',0) for r in settled),
            'chunk_cache_hits':sum(r.get('chunk_cache_hits',0) for r in settled),
            'unknown_generation_jobs':unattributed+sum(r['phase']=='started' or not r.get('counts_known',False) for r in jobs.values()),
            'unattributed_records':unattributed,
            'elapsed_seconds_recorded':cache_seconds+sum(r['elapsed_seconds'] for r in settled),
            'invalid_log_lines':invalid,'api_cost_applicable':False}


def ledger_summary(root: Path, *, read_only: bool = False) -> dict:
    from .production_metrics import request_measurements
    historical=legacy_trace_index(root, persist=not read_only)
    legacy={'legacy_unmetered_traces':len(historical['unmetered_traces']),
            'legacy_unattributed_traces':len(historical['unattributed_traces']),
            'legacy_indexed_at':historical['indexed_at'],'local_compute':_local_compute_summary(root)}
    path = root / 'request-ledger.sqlite3'
    if not path.exists():
        return {**legacy,'sends': 0, 'known_cost': {}, 'unknown_cost_attempts': 0, 'reserved_unknown': {},
                'observations':request_measurements([])}
    db = sqlite3.connect(f'{path.as_uri()}?mode=ro', uri=True)
    db.row_factory = sqlite3.Row
    try:
        rows = db.execute('SELECT * FROM attempts').fetchall()
    finally:
        db.close()
    known, reserved, tokens, calculated, settled = {}, {}, {}, {}, {}
    for row in rows:
        meta = json.loads(row['metadata'] or '{}')
        currency = row['currency'] or 'unpriced'
        if meta.get('calculated_cost') is not None:
            calculated_currency = (meta.get('price') or {}).get('currency') or currency
            calculated[calculated_currency] = calculated.get(calculated_currency, 0) + meta['calculated_cost']
        if meta.get('cost_reconciliation') or meta.get('reconciliation'):
            if row['cost'] is not None and meta.get('cost_basis') == 'provider_settlement':
                settled[currency] = settled.get(currency, 0) + row['cost']
        if row['cost'] is not None:
            known[currency] = known.get(currency, 0) + row['cost']
        elif row['reservation'] is not None:
            reserved[currency] = reserved.get(currency, 0) + row['reservation']
        usage=json.loads(row['usage'] or '{}')
        if usage.get('valid') is False:
            continue
        for key, value in usage.items():
            if key not in {'raw','valid'} and isinstance(value,int) and not isinstance(value,bool):
                tokens[key] = tokens.get(key, 0) + value
    return {**legacy,'sends': len(rows), 'known_cost': known, 'reserved_unknown': reserved,
            'observations':request_measurements(rows),
            'calculated_cost': calculated, 'provider_settled_cost': settled,
            'pending_settlement_attempts': sum(json.loads(r['metadata'] or '{}').get('cost_basis') != 'provider_settlement' for r in rows),
            'unknown_cost_attempts': sum(r['cost'] is None for r in rows), 'token_usage': tokens,
            'unknown_usage_attempts':sum(not _usage_complete(json.loads(r['usage'] or '{}')) for r in rows),
            'unresolved_sends': sum(r['status'] in {'sent', 'unknown'} for r in rows)}


def pending_requests(plan, *, costs=False) -> list[dict]:
    """Read unresolved attempts without creating or migrating a ledger."""
    path = Path(plan.runtime_layout.project_context_dir) / 'request-ledger.sqlite3'
    if not path.is_file():
        return []
    db = sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)
    db.row_factory = sqlite3.Row
    try:
        condition = "a.status IN ('sent','unknown')"
        if costs:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='request_reconciliations'").fetchone():
                return []
            condition = """a.cost IS NULL AND a.status NOT IN ('sent','unknown') AND EXISTS
                (SELECT 1 FROM request_reconciliations r WHERE r.attempt_id=a.id AND r.kind='execution')"""
        rows = db.execute("""SELECT a.*, o.identity FROM attempts a JOIN operations o
            ON o.id=a.operation_id WHERE """ + condition + ' ORDER BY a.id').fetchall()
        result = []
        for row in rows:
            meta = json.loads(row['metadata'] or '{}')
            result.append({'attempt_id': row['id'], 'operation_id': row['operation_id'],
                           'request_hash': row['request_hash'], 'status': row['status'],
                           'identity': json.loads(row['identity']), 'session_id': row['session_id'],
                           'model': meta.get('model'), 'route': meta.get('route'),
                           'transport': {key: meta[key] for key in ('endpoint', 'phase', 'http_status',
                               'request_id', 'response_bytes_received', 'send_started_at', 'send_finished_at',
                               'error_type') if key in meta},
                           'kind': 'cost' if costs else 'execution', 'currency': row['currency'],
                           'created_at': row['created_at']})
        return result
    finally:
        db.close()


def reconcile_request(plan, session_id, *, attempt_id, operation_id, request_hash,
                      resolution, evidence, response=None, accept_duplicate_cost=False, settlement=None,
                      release_shared_capacity=False):
    """Apply one explicit operator decision. Caller must hold the project lock.

    No request is sent, no approval is granted, and old sends/costs are retained.
    Execution decisions are immutable; cost-only evidence can be appended later.
    """
    if type(attempt_id) is not int or attempt_id < 1:
        raise ValueError('reconciliation_attempt_required')
    if not isinstance(resolution, str) or resolution not in {'response_received', 'not_executed', 'retry_authorized', 'settle_cost', 'release_capacity'}:
        raise ValueError('reconciliation_resolution_invalid')
    if any(not isinstance(value, str) or len(value) != 64 or any(c not in '0123456789abcdef' for c in value)
           for value in (operation_id, request_hash)):
        raise ValueError('reconciliation_attempt_binding_mismatch')
    if not isinstance(evidence, str) or not evidence.strip():
        raise ValueError('reconciliation_evidence_required')
    if resolution in {'retry_authorized','release_capacity'} and accept_duplicate_cost is not True:
        raise ValueError('reconciliation_duplicate_cost_confirmation_required')
    if (type(release_shared_capacity) is not bool or release_shared_capacity and
            resolution not in {'response_received','not_executed','retry_authorized','release_capacity'}):
        raise ValueError('reconciliation_shared_capacity_release_invalid')
    if resolution != 'response_received' and response is not None:
        raise ValueError('reconciliation_unexpected_response')
    if resolution == 'settle_cost' and settlement is None:
        raise ValueError('reconciliation_settlement_required')
    if resolution=='release_capacity' and settlement is not None:
        raise ValueError('reconciliation_unexpected_settlement')
    if resolution == 'response_received':
        from .llm_client import _agent_tool_calls, _extract_text_from_responses, LLMRequestError
        if not isinstance(response, dict) or response.get('error'):
            raise ValueError('reconciliation_provider_response_required')
        response = {key: value for key, value in response.items() if key != '_control'}
        try:
            json.dumps(response, allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise ValueError('reconciliation_provider_response_invalid') from exc
        if response.get('usage') is not None and not isinstance(response['usage'], dict):
            raise ValueError('reconciliation_provider_usage_invalid')
        if isinstance(response.get('choices'), list) and response['choices']:
            wire = 'chat_completions'
            if not isinstance(response['choices'][0], dict):
                raise ValueError('reconciliation_provider_response_invalid')
            message = response['choices'][0].get('message', {})
            if not isinstance(message, dict) or message.get('content') is not None and not isinstance(message['content'], str):
                raise ValueError('reconciliation_provider_response_invalid')
            text, calls = message.get('content'), message.get('tool_calls') or []
        elif isinstance(response.get('output'), list) and (response['output'] or response_truncated(response)):
            wire = 'responses'
            if any(not isinstance(item, dict) for item in response['output']):
                raise ValueError('reconciliation_provider_response_invalid')
            try:
                text = _extract_text_from_responses(response)
            except (TypeError, KeyError, AttributeError) as exc:
                raise ValueError('reconciliation_provider_response_invalid') from exc
            calls = [item for item in response['output'] if item.get('type') == 'function_call']
        else:
            raise ValueError('reconciliation_provider_response_invalid')
        try:
            valid, invalid = _agent_tool_calls(calls)
        except LLMRequestError as exc:
            raise ValueError('reconciliation_provider_response_invalid') from exc
        if not text and not valid and not invalid and not response_truncated(response):
            raise ValueError('reconciliation_provider_response_invalid')
    if settlement is not None:
        if (not isinstance(settlement, dict) or set(settlement) != {'cost', 'currency'}
                or type(settlement['cost']) not in {int, float} or not math.isfinite(settlement['cost'])
                or settlement['cost'] < 0 or not isinstance(settlement['currency'], str)
                or not settlement['currency'].strip()):
            raise ValueError('reconciliation_settlement_invalid')
    decision = {'attempt_id': attempt_id, 'operation_id': operation_id, 'request_hash': request_hash,
                'resolution': resolution, 'evidence': redact_log(evidence.strip()),
                'response_sha256': digest(response) if response is not None else None,
                'accept_duplicate_cost': accept_duplicate_cost is True, 'settlement': settlement}
    release_shared_capacity = release_shared_capacity or resolution=='release_capacity'
    if release_shared_capacity:
        decision['release_shared_capacity'] = True
    decision_id = digest(decision)
    root = Path(plan.runtime_layout.project_context_dir)
    # A typo or invalid receipt must not silently create a new project ledger.
    if not (root / 'request-ledger.sqlite3').is_file():
        raise ValueError('reconciliation_attempt_not_found')
    db = _connect(root)
    try:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT * FROM attempts WHERE id=?', (attempt_id,)).fetchone()
        if row is None or row['operation_id'] != operation_id or row['request_hash'] != request_hash:
            raise ValueError('reconciliation_attempt_binding_mismatch')
        prior = db.execute('SELECT * FROM request_reconciliations WHERE decision_id=?', (decision_id,)).fetchone()
        if prior:
            saved = json.loads(prior['record'])
            reference = saved['reference']
            path = Path(reference['path']).resolve()
            if (not path.is_relative_to(Path(plan.runtime_layout.session_context_root).resolve())
                    or not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != reference['sha256']):
                raise ValueError('reconciliation_evidence_changed')
            db.commit()
            from .request_admission import reconcile_capacity
            reconcile_capacity(json.loads(row['metadata'] or '{}'),resolution,
                               release=release_shared_capacity,usage=json.loads(row['usage'] or '{}'))
            return saved
        if resolution not in {'settle_cost','release_capacity'}:
            if db.execute("SELECT 1 FROM request_reconciliations WHERE attempt_id=? AND kind='execution'", (attempt_id,)).fetchone():
                raise ValueError('reconciliation_decision_already_recorded')
            if row['status'] not in {'sent', 'unknown'}:
                raise ValueError('reconciliation_attempt_not_pending')
        meta = json.loads(row['metadata'] or '{}')
        if resolution=='release_capacity' and not (meta.get('shared_admission') or meta.get('shared_admission_candidate')):
            raise ValueError('reconciliation_shared_capacity_missing')
        cost, currency, usage, pointer = row['cost'], row['currency'], row['usage'], row['response']
        if settlement is not None and currency is not None and currency != settlement['currency']:
            raise ValueError('reconciliation_currency_mismatch')
        if response is not None:
            cli_envelope = meta.get('wire_api')=='codex_cli' and meta.get('observation_level')=='exec' and wire=='chat_completions'
            if meta.get('wire_api') and meta['wire_api'] != wire and not cli_envelope:
                raise ValueError('reconciliation_wire_api_mismatch')
            if response.get('usage') is not None:
                try:
                    normalized = normalize_usage(response['usage'])
                except (TypeError, AttributeError) as exc:
                    raise ValueError('reconciliation_provider_usage_invalid') from exc
                if normalized['valid']:
                    usage = json.dumps(normalized)
                    computed_cost = _cost(normalized, meta.get('price'))
                    if computed_cost is not None:
                        meta['calculated_cost'] = computed_cost
                        if meta.get('cost_basis')!='provider_settlement':
                            meta['cost_basis'] = 'usage_and_price'
                        meta['cost_unknown_reason'] = None
                    if computed_cost is not None and cost is None:
                        cost = computed_cost
            normalized = json.loads(usage) if usage else normalize_usage(None)
            cache = root.parent.parent / 'cache/request-responses' / digest(str(root.resolve()))[:16]
            cache_path = cache / f'{attempt_id}-{digest([operation_id, request_hash])}.json'
            from .runtime_store import _write_json
            if cache_path.exists() and json.loads(cache_path.read_text(encoding='utf-8')) != response:
                raise ValueError('reconciliation_response_cache_changed')
            if not cache_path.exists():
                _write_json(cache_path, response)
            pointer = json.dumps({'cache_path': str(cache_path),
                                  'sha256': hashlib.sha256(cache_path.read_bytes()).hexdigest()})
            result_status = 'truncated' if response_truncated(response) else 'succeeded'
            meta.update(usage=normalized, request_id=response.get('_request_id') or response.get('id'),
                        truncated=response_truncated(response))
        else:
            result_status = row['status'] if resolution in {'settle_cost','release_capacity'} else resolution
        if settlement is not None:
            cost, currency = settlement['cost'], settlement['currency']
            meta['cost_basis'] = 'provider_settlement'
        from .bootstrap import sanitize_identifier
        from .runtime_store import _write_json
        record = {**decision, 'decision_id': decision_id, 'original_status': row['status'],
                  'result_status': result_status, 'session_id': sanitize_identifier(session_id),
                  'previous_cost': row['cost'], 'previous_currency': row['currency'], 'result_cost': cost,
                  'actor': 'operator', 'at': now()}
        path = Path(plan.runtime_layout.session_context_root) / sanitize_identifier(session_id) / \
               'request-reconciliations' / f'{attempt_id}-{decision_id}.json'
        if path.exists():
            saved = json.loads(path.read_text(encoding='utf-8'))
            if any(saved.get(key) != value for key, value in record.items() if key != 'at'):
                raise ValueError('reconciliation_evidence_changed')
            record = saved
        else:
            _write_json(path, record)
        reference = {'path': str(path), 'sha256': hashlib.sha256(path.read_bytes()).hexdigest()}
        meta['cost_reconciliation' if resolution == 'settle_cost' else
             'capacity_reconciliation' if resolution=='release_capacity' else 'reconciliation'] = reference
        meta.update(result_unknown=meta.get('result_unknown', row['status'] in {'sent', 'unknown'})
                    if resolution in {'settle_cost','release_capacity'} else resolution == 'retry_authorized', status=result_status,
                    attempt_id=attempt_id, operation_id=operation_id, cache_hit=False,
                    new_sends=0, cost=cost, currency=currency)
        if release_shared_capacity:
            meta['shared_capacity_released'] = True
        db.execute('UPDATE attempts SET status=?,response=?,usage=?,cost=?,currency=?,metadata=?,updated_at=? WHERE id=?',
                   (result_status, pointer, usage, cost, currency, json.dumps(meta), now(), attempt_id))
        db.execute('INSERT INTO request_reconciliations VALUES (?,?,?,?)',
                   (attempt_id, decision_id, 'cost' if resolution == 'settle_cost' else 'capacity' if resolution=='release_capacity' else 'execution',
                    json.dumps({**record, 'reference': reference}, ensure_ascii=False)))
        db.commit()
        from .request_admission import reconcile_capacity
        reconcile_capacity(meta,resolution,release=release_shared_capacity,usage=json.loads(usage or '{}'))
        return {**record, 'reference': reference}
    finally:
        db.close()
