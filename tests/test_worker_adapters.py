"""真实 worker 适配层测试。"""

import hashlib
import json
from pathlib import Path

import pytest

from manimind.bootstrap import build_runtime_layout
from manimind.models import (
    ExecutionTask,
    PipelineStage,
    RuntimeLayout,
    SegmentModality,
    SegmentSpec,
    SourceBundle,
)
from manimind.worker_adapters import (
    HtmlWorkerAdapter,
    ManimWorkerAdapter,
    SvgWorkerAdapter,
    WorkerExecutionError,
    _validate_scene_code,
)


@pytest.mark.parametrize("expression", [
    'always_redraw(lambda: MathTex("x"))',
    'always_redraw(lambda: VGroup(Tex("x"), Dot()))',
])
def test_manim_preflight_rejects_per_frame_latex(expression: str) -> None:
    code = f"from manim import *\nclass Demo(Scene):\n    def construct(self):\n        formula = {expression}\n"
    with pytest.raises(WorkerExecutionError, match="dynamic_tex_redraw"):
        _validate_scene_code(code, "Demo")


def test_manim_preflight_allows_numeric_updaters_and_comments() -> None:
    code = '''from manim import *
class Demo(Scene):
    def construct(self):
        # always_redraw(lambda: Tex("x")) is intentionally avoided.
        label = "always_redraw(lambda: MathTex('x'))"
        number = always_redraw(lambda: DecimalNumber(1.5))
'''
    _validate_scene_code(code, "Demo")
from manimind.workflow import build_project_plan


def test_configured_renderer_takes_precedence_over_global_path(monkeypatch, tmp_path):
    from manimind.worker_adapters import _find_tool
    configured = tmp_path/'isolated-manim.exe'
    configured.write_bytes(b'isolated renderer')
    monkeypatch.setenv('MANIMIND_MANIM_PATH', str(configured))
    monkeypatch.setattr('shutil.which', lambda name: 'C:/global/manim.exe')
    assert _find_tool('manim', 'MANIMIND_MANIM_PATH') == str(configured)
    monkeypatch.delenv('MANIMIND_MANIM_PATH')
    assert _find_tool('manim', 'MANIMIND_MANIM_PATH') == 'C:/global/manim.exe'


def _plan(tmp_path: Path):
    plan = build_project_plan(
        project_id="adapter-demo",
        title="adapter-demo",
        source_bundle=SourceBundle(paper_path="demo.md"),
        segments=[
            SegmentSpec(
                id="seg-1",
                title="title",
                goal="goal",
                narration="narration",
                modality=SegmentModality.HYBRID,
                formulas=["x^2"],
                requires_svg_motion=True,
            )
        ],
    )
    layout = build_runtime_layout("adapter-demo", root=tmp_path)
    plan.runtime_layout = RuntimeLayout(
        project_context_dir=layout.project_context_dir,
        session_context_root=layout.session_context_root,
        output_dir=layout.output_dir,
        bootstrap_report=layout.bootstrap_report,
        doctor_report=layout.doctor_report,
    )
    return plan


def _task(task_id: str, role: str) -> ExecutionTask:
    return ExecutionTask(
        id=task_id,
        subject="test",
        owner_role=role,
        active_form="testing",
        stage=PipelineStage.DISPATCH,
    )


@pytest.mark.parametrize('kind', ['manim', 'svg'])
def test_worker_cache_rechecks_media_and_keeps_the_original_rework_source(tmp_path, monkeypatch, kind):
    from manimind import execution_control as requests, production_control as control
    from manimind.worker_adapters import _controlled_worker, WorkerRunResult

    plan = _plan(tmp_path)
    paper = tmp_path / 'paper.md'
    paper.write_text('same verified input', encoding='utf-8')
    plan.source_bundle.paper_path = str(paper)
    segment = plan.segments[0]
    task = _task('render.seg-1.' + kind, kind + '_worker')
    row = {'stage': 'dispatch', 'task_id': task.id, 'targets': [segment.id], 'profile': kind,
        'resources': dict(requests.PROFILES[kind]), 'route': {'name': 'fixture', 'model': 'offline',
            'endpoint': 'https://fixture.invalid/v1/responses'}}
    work = {'allowed': [row], 'bindings': {str(paper): requests.work_input_sha256(str(paper))}}
    work['work_id'] = requests.digest(work)
    state = {'status': 'running', 'action': 'batch', 'session_id': 'origin',
        'revisions': {segment.id: 1}, 'active_work': work}
    control.prepare_agent_work_refs(plan, state)
    plan.production_context = state
    previous = Path(plan.runtime_layout.output_dir) / kind / segment.id / ('scene.py' if kind == 'manim' else 'scene.svg')
    previous.parent.mkdir(parents=True)
    previous.write_text('original approved source', encoding='utf-8')
    artifact = previous.parent / 'media.bin'
    starting_sources, validations = [], []
    monkeypatch.setattr('manimind.production_quality.require_media_quality', lambda rows: validations.append(rows))

    @_controlled_worker
    def render(**kwargs):
        context = kwargs['shared_context']
        assert '_previous_source' not in context
        starting_sources.append(Path(context['_source_context']['source_artifact']).read_text(encoding='utf-8'))
        previous.write_text('current generated candidate', encoding='utf-8')
        artifact.write_bytes(b'verified fixture media')
        return WorkerRunResult(task.owner_role, segment.id, 'complete', [str(artifact)], {'attempts': 1})

    shared = {'storyboard_outline': [{'segment_id': segment.id}]}
    try:
        render(plan=plan, segment=segment, task=task, session_id='origin', shared_context=shared)
        reopened = render(plan=plan, segment=segment, task=task, session_id='reopened', shared_context=shared)
        assert reopened.metadata['tool_cache_hit'] is True
        assert starting_sources == ['original approved source']
        artifact.write_bytes(b'changed since validation')
        regenerated = render(plan=plan, segment=segment, task=task, session_id='reopened', shared_context=shared)
        assert not regenerated.metadata.get('tool_cache_hit')
        assert starting_sources == ['original approved source', 'original approved source']
        assert len(validations) == 3
        assert '_previous_source' not in shared
        origin = next(iter(state['agent_work_refs'].values()))
        assert origin['origin_session'] == 'origin'
        frozen = json.loads(Path(origin['path'], 'initial-source.json').read_text(encoding='utf-8'))
        assert Path(frozen['source_artifact']).read_text(encoding='utf-8')=='original approved source'
        assert frozen['parent_source_sha256']==hashlib.sha256(b'original approved source').hexdigest()
        assert not (Path(plan.runtime_layout.session_context_root) / 'reopened' / 'agent-work').exists()
        frozen = Path(origin['path'], 'initial-source.json')
        changed = json.loads(frozen.read_text(encoding='utf-8'))
        Path(changed['source_artifact']).write_bytes(b'modified frozen original')
        with pytest.raises(requests.RequestBlocked, match='repair_parent_source_changed'):
            render(plan=plan, segment=segment, task=task, session_id='reopened', shared_context=shared)
        assert starting_sources == ['original approved source', 'original approved source']
    finally:
        plan.production_context = None


def _shared_context() -> dict:
    context = {
        "research_summary": "summary",
        "glossary_terms": ["term"],
        "formula_catalog": [{"formula": "x^2", "explanation": "demo", "usage": "demo"}],
        "style_guide": ["simple", "consistent-terms"],
        "planner_brief": {"must_checks": ["consistency"]},
        "storyboard_outline": [
            {
                "segment_id": "seg-1",
                "narration": "narration",
                "estimated_seconds": 12,
                "duration_seconds": 12,
            }
        ],
    }
    from production_fixtures import shot_plan_reply
    context['swiss_shots']=shot_plan_reply(context['storyboard_outline'])['swiss_shots']
    return context


def _worker_tool_reply(text: str, messages: list[dict]) -> dict:
    calls = {call['id']: call['function']['name']
             for message in messages for call in message.get('tool_calls', [])}
    results = [(calls[message['tool_call_id']], json.loads(message['content']))
               for message in messages if message['role'] == 'tool']
    source_sha = next((value['source_sha256'] for _, value in reversed(results)
                       if 'source_sha256' in value), None)
    if not results:
        restored = any(message['role']=='user' and '已恢复未提交候选' in str(message.get('content')) for message in messages)
        name, arguments = ('read_source', {}) if restored else ('write_source', {'content': text})
    elif results[-1][0] == 'read_source':
        name, arguments = 'write_source', {'content': text, 'expected_sha256':source_sha}
    elif results[-1][0] == 'write_source':
        name, arguments = 'check_source', {'source_sha256': source_sha}
    elif results[-1][0] == 'check_source':
        name, arguments = 'render_candidate', {'source_sha256': source_sha}
    elif results[-1][0] == 'render_candidate' and results[-1][1].get('status') == 'pass':
        name, arguments = 'submit_candidate', {'source_sha256': source_sha}
    else:
        name, arguments = 'render_candidate', {'source_sha256': source_sha}
    return {'role': 'assistant', 'content': '', 'tool_calls': [
        {'id': f'call-{len(results) + 1}', 'type': 'function',
         'function': {'name': name, 'arguments': json.dumps(arguments)}}]}


def _install_worker_model(monkeypatch, source=None):
    from test_execution_control import config, Response
    from production_fixtures import swiss_slots

    cfg = config()
    monkeypatch.setattr('manimind.worker_adapters.load_llm_runtime_config', lambda: cfg)

    def send(req, timeout):
        body = json.loads(req.data)
        if source is None:
            payload = json.loads(next(message['content'] for message in body['messages']
                if message['role'] == 'user').split('输入载荷（JSON）：\n', 1)[1])
            role_id = payload['task']['owner_role']
            text = {
                'html_worker': json.dumps(swiss_slots()),
                'svg_worker': '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1280 720"><text x="40" y="80">demo</text></svg>',
                'manim_worker': "from manim import *\nclass SegmentSeg1Scene(Scene):\n    def construct(self):\n        self.add(Text('demo'))\n",
            }[role_id]
        else:
            text = source
        return Response({'choices': [{'message': _worker_tool_reply(text, body['messages'])}],
                         'usage': {'prompt_tokens': 10, 'completion_tokens': 4}})

    monkeypatch.setattr('manimind.llm_client._open_model_http', send)


def _install_text_stub(monkeypatch: pytest.MonkeyPatch) -> None:
    from production_fixtures import visual_report, layout_report
    def fake_render(folder,path,**_):
        path.write_bytes(b'external renderer fixture')
        from manimind.swiss_production import sha
        import json
        path.with_suffix('.render.json').write_text(json.dumps({'errors':[], 'source_sha256':sha(folder/'index.html'),
            'chart_area_fraction':.6,**layout_report()}),encoding='utf-8')
        return path
    monkeypatch.setattr('manimind.worker_adapters.render_html_to_video',fake_render)
    monkeypatch.setattr('manimind.worker_adapters.inspect_video',visual_report)
    _install_worker_model(monkeypatch)


def test_html_adapter_renders_html_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan = _plan(tmp_path)
    segment = plan.segments[0]
    _install_text_stub(monkeypatch)
    from production_fixtures import visual_report
    def measured(video, **kwargs):
        quality = visual_report(video, **kwargs)
        quality['duration_seconds'] = 12.375
        Path(quality['report_path']).write_text(json.dumps(quality), encoding='utf-8')
        return quality
    monkeypatch.setattr('manimind.worker_adapters.inspect_video', measured)
    result = HtmlWorkerAdapter().render(
        plan=plan,
        segment=segment,
        task=_task("render.seg-1.html", "html_worker"),
        session_id="session-1",
        shared_context=_shared_context(),
    )
    assert result.artifact_files
    assert Path(result.artifact_files[0]).exists()
    assert result.metadata['visual_quality']['duration_seconds'] == 12.375


def test_svg_adapter_renders_svg_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan = _plan(tmp_path)
    segment = plan.segments[0]
    _install_text_stub(monkeypatch)
    result = SvgWorkerAdapter().render(
        plan=plan,
        segment=segment,
        task=_task("render.seg-1.svg", "svg_worker"),
        session_id="session-1",
        shared_context=_shared_context(),
    )
    assert result.artifact_files
    assert Path(result.artifact_files[0]).exists()


@pytest.mark.parametrize('kind', ['html', 'svg', 'manim'])
def test_rework_can_patch_the_complete_original_source_without_rewriting(tmp_path, monkeypatch, kind):
    from test_execution_control import Response
    from production_fixtures import swiss_slots

    _install_text_stub(monkeypatch)
    plan = _plan(tmp_path)
    segment, shared = plan.segments[0], _shared_context()
    preserved = 'preserve unchanged content ' * 1200
    if kind == 'html':
        slots = swiss_slots()
        slots['markup'] += '<!--' + preserved + '--><div>old-label</div>'
        original = json.dumps(slots, ensure_ascii=False)
        previous = Path(plan.runtime_layout.output_dir) / kind / segment.id / shared['swiss_shots'][0]['shot_id'] / 'slots.json'
        adapter = HtmlWorkerAdapter()
    elif kind == 'svg':
        original = '<svg xmlns="http://www.w3.org/2000/svg"><!--' + preserved + '--><text>old-label</text></svg>'
        previous = Path(plan.runtime_layout.output_dir) / kind / segment.id / 'scene.svg'
        adapter = SvgWorkerAdapter()
    else:
        original = ("from manim import *\nclass SegmentSeg1Scene(Scene):\n"
                    "    def construct(self):\n        self.add(Text('old-label'))\n# " + preserved + '\n')
        original = original.replace('\n', '\r\n')
        previous = Path(plan.runtime_layout.output_dir) / kind / segment.id / 'scene.py'
        monkeypatch.setenv('MANIMIND_MANIM_BACKEND', 'manimce')
        monkeypatch.setenv('MANIMIND_MANIM_PATH', str(tmp_path / 'manim'))
        (tmp_path / 'manim').write_bytes(b'fixture executable; rendering is replaced below')
        def render(**kwargs):
            (kwargs['media_dir'] / 'SegmentSeg1Scene.mp4').write_bytes(b'fixture video')
            return True, 'ok'
        monkeypatch.setattr('manimind.worker_adapters._render_scene', render)
        adapter = ManimWorkerAdapter()
    previous.parent.mkdir(parents=True, exist_ok=True)
    previous.write_bytes(original.encode('utf-8'))
    monkeypatch.setattr('manimind.production_control.load_control', lambda _: {'revisions': {segment.id: 1}})
    revised = original.replace('old-label', 'new-label')
    source_sha = hashlib.sha256(revised.encode()).hexdigest()
    calls, pages = [], []

    def send(req, timeout):
        messages = json.loads(req.data)['messages']
        result = next((json.loads(message['content']) for message in reversed(messages) if message['role'] == 'tool'), None)
        if not calls:
            name, arguments = 'read_source', {}
        elif calls[-1] == 'read_source':
            assert result['source_sha256'] == hashlib.sha256(original.encode()).hexdigest()
            assert result['offset'] == sum(len(page) for page in pages)
            pages.append(result['source'])
            if result['next_offset'] is not None:
                name, arguments = 'read_source', {'offset': result['next_offset']}
            else:
                assert ''.join(pages) == original, 'rework must start with the complete original source'
                name, arguments = 'patch_source', {'expected_sha256': result['source_sha256'], 'old': 'old-label', 'new': 'new-label'}
        elif calls[-1] == 'patch_source':
            assert result['source_sha256'] == source_sha
            name, arguments = 'render_candidate', {'source_sha256': source_sha}
        else:
            assert calls[-1] == 'render_candidate' and result['status'] == 'pass'
            name, arguments = 'submit_candidate', {'source_sha256': source_sha}
        calls.append(name)
        return Response({'choices': [{'message': {'role': 'assistant', 'content': '', 'tool_calls': [
            {'id': f'rework-{len(calls)}', 'type': 'function', 'function': {'name': name, 'arguments': json.dumps(arguments)}}]}}],
            'usage': {'prompt_tokens': 10, 'completion_tokens': 4}})

    monkeypatch.setattr('manimind.llm_client._open_model_http', send)
    adapter.render(plan=plan, segment=segment, task=_task('render.seg-1.' + kind, kind + '_worker'),
        session_id='rework', shared_context=shared)
    assert calls == ['read_source'] * ((len(original) + 11999) // 12000) + [
        'patch_source', 'render_candidate', 'submit_candidate']
    candidate = next(Path(plan.runtime_layout.session_context_root).glob('rework/agent-work/*/candidate.txt'))
    assert candidate.read_bytes().decode('utf-8') == revised
    parent = json.loads(candidate.with_name('parent-source.json').read_text(encoding='utf-8'))
    assert Path(parent['source_artifact']).read_bytes() == original.encode('utf-8')
    assert parent['parent_source_sha256'] == hashlib.sha256(original.encode('utf-8')).hexdigest()


def test_manim_adapter_raises_when_binary_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan = _plan(tmp_path)
    segment = plan.segments[0]
    monkeypatch.setattr("manimind.worker_adapters._find_tool", lambda *_args, **_kwargs: None)
    with pytest.raises(WorkerExecutionError):
        ManimWorkerAdapter().render(
            plan=plan,
            segment=segment,
            task=_task("render.seg-1.manim", "manim_worker"),
            session_id="session-1",
            shared_context=_shared_context(),
        )


@pytest.mark.parametrize('backend,package,other_backend',[
    ('manimgl','manimlib','manimce'),('manimce','manim','manimgl')])
def test_scene_validator_enforces_selected_backend_and_scene_identity(backend,package,other_backend) -> None:
    code = f"from {package} import *\nclass Demo(Scene):\n    def construct(self):\n        self.add(Text('demo'))\n"
    _validate_scene_code(code, "Demo", backend=backend)
    with pytest.raises(WorkerExecutionError, match="missing_manim_star_import"):
        _validate_scene_code(code, "Demo", backend=other_backend)
    with pytest.raises(WorkerExecutionError, match="scene_class_mismatch"):
        _validate_scene_code(code, "OtherScene", backend=backend)


def test_manimgl_command_uses_gl_flags(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace
    from manimind.worker_adapters import _render_scene

    captured = {}

    def fake_run(command, **kwargs):
        captured.update(command=command, **kwargs)
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    monkeypatch.setattr("manimind.execution_control.run_logged_process", fake_run)
    success, _ = _render_scene(manim_bin=str(tmp_path / "manimgl"), scene_file=tmp_path / "scene.py",
                               scene_class="Demo", quality="qh", timeout=10,
                               media_dir=tmp_path / "media", backend="manimgl")
    assert success
    assert "--hd" in captured["command"] and "-w" in captured["command"]
    assert "--video_dir" in captured["command"] and "--media_dir" not in captured["command"]
    assert "--config_file" in captured["command"]
    assert captured['command'][captured['command'].index('--resolution')+1] == '1920x1080'
    assert captured["env"]["PATH"].startswith(str(tmp_path))


def test_html_renderer_uses_the_shared_canvas_instead_of_old_default(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from manimind.worker_adapters import render_html_to_video
    target = tmp_path/'scene.mp4'
    captured = []

    def render(command, **kwargs):
        captured.extend(command)
        target.write_bytes(b'fixture video')
        return SimpleNamespace(returncode=0, stdout='', stderr='')

    monkeypatch.setattr('manimind.execution_control.run_logged_process', render)
    render_html_to_video(tmp_path, target)
    assert captured[captured.index('--width')+1] == '1920'
    assert captured[captured.index('--height')+1] == '1080'


def test_manimgl_worker_preserves_backend_through_render(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from production_fixtures import visual_report
    monkeypatch.setattr('manimind.worker_adapters.inspect_video',visual_report)
    monkeypatch.setenv("MANIMIND_MANIM_BACKEND", "manimgl")
    monkeypatch.setenv("MANIMIND_MANIMGL_PATH", str(tmp_path / "manimgl"))
    _install_worker_model(monkeypatch,
        "from manimlib import *\nclass SegmentSeg1Scene(Scene):\n    def construct(self):\n        self.add(Text('demo'))\n")

    def fake_render(**kwargs):
        assert kwargs["backend"] == "manimgl"
        (kwargs["media_dir"] / "SegmentSeg1Scene.mp4").write_bytes(b"rendered")
        return True, "ok"

    monkeypatch.setattr("manimind.worker_adapters._render_scene", fake_render)
    plan = _plan(tmp_path)
    result = ManimWorkerAdapter().render(plan=plan, segment=plan.segments[0],
        task=_task("render.seg-1.manim", "manim_worker"), session_id="session-1", shared_context=_shared_context())
    assert result.metadata["backend"] == "manimgl"
    assert (Path(plan.runtime_layout.output_dir) / "manim" / "seg-1" / "media" / "manimgl").is_dir()


@pytest.mark.parametrize('repair_passes',[True,False])
def test_html_execution_failure_is_repaired_and_never_bypassed(tmp_path,monkeypatch,repair_passes):
    from production_fixtures import visual_report
    from manimind.worker_adapters import WorkerExecutionError
    _install_text_stub(monkeypatch)
    inspected=[]

    def inspect(path, **kwargs):
        inspected.append(path)
        if len(inspected)==1 or not repair_passes:
            raise RuntimeError('frame_extraction_failed')
        return visual_report(path, **kwargs)

    monkeypatch.setattr('manimind.worker_adapters.inspect_video',inspect)
    plan=_plan(tmp_path)
    kwargs={'plan':plan,'segment':plan.segments[0],'task':_task('render.seg-1.html','html_worker'),
            'session_id':'session-1','shared_context':_shared_context()}
    if repair_passes:
        result=HtmlWorkerAdapter().render(**kwargs)
        assert result.metadata['attempts']==2
    else:
        with pytest.raises(WorkerExecutionError,match='html_render_or_visual_quality_failed'):
            HtmlWorkerAdapter().render(**kwargs)
    assert len(inspected)==(3 if repair_passes else 4)
    if repair_passes:
        assert 'preflight' in inspected[0].parts and 'preflight' in inspected[1].parts
        assert 'preflight' not in inspected[-1].parts


def test_storyboard_events_do_not_replace_required_html_qa_times(tmp_path,monkeypatch):
    from manimind import worker_adapters
    captured=[]
    monkeypatch.setattr(worker_adapters,'inspect_video',lambda path,**kwargs:captured.append(kwargs['key_times']) or {})
    shared={'_swiss_shot':{'start_seconds':0,'end_seconds':20,'key_times':[4]},
            'storyboard_outline':[{'visual_beats':[{'end_fraction':.8}]}]}
    worker_adapters._inspect_video(tmp_path/'scene.mp4',shared,key_times=[.4,10,15,19.2])
    assert captured==[[.4,4,10,15,16,19.2]]


def test_swiss_layout_problem_times_are_included_in_actual_qa_frames(tmp_path,monkeypatch):
    from production_fixtures import visual_report
    _install_text_stub(monkeypatch)
    original = __import__('manimind.worker_adapters',fromlist=['render_html_to_video']).render_html_to_video
    inspected=[]
    def render(folder,path,**kwargs):
        original(folder,path,**kwargs)
        report=path.with_suffix('.render.json')
        browser=json.loads(report.read_text(encoding='utf-8'))
        clean=browser['layout_samples'][0]
        browser['layout_samples']=[{**clean,'end_seconds':8/30,'frames_scanned':9},
            {**clean,'time_seconds':.3,'end_seconds':10/30,'frames_scanned':2,
             'text_overlap_warnings':[{'a_selector':'#a','b_selector':'#b','overlap_fraction':.2}]},
            {**clean,'time_seconds':11/30,'frames_scanned':clean['frames_scanned']-11}]
        report.write_text(json.dumps(browser),encoding='utf-8')
    def inspect(path,**kwargs):
        inspected.append((path,kwargs['key_times']))
        return visual_report(path,**kwargs)
    monkeypatch.setattr('manimind.worker_adapters.render_html_to_video',render)
    monkeypatch.setattr('manimind.worker_adapters.inspect_video',inspect)
    plan=_plan(tmp_path)
    shared=_shared_context()
    shared['_swiss_shot']=shared['swiss_shots'][0]
    result=HtmlWorkerAdapter().render(plan=plan,segment=plan.segments[0],task=_task('render.seg-1.html','html_worker'),
        session_id='session-1',shared_context=shared)
    assert .3 in inspected[-1][1] and result.metadata['visual_quality']['layout_diagnostics']
    assert Path(result.metadata['visual_quality']['layout_report_path']).is_file()


def test_swiss_browser_errors_return_to_worker_with_failure_evidence(tmp_path,monkeypatch):
    import json
    _install_text_stub(monkeypatch)
    original_render=__import__('manimind.worker_adapters',fromlist=['render_html_to_video']).render_html_to_video
    attempts=[]
    def render(folder,path,**kwargs):
        original_render(folder,path,**kwargs)
        attempts.append(path)
        if len(attempts)==1:
            report=path.with_suffix('.render.json')
            browser=json.loads(report.read_text(encoding='utf-8'));browser['errors']=['console: broken chart']
            report.write_text(json.dumps(browser),encoding='utf-8')
    monkeypatch.setattr('manimind.worker_adapters.render_html_to_video',render)
    plan=_plan(tmp_path)
    result=HtmlWorkerAdapter().render(plan=plan,segment=plan.segments[0],task=_task('render.seg-1.html','html_worker'),
        session_id='session-1',shared_context=_shared_context())
    assert len(attempts)==3 and result.metadata['attempts']==2
    assert all('preflight' in path.parts for path in attempts[:2])
    assert (attempts[-1].parent/'attempt-1.failure.json').is_file()


def test_swiss_severe_overlap_returns_to_worker_before_candidate_submission(tmp_path,monkeypatch):
    _install_text_stub(monkeypatch)
    from manimind import worker_adapters
    original=worker_adapters.render_html_to_video
    attempts=[]
    def render(folder,path,**kwargs):
        original(folder,path,**kwargs)
        if 'preflight' in path.parts:return
        attempts.append(path)
        if len(attempts)==1:
            report=path.with_suffix('.render.json')
            data=json.loads(report.read_text(encoding='utf-8'))
            data['layout_samples'][0]['text_overlap_warnings']=[
                {'a_selector':'#title','b_selector':'#formula','overlap_fraction':1.0}]
            report.write_text(json.dumps(data),encoding='utf-8')
    monkeypatch.setattr(worker_adapters,'render_html_to_video',render)
    plan=_plan(tmp_path)
    result=HtmlWorkerAdapter().render(plan=plan,segment=plan.segments[0],task=_task('render.seg-1.html','html_worker'),
        session_id='session-1',shared_context=_shared_context())
    assert len(attempts)==2 and result.metadata['attempts']==2
    failure=attempts[0].parent/'attempt-1.failure.json'
    assert 'layout_geometry_blocked' in failure.read_text(encoding='utf-8')


@pytest.mark.parametrize('body,blocked',[
    ("from local_labels import LABEL;self.add(Text(LABEL));self.wait(.6)",False),
    ("self.add(Text('first'),Text('second'));self.wait(.6)",True),
    ("self.add(MarkupText('<b>first</b>'),MarkupText('<i>second</i>'));self.wait(.6)",True),
    ("self.add(Text('worker subtitle').shift(DOWN*3));self.wait(.6)",True),
    ("a=Text('first').shift(LEFT*3);b=Text('second').shift(RIGHT*3);self.add(a,b);self.play(a.animate.move_to(ORIGIN),b.animate.move_to(ORIGIN),run_time=.4);self.wait(.6)",True),
    ("a=Text('label');b=Text('label').shift(RIGHT*a.width*.82);self.add(a,b);self.wait(.2);self.play(b.animate.move_to(a),run_time=.4);self.wait(.6)",True),
    ("self.add(Text('first').shift(UP),Text('second').shift(DOWN));self.wait(.6)",False),
    ("a=Text('A').shift(LEFT*2);b=Text('B').shift(RIGHT*2);self.add(a,b);self.play(a.animate.shift(RIGHT*4),b.animate.shift(LEFT*4),run_time=.4);self.wait(.3)",False),
    ("g=VGroup(Text('x'),Text('y'));g.layout_overlap_group='layered typography';self.add(g);self.wait(.6)",False),
    ("self.add(Text('hidden'),Rectangle(width=5,height=2,fill_opacity=1));self.wait(.6)",True),
    ("self.add(VGroup(Rectangle(width=5,height=2,fill_opacity=1),Text('visible')));self.wait(.6)",False),
])
def test_real_manim_layout_gate(tmp_path,monkeypatch,body,blocked):
    if 'local_labels' in body:
        (tmp_path/'local_labels.py').write_text("LABEL='local'",encoding='utf-8')
    pytest.importorskip('manim')
    from manimind.worker_adapters import _render_scene, _manim_executable
    executable=_manim_executable('manimce')
    if not executable:pytest.skip('Manim CE executable unavailable')
    source=tmp_path/'scene.py'
    source.write_text('from manim import *\nclass LayoutScene(Scene):\n    def construct(self):\n        '+body+'\n',encoding='utf-8')
    def render():return _render_scene(manim_bin=executable,scene_file=source,scene_class='LayoutScene',
                                    quality='ql',timeout=90,media_dir=tmp_path/'media')
    if blocked:
        with pytest.raises(ValueError,match='layout_geometry_blocked'):render()
    else:
        success,log=render();assert success,log
    report=json.loads((tmp_path/'media/layout.json').read_text(encoding='utf-8'))
    assert report['source_sha256']==hashlib.sha256(source.read_bytes()).hexdigest()
    assert report['layout_scope']['frames_scanned']>0


@pytest.mark.parametrize('kind',['html','svg','manim'])
def test_real_worker_harness_sends_each_tool_error_back_to_the_worker_model(tmp_path,monkeypatch,kind):
    import json
    from test_execution_control import config,Response
    from production_fixtures import swiss_slots,visual_report
    from manimind.swiss_production import sha
    cfg=config();cfg.worker.model='deepseek-flash'
    calls=[];renders=[]
    text={'html':json.dumps(swiss_slots()),
          'svg':'<svg xmlns="http://www.w3.org/2000/svg"><text>current source</text></svg>',
          'manim':"from manim import *\nclass SegmentSeg1Scene(Scene):\n    def construct(self):\n        pass\n"}[kind]
    def send(req,timeout):
        calls.append(json.loads(req.data))
        return Response({'choices':[{'message':_worker_tool_reply(text, calls[-1]['messages'])}],
                         'usage':{'prompt_tokens':10,'completion_tokens':4}})
    monkeypatch.setattr('manimind.llm_client._open_model_http',send)
    monkeypatch.setattr('manimind.worker_adapters.load_llm_runtime_config',lambda:cfg)
    monkeypatch.setattr('manimind.worker_adapters._find_tool',lambda *a:'fixture-renderer')
    monkeypatch.setattr('manimind.worker_adapters.inspect_video',visual_report)
    monkeypatch.setenv('MANIMIND_MANIM_BACKEND','manimce')
    def render_html(folder,path,**kwargs):
        renders.append(path)
        if len(renders)<3:raise WorkerExecutionError('browser failure '+str(len(renders)))
        path.write_bytes(b'fixture video')
        from production_fixtures import layout_report
        path.with_suffix('.render.json').write_text(json.dumps({'errors':[],
            'source_sha256':sha(folder/'index.html'),'chart_area_fraction':.6,**layout_report()}),encoding='utf-8')
        return path
    def render_manim(**kwargs):
        renders.append(kwargs['scene_file'])
        if len(renders)<3:return False,'Traceback: render failure '+str(len(renders))
        (kwargs['media_dir']/'SegmentSeg1Scene.mp4').write_bytes(b'fixture video')
        return True,'ok'
    monkeypatch.setattr('manimind.worker_adapters.render_html_to_video',render_html)
    monkeypatch.setattr('manimind.worker_adapters._render_scene',render_manim)
    plan=_plan(tmp_path)
    adapter={'html':HtmlWorkerAdapter,'svg':SvgWorkerAdapter,'manim':ManimWorkerAdapter}[kind]()
    result=adapter.render(plan=plan,segment=plan.segments[0],task=_task('render.seg-1.'+kind,kind+'_worker'),
        session_id='offline-errors',shared_context=_shared_context())
    assert result.metadata['attempts']==3 and len(renders)==(4 if kind=='html' else 3)
    assert len(calls)==6
    for index,body in enumerate(calls[3:5],1):
        assert body['model']=='deepseek-flash'
        feedback=json.loads(next(message['content'] for message in reversed(body['messages'])
                                 if message['role']=='tool'))
        assert 'traceback' not in feedback
        diagnostic = json.loads(Path(feedback['evidence'][0]['path']).read_text(encoding='utf-8'))
        assert f'failure {index}' in json.dumps(diagnostic)
        written = next(call for message in body['messages'] for call in message.get('tool_calls', [])
                       if call['function']['name']=='write_source')
        assert json.loads(written['function']['arguments'])['content']==text
    from manimind.execution_control import ledger_summary
    assert ledger_summary(Path(plan.runtime_layout.project_context_dir))['sends']==len(calls)


def test_html_tool_feedback_keeps_stdout_and_full_stderr(tmp_path,monkeypatch):
    from types import SimpleNamespace
    from manimind.worker_adapters import render_html_to_video
    secret='private-renderer-key-12345'
    monkeypatch.setenv('MANIMIND_TEST_API_KEY',secret)
    tail='actual root failure at end of stderr'
    monkeypatch.setattr('manimind.execution_control.run_logged_process',lambda *a,**kw:SimpleNamespace(
        returncode=1,stdout='browser context before error',stderr='x'*1800+secret+tail))
    with pytest.raises(WorkerExecutionError) as failed:render_html_to_video(tmp_path,tmp_path/'scene.mp4')
    assert tail in str(failed.value) and 'browser context before error' in str(failed.value)
    assert secret not in str(failed.value)


@pytest.mark.parametrize('backend', ['manimce','manimgl'])
def test_manim_reuses_render_after_qa_failure_and_freezes_attempt_evidence(tmp_path, monkeypatch, backend):
    from production_fixtures import visual_report
    monkeypatch.setenv('MANIMIND_MANIM_BACKEND',backend)
    monkeypatch.setenv('MANIMIND_MANIMGL_PATH',str(tmp_path/'manimgl'))
    monkeypatch.setattr('manimind.worker_adapters._find_tool',lambda *args:str(tmp_path/'manim'))
    package = 'manimlib' if backend=='manimgl' else 'manim'
    _install_worker_model(monkeypatch, f'from {package} import *\nclass SegmentSeg1Scene(Scene):\n    def construct(self):\n        pass\n')
    renders, inspections = [], []
    def render(**kwargs):
        renders.append(kwargs)
        (kwargs['media_dir']/'SegmentSeg1Scene.mp4').write_bytes(b'fixed rendered media')
        return True, 'actual renderer log'
    def inspect(path, **kwargs):
        inspections.append(path)
        if len(inspections)==1:
            raise RuntimeError('visual_quality_failed:fixture QA interruption')
        return visual_report(path, **kwargs)
    monkeypatch.setattr('manimind.worker_adapters._render_scene',render)
    monkeypatch.setattr('manimind.worker_adapters.inspect_video',inspect)
    plan=_plan(tmp_path)
    result=ManimWorkerAdapter().render(plan=plan,segment=plan.segments[0],
        task=_task('render.seg-1.manim','manim_worker'),session_id='cache-test',shared_context=_shared_context())
    assert len(renders)==1 and len(inspections)==2 and result.metadata['attempts']==2
    assert renders[0]['scene_file'].name=='scene.py'
    attempts=sorted((Path(plan.runtime_layout.output_dir)/'manim/seg-1/attempts').iterdir())
    assert len(attempts)==2
    for attempt in attempts:
        assert (attempt/'scene.mp4').read_bytes()==b'fixed rendered media'
        assert (attempt/'render.log').read_text(encoding='utf-8')=='actual renderer log'


def test_render_environment_ignores_qa_rules_but_tracks_fonts_and_fps(tmp_path, monkeypatch):
    from manimind.worker_adapters import _render_environment_key
    root=Path(__file__).resolve().parents[1]
    read=Path.read_bytes
    original=_render_environment_key('html')
    monkeypatch.setattr(Path,'read_bytes',lambda p:read(p)+(b' changed QA' if p==root/'src/manimind/visual_quality.py' else b''))
    assert _render_environment_key('html')==original
    font=next((root/'resources/skills/html-animation/fonts').glob('*.ttf'))
    monkeypatch.setattr(Path,'read_bytes',lambda p:read(p)+(b' changed font' if p==font else b''))
    assert _render_environment_key('html')!=original
    monkeypatch.setattr(Path,'read_bytes',read)
    monkeypatch.setenv('MANIMIND_RENDER_FPS','24')
    assert _render_environment_key('html')!=original


@pytest.mark.parametrize('site_path', [
    'Lib/site-packages', 'lib/python3.11/site-packages',
    'lib64/python3.11/site-packages', 'lib/python3/dist-packages',
])
@pytest.mark.parametrize('package', ['manim', 'manimpango'])
def test_render_environment_tracks_renderer_package_versions(tmp_path, site_path, package):
    from manimind.worker_adapters import _render_environment_key
    executable=tmp_path/('Scripts/manim.exe' if site_path.startswith('Lib/') else 'bin/manim')
    executable.parent.mkdir()
    executable.write_bytes(b'unchanged renderer launcher')
    metadata=tmp_path/site_path/f'{package}-0.19.0.dist-info/METADATA'
    metadata.parent.mkdir(parents=True)
    metadata.write_text(f'Name: {package}\nVersion: 0.19.0\n',encoding='utf-8')
    original=_render_environment_key('manimce',executable=str(executable))
    assert _render_environment_key('manimce',executable=str(executable))==original
    metadata.write_text(f'Name: {package}\nVersion: 0.20.0\n',encoding='utf-8')
    assert _render_environment_key('manimce',executable=str(executable))!=original


def test_manim_cache_changes_when_geometry_instrumentation_changes(monkeypatch):
    from manimind.worker_adapters import _render_environment_key
    helper=Path(__file__).resolve().parents[1]/'scripts/manim_layout.py'
    original=_render_environment_key('manimce')
    read=Path.read_bytes
    monkeypatch.setattr(Path,'read_bytes',lambda p:read(p)+(b'changed geometry' if p==helper else b''))
    assert _render_environment_key('manimce')!=original


def test_layout_binding_keeps_the_base_quality_receipt_immutable(tmp_path):
    from manimind.worker_adapters import _bind_layout_quality
    from production_fixtures import layout_report
    base=tmp_path/'ocr.json';base.write_text('{"status":"pass"}',encoding='utf-8')
    layout=tmp_path/'layout.json';layout.write_text(json.dumps(layout_report()),encoding='utf-8')
    before=base.read_bytes()
    result=_bind_layout_quality({'report_path':str(base),'status':'pass','samples':[]},layout,tmp_path)
    assert base.read_bytes()==before
    assert Path(result['report_path'])!=base and Path(result['report_path']).is_file()
    assert result['layout_report_sha256']==hashlib.sha256(layout.read_bytes()).hexdigest()


def test_partial_manim_clip_cannot_stand_in_for_the_completed_scene(tmp_path):
    from manimind.worker_adapters import _locate_rendered_video
    partial=tmp_path/'partial_movie_files'/'unfinished.mp4'
    partial.parent.mkdir()
    partial.write_bytes(b'partial clip')
    assert _locate_rendered_video(tmp_path,'ExpectedScene') is None
    final=tmp_path/'ExpectedScene.mp4'
    final.write_bytes(b'completed scene')
    assert _locate_rendered_video(tmp_path,'ExpectedScene') == final


def test_outer_worker_cache_rechecks_changed_qa_and_renderer_settings(tmp_path, monkeypatch):
    from production_fixtures import visual_report
    monkeypatch.setenv('MANIMIND_MANIM_BACKEND','manimce')
    monkeypatch.setattr('manimind.worker_adapters._find_tool',lambda *args:str(tmp_path/'manim'))
    code='from manim import *\nclass SegmentSeg1Scene(Scene):\n    def construct(self):\n        pass\n'
    _install_worker_model(monkeypatch,code)
    renders, inspections = [], []
    def render(**kwargs):
        renders.append(kwargs)
        (kwargs['media_dir']/'SegmentSeg1Scene.mp4').write_bytes(b'fixed video')
        return True,'actual render log'
    def inspect(path,**kwargs):
        inspections.append(path)
        return visual_report(path,**kwargs)
    monkeypatch.setattr('manimind.worker_adapters._render_scene',render)
    monkeypatch.setattr('manimind.worker_adapters.inspect_video',inspect)
    plan=_plan(tmp_path)
    kwargs=dict(plan=plan,segment=plan.segments[0],task=_task('render.seg-1.manim','manim_worker'),
                session_id='cache-layers',shared_context=_shared_context())
    first=ManimWorkerAdapter().render(**kwargs)
    monkeypatch.setenv('MANIMIND_FRAME_OCR_COMMAND',json.dumps(['fixture-ocr','{input}','{output}']))
    second=ManimWorkerAdapter().render(**kwargs)
    assert len(renders)==1 and len(inspections)==2
    assert first.metadata['llm_generation']['agent_work_id']!=second.metadata['llm_generation']['agent_work_id']
    cached=ManimWorkerAdapter().render(**kwargs)
    assert cached.metadata['tool_cache_hit']
    assert cached.metadata['llm_generation']['request']['new_sends']==0
    assert second.metadata['llm_generation']['request']['new_sends']>0
    assert cached.metadata['llm_generation']['token_usage']==second.metadata['llm_generation']['token_usage']
    assert len(inspections)==2
    ManimWorkerAdapter(quality='qm').render(**kwargs)
    assert len(renders)==2 and len(inspections)==3


@pytest.mark.parametrize('actual',[3.0,11.1,12.0,12.9,14.0])
def test_manim_rejects_measured_duration_drift_inside_the_repair_loop(tmp_path,monkeypatch,actual):
    from production_fixtures import visual_report
    from manimind.failure import failure_feedback
    monkeypatch.setenv('MANIMIND_MANIM_BACKEND','manimce')
    monkeypatch.setattr('manimind.worker_adapters._find_tool',lambda *args:str(tmp_path/'manim'))
    source='from manim import *\nclass SegmentSeg1Scene(Scene):\n    def construct(self):\n        pass\n'
    _install_worker_model(monkeypatch,source)
    def render(**kwargs):
        (kwargs['media_dir']/'SegmentSeg1Scene.mp4').write_bytes(b'fixed video')
        return True,'rendered'
    def inspect(path,**kwargs):
        quality=visual_report(path,**kwargs)
        quality['duration_seconds']=actual
        Path(quality['report_path']).write_text(json.dumps(quality),encoding='utf-8')
        return quality
    monkeypatch.setattr('manimind.worker_adapters._render_scene',render)
    monkeypatch.setattr('manimind.worker_adapters.inspect_video',inspect)
    plan=_plan(tmp_path)
    args=dict(plan=plan,segment=plan.segments[0],task=_task('render.seg-1.manim','manim_worker'),
              session_id='timing',shared_context=_shared_context())
    if abs(actual-12)>1:
        with pytest.raises(WorkerExecutionError,match='manim_duration_mismatch') as error:
            ManimWorkerAdapter(max_repair_rounds=0).render(**args)
        diagnostics=failure_feedback(error.value)['quality_diagnostics']
        assert any(row.get('issues',[{}])[0].get('metrics',{}).get('expected_seconds')==12 for row in diagnostics)
    else:
        assert ManimWorkerAdapter(max_repair_rounds=0).render(**args).metadata['visual_quality']['duration_seconds']==actual
