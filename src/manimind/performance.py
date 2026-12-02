"""Host resource discovery and disposable performance hints; never production state."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import platform
import statistics
import time
from contextlib import contextmanager
from threading import Condition, RLock, get_ident


@contextmanager
def render_measurement(**bindings):
    """Bind local measurements to one tool; never change production state."""
    from .execution_control import _task, current_task
    scope = current_task()
    if scope is None:
        yield
        return
    token = _task.set({**scope, 'render_measurement': {**scope.get('render_measurement', {}), **bindings}})
    try:
        yield
    finally:
        _task.reset(token)


def render_event(event, *, log_path=None, **fields):
    from .execution_control import current_task, now
    from .runtime_store import _append_jsonl
    scope = current_task() or {}
    identity = scope.get('identity', {})
    log_path = log_path or scope.get('render_event_path')
    if log_path is None and scope:
        log_path = Path(scope['plan'].runtime_layout.session_context_root) / scope['session_id'] / 'render-events.jsonl'
    if log_path is None:
        return
    row = {key: None for key in ('task_id', 'work_id', 'invocation_id', 'tool_call_id',
           'render_job_id', 'render_key', 'source_sha256', 'backend', 'phase', 'threads', 'config_version')}
    row.update(task_id=identity.get('task_id'), work_id=scope.get('agent_work_id'),
               invocation_id=scope.get('invocation_id'), production_work_id=(scope.get('work') or {}).get('work_id'))
    row.update(scope.get('render_measurement', {}))
    _append_jsonl(Path(log_path), {**row, **fields, 'event': event, 'at': now(),
                                 'monotonic_ns': time.monotonic_ns(), 'pid': os.getpid()})


def cache_observation(folder, dependencies, *, layer, hit, artifact_sha256=None):
    """Disposable miss diagnostics; artifact bindings alone authorize reuse."""
    from .execution_control import digest
    from .runtime_store import _write_json
    path = Path(folder)/'latest-cache-inputs.json'
    history_invalid = False
    try:
        previous = json.loads(path.read_text(encoding='utf-8'))['dependencies'] if path.exists() else None
        if previous is not None and not isinstance(previous,dict):
            raise ValueError('cache_dependency_history_invalid')
    except (OSError, ValueError, KeyError, TypeError):
        previous = {}
        history_invalid = True
    names = {'source':'source_changed', 'assets':'assets_or_fonts_changed',
             'parameters':'render_parameters_changed', 'implementation':'render_implementation_changed',
             'qa_rules':'qa_rules_changed'}
    reasons = ([] if hit else ['cache_history_missing_or_changed'] if history_invalid else
               ['first_generation'] if previous is None else
               [names.get(key, 'dependency_changed') for key,value in dependencies.items() if previous.get(key)!=value])
    if not hit and not reasons:
        reasons = ['cache_artifact_missing_or_changed']
    row = {'cache_layer':layer, 'eligible':True, 'hit':hit,
           'miss_reason':reasons[0] if reasons else None, 'miss_reasons':reasons,
           'dependency_key':digest(dependencies), 'reused_artifact_sha256':artifact_sha256 if hit else None}
    _write_json(path, {'dependencies':dependencies})
    render_event('cache_lookup', **row)
    return row


def available_resources() -> dict:
    cpus = (os.process_cpu_count() if hasattr(os, 'process_cpu_count') else os.cpu_count()) or 1
    if hasattr(os, 'sched_getaffinity'):
        cpus = min(cpus, len(os.sched_getaffinity(0)))
    total = available = None
    if os.name == 'nt':
        import ctypes
        class MemoryStatus(ctypes.Structure):
            _fields_ = [('length', ctypes.c_ulong), ('load', ctypes.c_ulong),
                        *[(name, ctypes.c_ulonglong) for name in
                          ('total', 'available', 'page_total', 'page_available', 'virtual_total', 'virtual_available', 'extended')]]
        status = MemoryStatus()
        status.length = ctypes.sizeof(status)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            total, available = status.total, status.available
    elif hasattr(os, 'sysconf'):
        try:
            total = os.sysconf('SC_PHYS_PAGES') * os.sysconf('SC_PAGE_SIZE')
            available = os.sysconf('SC_AVPHYS_PAGES') * os.sysconf('SC_PAGE_SIZE')
        except (ValueError, OSError):
            pass
    return {'cpu_count': max(1, cpus), 'memory_total_bytes': total, 'memory_available_bytes': available,
            'machine': platform.machine(), 'processor': platform.processor()}


def _identity(resources):
    return {key: value for key, value in resources.items() if key != 'memory_available_bytes'}


def profile_path() -> Path:
    from .bootstrap import repo_root
    return Path(os.environ.get('MANIMIND_PERFORMANCE_PROFILE', str(repo_root()/'runtime/performance-profile.json')))


def load_profile(resources=None) -> dict:
    path = profile_path()
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        if data.get('version') != 1 or data.get('hardware') != _identity(resources or available_resources()):
            return {}
        return data
    except (OSError, ValueError, AttributeError):
        return {}


def _positive_override(name, default):
    try:
        value = int(os.environ.get(name, default))
        if value < 1:
            raise ValueError
        return value
    except (ValueError, TypeError):
        raise ValueError('invalid_performance_setting:' + name) from None


def speech_threads(kind: str) -> int:
    resources = available_resources()
    profile = load_profile(resources)
    default = profile.get(kind.lower() + '_threads', resources['cpu_count'])
    return min(resources['cpu_count'], _positive_override('MANIMIND_' + kind + '_CPU_THREADS', default))


def text_attention() -> str:
    attention = os.environ.get('MANIMIND_TTS_ATTENTION', load_profile().get('text_attention', 'sdpa'))
    if attention not in {'eager', 'sdpa'}:
        raise ValueError('local_speech_invalid_attention:' + attention)
    return attention


def render_allocation(count: int, *, background_jobs=0) -> dict:
    resources = available_resources()
    cpus, total, available = (resources[key] for key in ('cpu_count', 'memory_total_bytes', 'memory_available_bytes'))
    profile = load_profile(resources)
    render = profile.get('render', {}) if profile.get('renderer_identity') == renderer_identity() else {}
    memory_per_worker = (_positive_override('MANIMIND_RENDER_WORKER_MEMORY_MB', 1) * 1024**2
                         if os.environ.get('MANIMIND_RENDER_WORKER_MEMORY_MB') else render.get('peak_memory_bytes'))
    capacity = min(cpus, _positive_override('MANIMIND_RENDER_MAX_WORKERS', 1))
    if available and memory_per_worker:
        capacity = min(capacity, max(1, int(available / memory_per_worker)))
    background = min(background_jobs, max(0, capacity - 1))
    workers = min(max(1, count), capacity - background,
                  _positive_override('MANIMIND_RENDER_MAX_WORKERS', capacity))
    threads = min(max(1, (cpus - background) // workers),
                  _positive_override('MANIMIND_RENDER_THREADS', cpus))
    return {**resources, 'workers': workers, 'threads_per_worker': threads,
            'background_jobs': background, 'background_threads': 1 if background else 0,
            'memory_per_worker_bytes': memory_per_worker,
            'basis': 'one local heavy task by default; explicit worker limit remains bounded by host and observed memory'}


def renderer_identity():
    from .bootstrap import repo_root
    root = repo_root()
    values = [os.environ.get(key) for key in ('MANIMIND_MANIM_PATH', 'MANIMIND_CHROME_PATH', 'MANIMIND_RENDER_FPS')]
    for path in (root/'scripts/html_to_video.js', root/'configs/visual-style.json'):
        values.append(hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None)
    return hashlib.sha256(json.dumps(values).encode()).hexdigest()


class RenderScheduler:
    """One execution's tool-level admission; model waiting never holds a render slot."""

    def __init__(self, count, *, log_path=None, stop_path=None):
        self.demand = max(1, count)
        self.allocation = render_allocation(count)
        self.agent_workers = min(max(1, count), _positive_override('MANIMIND_DISPATCH_MAX_WORKERS', self.allocation['cpu_count']))
        self.condition = Condition(RLock())
        self.active, self.waiting = {}, []
        self.reserved = {}
        self.memory_capacity = self.allocation.get('memory_available_bytes')
        self.observed_memory_per_worker = self.allocation.get('memory_per_worker_bytes') or 0
        self.sequence = 0
        self.log_path, self.stop_path = log_path, stop_path
        self.event_path = Path(log_path).with_name('render-events.jsonl') if log_path else None
        self.config_version = hashlib.sha256(json.dumps(self.allocation, sort_keys=True).encode()).hexdigest()
        self.observations = []
        self.preflight_streak = 0
        self.profile = load_profile()
        self.profile.setdefault('version', 1)
        self.profile.setdefault('hardware', _identity(available_resources()))
        if self.profile.get('renderer_identity') != renderer_identity():
            self.profile['render'] = {}
        self.profile['renderer_identity'] = renderer_identity()

    @contextmanager
    def reserve(self, kind, threads, *, memory_bytes=0, cancel=None):
        """Reserve one execution's speech resources before its process starts."""
        from .execution_control import RequestBlocked, progress_event
        if type(threads) is not int or not 1 <= threads <= self.allocation['cpu_count'] or memory_bytes < 0:
            raise ValueError('invalid_compute_reservation')
        total = self.allocation.get('memory_total_bytes')
        if total and memory_bytes > total:
            raise ValueError('compute_reservation_exceeds_memory:'+kind)
        with self.condition:
            if kind in self.reserved:
                raise ValueError('duplicate_compute_reservation:'+kind)
            progress_event('task', kind, '等待计算资源', state='queued')
            while True:
                if self.stop_path and Path(self.stop_path).exists():
                    raise RequestBlocked('execution_stop_requested')
                if cancel is not None and cancel.is_set():
                    raise RequestBlocked('compute_reservation_cancelled:'+kind)
                free = available_resources().get('memory_available_bytes')
                capacity = max(self.memory_capacity or 0, free or 0)
                used_threads = sum(row['threads'] for row in self.active.values()) + sum(row['threads'] for row in self.reserved.values())
                used_memory = sum(row.get('memory_bytes', 0) for row in self.active.values()) + sum(row['memory_bytes'] for row in self.reserved.values())
                if (used_threads+threads <= self.allocation['cpu_count']
                        and (not capacity or used_memory+memory_bytes <= capacity)
                        and (not free or free >= memory_bytes)):
                    break
                self.condition.wait(.5)
            self.reserved[kind] = {'threads':threads, 'memory_bytes':memory_bytes}
            self.condition.notify_all()
        try:
            yield threads
        finally:
            with self.condition:
                self.reserved.pop(kind, None)
                self.condition.notify_all()

    @contextmanager
    def slot(self, kind, task, *, priority=0, phase=None):
        from .execution_control import progress_event, RequestBlocked
        phase = phase or ('qa' if kind == 'qa' else 'assembly' if kind == 'ffmpeg' else 'render')
        enqueued = time.monotonic()
        render_event('render_enqueued', log_path=self.event_path, backend=kind, phase=phase,
                     config_version=self.config_version)
        with self.condition:
            self.sequence += 1
            ticket = (float(priority), self.sequence, task, phase, enqueued)
            self.waiting.append(ticket)
            progress_event('task', task, '等待渲染资源', state='queued', detail=kind)
            try:
                while True:
                    if self.stop_path and Path(self.stop_path).exists():
                        raise RequestBlocked('execution_stop_requested')
                    resources = available_resources()
                    expected = self.observed_memory_per_worker
                    free = resources.get('memory_available_bytes')
                    capacity = max(self.memory_capacity or 0, free or 0)
                    reserved_threads = sum(row['threads'] for row in self.reserved.values())
                    used_memory = sum(row.get('memory_bytes',0) for row in self.active.values()) + sum(row['memory_bytes'] for row in self.reserved.values())
                    aged = [item for item in self.waiting if time.monotonic()-item[4]>=30]
                    preflights = [item for item in self.waiting if item[3]=='preflight']
                    regular = [item for item in self.waiting if item[3]!='preflight']
                    head = (min(aged,key=lambda item:item[1]) if aged else
                            min(preflights,key=lambda item:item[1]) if preflights and (not regular or self.preflight_streak<2) else
                            max(regular,key=lambda item:(item[0],-item[1])))
                    if (head == ticket and len(self.active) < self.allocation['workers']
                            and sum(row['threads'] for row in self.active.values())+reserved_threads < self.allocation['cpu_count']
                            and (not capacity or used_memory+expected <= capacity)
                            and (not free or not expected or free >= expected)):
                        break
                    self.condition.wait(.5)
            except BaseException:
                self.waiting.remove(ticket)
                self.condition.notify_all()
                raise
            self.waiting.remove(ticket)
            threads = max(1, min(self.allocation['threads_per_worker'],
                self.allocation['cpu_count']-sum(row['threads'] for row in self.active.values())-reserved_threads,
                2 if phase=='preflight' else self.allocation['threads_per_worker']))
            self.preflight_streak = self.preflight_streak+1 if phase=='preflight' else 0
            self.active[ticket[1]] = {'kind':kind, 'task':task, 'started':time.monotonic(), 'overlap':len(self.active)+1,
                                    'threads':threads, 'thread_id':get_ident(), 'memory_bytes':expected}
            render_event('render_admitted', log_path=self.event_path, backend=kind, phase=phase,
                         threads=threads, config_version=self.config_version,
                         queue_seconds=time.monotonic()-enqueued, expected_memory_bytes=expected)
            for row in self.active.values():
                row['overlap'] = max(row['overlap'], len(self.active))
            progress_event('resources','render.pool','本地渲染资源',active=len(self.active),workers=self.allocation['workers'],queued=len(self.waiting))
            progress_event('task', task, {'html':'HTML 渲染', 'svg':'SVG 渲染', 'manim':'Manim 渲染',
                           'captions':'字幕渲染', 'qa':'媒体完整性检查', 'ffmpeg':'媒体拼接'}.get(kind, '媒体渲染'),
                           state='started', detail=f'CPU 预算 {threads} 线程 · 本地并行 {len(self.active)}/{self.allocation["workers"]}')
        try:
            with render_measurement(backend=kind, phase=phase, threads=threads, config_version=self.config_version):
                yield threads
        finally:
            with self.condition:
                row = self.active.pop(ticket[1])
                row['elapsed_seconds'] = time.monotonic() - row.pop('started')
                render_event('slot_finished', log_path=self.event_path, backend=kind, phase=phase,
                             threads=threads, config_version=self.config_version,
                             elapsed_seconds=row['elapsed_seconds'])
                self.observations.append(row)
                progress_event('resources','render.pool','本地渲染资源',active=len(self.active),workers=self.allocation['workers'],queued=len(self.waiting))
                self.condition.notify_all()

    def observe(self, result, *, kind, frames=0):
        from .artifact_store import write_json
        from .runtime_store import _append_jsonl
        metrics = getattr(result, 'metrics', {})
        row = {'kind':kind, **metrics, 'frames':frames, 'success':result.returncode == 0,
               'threads':self.allocation['threads_per_worker']}
        from .execution_control import current_task, now
        scope = current_task() or {}
        row.update(at=now(), task_id=scope.get('identity', {}).get('task_id'),
                   work_id=scope.get('agent_work_id'), invocation_id=scope.get('invocation_id'),
                   **scope.get('render_measurement', {}))
        with self.condition:
            running = next((value for value in self.active.values() if value['thread_id']==get_ident()), {})
            row['overlap'] = running.get('overlap', self.allocation['workers'])
            row['threads'] = running.get('threads', row['threads'])
            if self.log_path:
                _append_jsonl(Path(self.log_path), row)
            render = self.profile.setdefault('render', {})
            peak = metrics.get('peak_memory_bytes', 0)
            if peak:
                render['peak_memory_bytes'] = max(render.get('peak_memory_bytes', 0), peak)
                self.observed_memory_per_worker = max(self.observed_memory_per_worker, peak)
            if row['success'] and kind=='html' and frames and metrics.get('elapsed_seconds'):
                history = render.setdefault('measurements', [])
                history.append({**row, 'capacity':self.allocation['workers']})
                render['measurements'] = history[-64:]
            self.profile.update(writer='environment preparation and measured renderer tools',
                consumers=['resource admission','local speech'], lifecycle='this host and renderer identity',
                invalidation='hardware, renderer, style, tool path or explicit calibration change')
            write_json(profile_path(), self.profile)
            # A batch uses one immutable configuration. Measurements inform the
            # next explicit calibration; free-memory probes still protect admission.
            self.condition.notify_all()


def render_environment(threads: int) -> dict:
    env = os.environ.copy()
    env.update({key: str(threads) for key in
                ('OMP_NUM_THREADS', 'MKL_NUM_THREADS', 'OPENBLAS_NUM_THREADS', 'NUMEXPR_NUM_THREADS', 'MANIMIND_RENDER_THREADS')})
    return env


def benchmark_cpu(config: dict, cpus: int) -> list[dict]:
    """Measure representative operators, without loading weights or synthesizing audio."""
    import torch
    from torch.nn import functional as F
    torch.set_num_interop_threads(1)
    hidden, intermediate = config['hidden_size'], config['intermediate_size']
    heads = config['num_attention_heads']
    dimension = config.get('head_dim', hidden // heads)
    generator = torch.Generator().manual_seed(0)
    weights = torch.randn(hidden, intermediate, generator=generator)
    x = torch.randn(2, hidden, generator=generator)
    query = torch.randn(1, heads, 1, dimension, generator=generator)
    keys = torch.randn(1, heads, min(config['max_position_embeddings'], hidden * 2), dimension, generator=generator)
    values = torch.randn(keys.shape, generator=generator)
    counts = sorted({cpus, max(1, cpus // 2), *(2**power for power in range(cpus.bit_length()))})
    def measure(function):
        for _ in range(2):
            function()
        samples = []
        for _ in range(3):
            started = time.perf_counter()
            for _ in range(10):
                function()
            samples.append((time.perf_counter() - started) / 10)
        return statistics.median(samples)
    results = []
    with torch.inference_mode():
        for count in counts:
            torch.set_num_threads(count)
            linear = measure(lambda: x @ weights)
            eager = measure(lambda: (query @ keys.transpose(-1, -2) / dimension**.5).softmax(-1) @ values)
            sdpa = measure(lambda: F.scaled_dot_product_attention(query, keys, values))
            results.append({'threads': count, 'linear_seconds': linear, 'eager_seconds': eager, 'sdpa_seconds': sdpa})
    return results


def prepare_performance(model_dir: Path, output: Path, *, refresh=False) -> dict:
    from .artifact_store import write_json
    import importlib.metadata
    config_path = model_dir/'config.json'
    config_sha = hashlib.sha256(config_path.read_bytes()).hexdigest()
    version = importlib.metadata.version('torch')
    hardware = available_resources()
    if output.is_file() and not refresh:
        try:
            prior = json.loads(output.read_text(encoding='utf-8'))
        except (ValueError, OSError):
            prior = {}
        if (prior.get('version') == 1 and prior.get('hardware') == _identity(hardware)
                and prior.get('config_sha256') == config_sha and prior.get('torch_version') == version):
            return prior
    rows = benchmark_cpu(json.loads(config_path.read_text(encoding='utf-8'))['text_config'], hardware['cpu_count'])
    chosen, attention = min(((row, attention) for row in rows for attention in ('eager', 'sdpa')),
                           key=lambda pair: pair[0]['linear_seconds'] + pair[0][pair[1] + '_seconds'])
    profile = {'version': 1, 'hardware': _identity(hardware), 'config_sha256': config_sha, 'torch_version': version,
               'tts_threads': chosen['threads'], 'asr_threads': min(rows, key=lambda row: row['linear_seconds'])['threads'],
               'text_attention': attention, 'measurements': rows, 'inference_executed': False,
               'writer': 'environment preparation', 'consumers': ['local speech workers', 'startup diagnostics'],
               'lifecycle': 'host CPU allocation, torch build and model dimensions',
               'invalidation': 'hardware/affinity, torch/config change or explicit refresh',
               'scope': 'operator calibration; ASR threads are an initial matrix-throughput hint, not an ASR benchmark'}
    write_json(output, profile)
    return profile
