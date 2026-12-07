"""执行器与人工审核闭环测试。"""

from manimind import role_executor
from manimind.stages import plan as script_stage

from manimind.stages import audio as audio_stage
from manimind.stages import dispatch as dispatch_stage

import json
from pathlib import Path

import pytest

from manimind.bootstrap import build_runtime_layout
from manimind.context_assembly import build_context_packet
from production_fixtures import run_stages_to_review as run_to_review
from manimind.models import (
    PipelineStage,
    RuntimeLayout,
    SegmentModality,
    SegmentSpec,
    SourceBundle,
)
from manimind.post_produce import _finalize_delivery as finalize_delivery
from production_fixtures import adapter_review as apply_human_review_decision
from manimind.runtime import load_project_runtime
from manimind.worker_adapters import WorkerRunResult
from manimind.workflow import build_project_plan


def test_render_review_reads_current_source_with_hash_and_truncation(tmp_path):
    import hashlib
    from types import SimpleNamespace
    from manimind.stages.review import _render_source_evidence
    output=tmp_path/'outputs'
    output.mkdir()
    source=output/'scene.html'
    source.write_text('x'*30005,encoding='utf-8')
    plan=SimpleNamespace(runtime_layout=SimpleNamespace(output_dir=str(output)))
    rows=_render_source_evidence(plan,[{'segment_id':'s','artifact_files':[str(source),str(source)]}])
    assert len(rows)==1 and rows[0]['truncated'] is True
    assert rows[0]['character_count']==30005 and len(rows[0]['text'])==30000
    assert rows[0]['sha256']==hashlib.sha256(source.read_bytes()).hexdigest()


def test_render_review_refuses_source_outside_outputs(tmp_path):
    from types import SimpleNamespace
    from manimind.stages.review import _render_source_evidence
    source=tmp_path/'private.py'
    source.write_text('private',encoding='utf-8')
    plan=SimpleNamespace(runtime_layout=SimpleNamespace(output_dir=str(tmp_path/'outputs')))
    with pytest.raises(ValueError,match='render_source_outside_output_dir'):
        _render_source_evidence(plan,[{'artifact_files':[str(source)]}])


def test_review_compaction_preserves_every_ocr_text_and_full_local_evidence():
    import copy
    from manimind.stages.review import _review_render_evidence
    samples=[{'time_seconds':i+.25,'text_units':i,'small_word_count':0,
        'lines':[{'text':f'画面{i//3}', 'words':[{'text':'细节','x':j} for j in range(50)]}]} for i in range(100)]
    original=[{'artifact_files':['scene.html','frame.png'],
        'metadata':{'visual_quality':{'status':'pass','issues':[],'samples':samples}}}]
    before=copy.deepcopy(original)
    compact=_review_render_evidence(original)[0]
    quality=compact['metadata']['visual_quality']
    assert original==before
    assert quality['sample_count']==100 and quality['maximum_text_units']==99
    assert len(quality['samples'])<=4
    assert sum(s['sample_count'] for s in quality['ocr_text_timeline'])==100
    assert {s['text'] for s in quality['ocr_text_timeline']}=={f'画面{i//3}' for i in range(100)}
    assert compact['artifact_file_count']==2 and compact['artifact_files']==['scene.html']
    assert len(json.dumps(compact))<len(json.dumps(original))//4


def _build_demo_plan(root: Path, source_file: Path):
    plan = build_project_plan(
        project_id="demo-review",
        title="demo-review",
        source_bundle=SourceBundle(
            paper_path=str(source_file),
            note_paths=[],
            audience="test",
            style_refs=["minimal"],
        ),
        segments=[
            SegmentSpec(
                id="seg-1",
                title="hybrid",
                goal="goal",
                narration="先取一个点，再观察它的变化。",
                modality=SegmentModality.HYBRID,
                formulas=["x^2"],
                requires_svg_motion=True,
            )
        ],
    )
    layout = build_runtime_layout("demo-review", root=root)
    plan.runtime_layout = RuntimeLayout(
        project_context_dir=layout.project_context_dir,
        session_context_root=layout.session_context_root,
        output_dir=layout.output_dir,
        bootstrap_report=layout.bootstrap_report,
        doctor_report=layout.doctor_report,
    )
    return plan


def _install_executor_stubs(monkeypatch: pytest.MonkeyPatch) -> None:
    from production_fixtures import wrap_role,wrap_render,install_voice
    install_voice(monkeypatch)
    monkeypatch.setattr("manimind.role_executor.load_llm_runtime_config", lambda: object())
    monkeypatch.setattr(dispatch_stage, "load_llm_runtime_config", lambda: object())

    def _fake_call_json_role(**kwargs):
        role_id = kwargs["role_id"]
        payload = kwargs["payload"]
        if role_id == "explorer":
            return (
                {
                    "document_findings": payload["documents"],
                    "formula_candidates": ["x^2"],
                    "glossary_candidates": ["term"],
                    "story_beats": ["beat-1", "beat-2"],
                    "risk_flags": ["keep-notation-stable"],
                    "source_highlights": ["highlight"],
                },
                {"route": "worker", "model": "stub-explorer"},
            )
        if role_id == "lead":
            return (
                {
                    "research_summary": "summary",
                    "glossary_terms": ["term"],
                    "formula_catalog": [
                        {
                            "formula": "x^2",
                            "explanation": "demo explanation",
                            "usage": "demo usage",
                        }
                    ],
                    "style_guide": ["short sentences", "consistent notation"],
                },
                {"route": "primary", "model": "stub-lead"},
            )
        if role_id == "planner":
            segment_priorities = [
                {
                    "segment_id": item["id"],
                    "objective": item["goal"],
                    "primary_worker_path": item["modality"],
                    "estimated_seconds": item["estimated_seconds"],
                }
                for item in payload["segments"]
            ]
            return (
                {
                    "segment_priorities": segment_priorities,
                    "must_checks": ["math-correctness"],
                    "risk_flags": ["keep-notation-stable"],
                    "visual_briefs": [{"segment_id": "seg-1", "brief": "demo"}],
                    "narrative_arc": ["setup", "proof"],
                },
                {"route": "worker", "model": "stub-planner"},
            )
        if role_id == "coordinator":
            outline = []
            for item in payload["segments"]:
                outline.append(
                    {
                        "segment_id": item["id"],
                        "title": item["title"],
                        "goal": item["goal"],
                        "narration": item["narration"],
                        "modality": item["modality"],
                        "estimated_seconds": item["estimated_seconds"],
                        "formulas": item.get("formulas", []),
                        "html_motion_notes": item.get("html_motion_notes", []),
                        "scene_beats": ["beat"],
                        "worker_instructions": {
                            "html": "html instruction",
                            "manim": "manim instruction",
                            "svg": "svg instruction",
                        },
                    }
                )
            return (
                {
                    "script_outline": outline,
                    "storyboard_master": {"theme": "demo"},
                    "handoff_notes": {"review_focus": ["consistency"]},
                },
                {"route": "worker", "model": "stub-coordinator"},
            )
        if role_id == "reviewer":
            assert payload['master_script']['segments']
            assert payload['preparation_audit']['status']=='pass'
            assert payload['visual_audits']
            assert 'documents' not in payload and 'render_source_evidence' not in payload
            return (
                {
                    "summary": "review draft",
                    "decision": "pending_human_confirmation",
                    "risk_notes": ["spot-check formulas"],
                    "must_check": ["final terminology"],
                    "evidence_checks": [{"name": "rendered-assets", "status": "ok"}],
                    "script_quality": {"has_hooks": True},
                    "return_recommendation_if_needed": {"should_return": False},
                },
                {"route": "review", "model": "stub-reviewer"},
            )
        raise AssertionError(f"unexpected role: {role_id}")

    def _fake_render_with_worker(
        *,
        plan,
        segment,
        task,
        session_id,
        shared_context,
        prompt_cache=None,
    ):
        del session_id, shared_context, prompt_cache
        root = Path(plan.runtime_layout.output_dir)
        if task.owner_role == "html_worker":
            out_dir = root / "html" / segment.id
            out_dir.mkdir(parents=True, exist_ok=True)
            target = out_dir / "index.html"
            target.write_text("<!doctype html><html><body>demo</body></html>", encoding="utf-8")
            return WorkerRunResult(
                worker_role=task.owner_role,
                segment_id=segment.id,
                summary="html ok",
                artifact_files=[str(target)],
                metadata={"worker": "html"},
            )
        if task.owner_role == "svg_worker":
            out_dir = root / "svg" / segment.id
            out_dir.mkdir(parents=True, exist_ok=True)
            target = out_dir / "scene.svg"
            target.write_text(
                "<svg xmlns=\"http://www.w3.org/2000/svg\" viewBox=\"0 0 1280 720\"></svg>",
                encoding="utf-8",
            )
            return WorkerRunResult(
                worker_role=task.owner_role,
                segment_id=segment.id,
                summary="svg ok",
                artifact_files=[str(target)],
                metadata={"worker": "svg"},
            )

        out_dir = root / "manim" / segment.id
        out_dir.mkdir(parents=True, exist_ok=True)
        scene_py = out_dir / "scene.py"
        scene_mp4 = out_dir / "scene.mp4"
        render_log = out_dir / "render.log"
        scene_py.write_text("from manim import *\n", encoding="utf-8")
        scene_mp4.write_bytes(b"fake-mp4")
        render_log.write_text("ok", encoding="utf-8")
        return WorkerRunResult(
            worker_role=task.owner_role,
            segment_id=segment.id,
            summary="manim ok",
            artifact_files=[str(scene_py), str(scene_mp4), str(render_log)],
            metadata={"worker": "manim"},
        )

    monkeypatch.setattr("manimind.role_executor.call_json_role", wrap_role(_fake_call_json_role))
    monkeypatch.setattr(dispatch_stage, "render_with_worker", wrap_render(_fake_render_with_worker))


def test_run_to_review_reaches_review_stage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_file = tmp_path / "source.md"
    source_file.write_text(
        "极大函数定义 $$f^*(x)=\\sup_{r>0}\\frac{1}{|B|}\\int_B|f|$$",
        encoding="utf-8",
    )
    plan = _build_demo_plan(tmp_path, source_file)
    _install_executor_stubs(monkeypatch)

    result = run_to_review(
        plan=plan,
        session_id="session-1",
        source_manifest="demo.json",
    )

    assert result["current_stage"] == "review"
    assert "review_evidence" in result
    assert Path(result["review_evidence"]).exists()
    runtime = load_project_runtime(plan)
    assert runtime.state["current_stage"] == "review"
    task_by_id = {item["id"]: item for item in runtime.execution_tasks}
    assert task_by_id["review.outputs"]["status"] == "in_progress"
    events_path = Path(plan.runtime_layout.project_context_dir) / "events.jsonl"
    events_text = events_path.read_text(encoding="utf-8")
    assert '"event": "review.draft"' in events_text
    draft = next(json.loads(line)["payload"] for line in events_text.splitlines()
                 if json.loads(line).get("event") == "review.draft")
    assert draft['review_kind']=='technical_delivery_check'
    assert draft['authority']=='local_technical_checks'
    assert 'llm_generation' not in draft
    assert (tmp_path / "outputs" / "demo-review" / "html" / "seg-1" / "index.html").exists()
    assert (tmp_path / "outputs" / "demo-review" / "svg" / "seg-1" / "scene.svg").exists()
    assert (tmp_path / "runtime" / "projects" / "demo-review" / "artifacts" / "demo-review.style.guide.json").exists()


def test_planner_can_skip_non_primary_worker_routes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_file = tmp_path / "source.md"
    source_file.write_text("proof $$x^2$$", encoding="utf-8")
    plan = _build_demo_plan(tmp_path, source_file)
    _install_executor_stubs(monkeypatch)

    from manimind.role_executor import call_json_role as original_call

    def _planner_prefers_html(**kwargs):
        payload, meta = original_call(**kwargs)
        if kwargs["role_id"] == "planner":
            payload["segment_priorities"][0]["primary_worker_path"] = "html"
        return payload, meta

    monkeypatch.setattr("manimind.role_executor.call_json_role", _planner_prefers_html)

    run_to_review(plan=plan, session_id="session-1", source_manifest="demo.json")

    assert (tmp_path / "outputs" / "demo-review" / "html" / "seg-1" / "index.html").exists()
    assert not (tmp_path / "outputs" / "demo-review" / "svg" / "seg-1" / "scene.svg").exists()
    assert not (tmp_path / "outputs" / "demo-review" / "manim" / "seg-1" / "scene.mp4").exists()

    runtime = load_project_runtime(plan)
    task_by_id = {item["id"]: item for item in runtime.execution_tasks}
    assert task_by_id["render.seg-1.svg"]["status"] == "completed"
    assert task_by_id["render.seg-1.manim"]["status"] == "completed"

    events_path = Path(plan.runtime_layout.project_context_dir) / "events.jsonl"
    events_text = events_path.read_text(encoding="utf-8")
    assert "skipped_by_plan" in events_text


@pytest.mark.parametrize('decision', ['approve', 'return'])
@pytest.mark.parametrize('reason', ['human feedback', None])
def test_public_review_decision_always_uses_production_graph(monkeypatch, decision, reason):
    from manimind.review_workflow import apply_human_review_decision as public_decision

    plan = object()
    result = object()
    calls = []

    def decide(current_plan, session_id, **kwargs):
        calls.append((current_plan, session_id, kwargs))
        return result

    monkeypatch.setattr('manimind.production_control.decide', decide)
    checks = {'whole_recording': True}
    assert public_decision(plan, 'session-1', decision=decision, checkpoint='audio',
        reason=reason, must_fix='fallback feedback', should_keep='preserve accepted work',
        prompt_patch='context', target_roles=['coordinator'], segment_id='seg-1',
        shot_id='shot-1', binding='current-binding', timing_only=True,
        listening_checks=checks) is result
    assert calls == [(plan, 'session-1', {
        'decision': decision, 'checkpoint': 'audio', 'reason': reason or 'fallback feedback',
        'segment_id': 'seg-1', 'shot_id': 'shot-1', 'binding': 'current-binding',
        'timing_only': True, 'listening_checks': checks,
    })]


def test_human_review_approve_unlocks_post_produce(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_file = tmp_path / "source.md"
    source_file.write_text("proof $$m(E)=\\frac{1}{\\alpha}\\int_E|f|$$", encoding="utf-8")
    plan = _build_demo_plan(tmp_path, source_file)
    _install_executor_stubs(monkeypatch)
    run_to_review(plan=plan, session_id="session-1", source_manifest="demo.json")

    result = apply_human_review_decision(
        plan=plan,
        session_id="session-1",
        decision="approve",
        reason="looks good",
    )

    assert result["decision"] == "approved"
    runtime = load_project_runtime(plan)
    assert runtime.state["current_stage"] == "post_produce"
    review_report = Path(result["review_report"])
    assert review_report.exists()
    from manimind.artifact_store import review_input_bindings
    assert json.loads(review_report.read_text(encoding='utf-8')) == {
        'project_id': plan.project_id, 'decision': 'approved', 'reason': 'looks good',
        'check_result': 'pass', 'authority': 'user_decision',
        'review_session_id': 'session-1',
        'input_bindings': review_input_bindings(plan, 'session-1'),
    }
    assert result['review_task_status'] == 'completed'
    events = [json.loads(line) for line in (
        Path(plan.runtime_layout.session_context_root) / 'session-1' / 'events.jsonl'
    ).read_text(encoding='utf-8').splitlines()]
    approval = [event for event in events if event['event'] == 'review.decision']
    assert len(approval) == 1
    assert approval[0]['payload'] == {'decision': 'approved', 'reason': 'looks good'}


def test_human_review_return_writes_feedback_and_injects_context(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_file = tmp_path / "source.md"
    source_file.write_text("proof $$a>b$$", encoding="utf-8")
    plan = _build_demo_plan(tmp_path, source_file)
    _install_executor_stubs(monkeypatch)
    run_to_review(plan=plan, session_id="session-1", source_manifest="demo.json")

    result = apply_human_review_decision(
        plan=plan,
        session_id="session-1",
        decision="return",
        reason="needs fix",
        must_fix="repair notation",
        prompt_patch="use consistent alpha notation",
        target_roles=["coordinator", "reviewer"],
    )

    assert result["decision"] == "return"
    latest = Path(result["review_return_latest"])
    assert latest.exists()
    payload = json.loads(latest.read_text(encoding="utf-8"))
    assert payload["decision"] == "return"
    assert payload["reason"] == "needs fix"

    runtime = load_project_runtime(plan)
    assert runtime.state["current_stage"] == "blocked"

    packet = build_context_packet(
        plan=plan,
        role_id="coordinator",
        stage=PipelineStage.PLAN,
        allow_disallowed_stage=True,
        session_id="session-1",
    )
    feedback = packet["human_feedback"]
    assert isinstance(feedback, dict)
    assert feedback.get("reason") == "needs fix"


def test_finalize_delivery_builds_asset_manifest_and_done_stage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_file = tmp_path / "source.md"
    source_file.write_text("proof $$a>b$$", encoding="utf-8")
    plan = _build_demo_plan(tmp_path, source_file)
    _install_executor_stubs(monkeypatch)
    run_to_review(plan=plan, session_id="session-1", source_manifest="demo.json")
    apply_human_review_decision(
        plan=plan,
        session_id="session-1",
        decision="approve",
        reason="ok",
    )

    def _fake_build_final_video(**kwargs):
        output_dir = kwargs["output_dir"]
        video_dir = Path(output_dir) / "video"
        video_dir.mkdir(parents=True, exist_ok=True)
        target = video_dir / "final.mp4"
        target.write_bytes(b"fake-video")
        return str(target), None

    monkeypatch.setattr("manimind.post_produce._build_final_video", _fake_build_final_video)
    monkeypatch.setattr("manimind.post_produce._probe_video_duration", lambda _path: 12.5)
    monkeypatch.setattr("manimind.post_produce._render_html_segment_video", lambda *_args, **_kwargs: None)

    result = finalize_delivery(
        plan=plan,
        session_id="session-1",
        tts_provider="noop",
    )
    assert Path(result["asset_manifest"]).exists()
    assert Path(result['archive']['manifest']).is_file()
    assert result["subtitle_file"] is not None
    assert Path(result["subtitle_file"]).exists()
    runtime = load_project_runtime(plan)
    assert runtime.state["current_stage"] == "done"
    assert "00:00:04,500" in Path(result["subtitle_file"]).read_text(encoding="utf-8")  # measured audio includes the expanded spoken formula


@pytest.fixture
def prepared_review(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    source = tmp_path / "source.md"
    source.write_text("proof $$x^2$$", encoding="utf-8")
    plan = _build_demo_plan(tmp_path, source)
    _install_executor_stubs(monkeypatch)
    run_to_review(plan=plan, session_id="session-1", source_manifest="demo.json")
    return plan


@pytest.mark.parametrize("after_approval", [False, True])
@pytest.mark.parametrize("changed", ["paper", "media", "script", "plan"])
def test_review_rejects_changed_inputs(prepared_review, changed: str, after_approval: bool) -> None:
    from manimind.artifact_store import output_path_for_key

    plan = prepared_review
    if after_approval:
        apply_human_review_decision(plan, "session-1", decision="approve")
    if changed == "plan":
        plan.segments[0].goal = "a different proof"
    else:
        target = {
            "paper": Path(plan.source_bundle.paper_path),
            "media": Path(plan.runtime_layout.output_dir) / "manim" / "seg-1" / "scene.mp4",
            "script": output_path_for_key(plan, "session-1", f"{plan.project_id}.narration.script"),
        }[changed]
        target.write_bytes(target.read_bytes() + b"\n")
    with pytest.raises(RuntimeError, match="review_inputs_changed"):
        if after_approval:
            finalize_delivery(plan, "session-1", tts_provider="noop")
        else:
            apply_human_review_decision(plan, "session-1", decision="approve")
    assert not (Path(plan.runtime_layout.output_dir) / "video").exists()


def test_review_video_export_keeps_human_review_pending(prepared_review, monkeypatch, tmp_path):
    from types import SimpleNamespace
    from manimind import post_produce
    from manimind.models import TaskStatus
    target = tmp_path/'review.mp4'
    target.write_bytes(b'encoded review fixture')
    monkeypatch.setattr(post_produce, '_resolve_ffmpeg_path', lambda:'ffmpeg')
    monkeypatch.setattr(post_produce.subprocess, 'run', lambda *args, **kwargs:SimpleNamespace(returncode=0,stderr='',stdout='1.0'))
    monkeypatch.setattr(post_produce, '_build_final_video', lambda **kwargs:(str(target),None))
    monkeypatch.setattr(post_produce, '_probe_video_duration', lambda _:1.0)
    result=post_produce.export_review_video(prepared_review,'session-1')
    assert result['status']=='review_video' and result['human_review']=='pending'
    assert next(t.status for t in prepared_review.execution_tasks if t.id=='review.outputs')==TaskStatus.IN_PROGRESS
    assert next(t.status for t in prepared_review.execution_tasks if t.id=='package.delivery')==TaskStatus.PENDING


def test_script_only_stops_before_audio_and_resets_downstream(prepared_review, monkeypatch):
    from legacy_stage_harness import _rerun_unattended as rerun
    from manimind.models import TaskStatus

    def unexpected_audio(**kwargs):
        pytest.fail('script-only must not synthesize audio')

    monkeypatch.setattr(audio_stage, 'synthesize_and_build_timing', unexpected_audio)
    result = rerun(plan=prepared_review, session_id='session-1', source_manifest='demo.json',
                   runner_name='plan', script_only=True)
    assert result['data']['script_prepared'] is True
    assert result['data']['audio_pending'] is True
    tasks = {task.id: task for task in prepared_review.execution_tasks}
    assert tasks['plan.storyboard'].status != TaskStatus.COMPLETED
    assert tasks['review.outputs'].status == TaskStatus.PENDING
    assert all(task.status == TaskStatus.PENDING for task in tasks.values() if task.stage == PipelineStage.DISPATCH)


def test_failed_preproduction_audit_never_calls_tts(prepared_review, monkeypatch):
    original_call = role_executor.call_json_role

    def reject_audit(**kwargs):
        reply, meta = original_call(**kwargs)
        if kwargs['recipe'].name == 'script-preflight':
            reply['return_recommendation_if_needed']['should_return'] = True
        return reply, meta

    def unexpected_audio(**kwargs):
        pytest.fail('failed text audit must stop before audio')

    monkeypatch.setattr(role_executor, 'call_json_role', reject_audit)
    monkeypatch.setattr(audio_stage, 'synthesize_and_build_timing', unexpected_audio)
    with pytest.raises(ValueError, match='return_recommended'):
        script_stage.run_script_stage(plan=prepared_review, session_id='session-1', cfg=object(), prompt_cache=None)


def test_language_only_preflight_return_reaches_existing_editor_without_extra_repair(prepared_review,monkeypatch):
    original=role_executor.call_json_role
    calls=[]
    def call(**kwargs):
        recipe=kwargs['recipe'].name;calls.append(recipe)
        reply,meta=original(**kwargs)
        if recipe=='script-preflight':
            assert kwargs['payload']['audit_scope']=='narration'
            assert reply['audit_scope']=='narration'
            assert not any(c['name']=='visual_load' for c in reply['evidence_checks'])
        if recipe=='script-preflight' and not kwargs['payload'].get('baseline'):
            for check in reply['evidence_checks']:
                if check['name'] in {'spoken_language','language_consistency'}:
                    check.update(status='block',evidence='制作指令不得直接读入旁白。')
            reply['return_recommendation_if_needed']['should_return']=True
        if recipe=='humanizer-editorial':
            assert kwargs['payload']['mathematical_audit']['editorial_pending']
            assert kwargs['payload']['documents']
            assert kwargs['payload']['humanizer_task']['reconstruction']
            assert kwargs['payload']['full_narration']
            assert not {'segments','seed_storyboard_outline','planner_brief','research_summary'} & kwargs['payload'].keys()
        return reply,meta
    monkeypatch.setattr(role_executor,'call_json_role',call)
    monkeypatch.setattr(audio_stage,'synthesize_and_build_timing',lambda **_:pytest.fail('script stop must not synthesize'))
    result=script_stage.run_script_stage(plan=prepared_review,session_id='session-1',cfg=object(),prompt_cache=None)
    assert result['script_prepared']
    assert calls.count('humanizer-editorial')==1 and calls.count('script-preflight')==2
    assert 'script-repair' not in calls


def test_editor_spacing_is_restored_before_mandatory_final_audit(prepared_review,monkeypatch):
    import copy
    original=role_executor.call_json_role
    seen=[];expected=[]
    def call(**kwargs):
        reply,meta=original(**kwargs)
        if kwargs['recipe'].name=='humanizer-editorial':
            expected.extend(copy.deepcopy(row['formulas']) for row in kwargs['payload']['candidate']['segments'])
            for row in reply['script_outline']:
                row['formulas']=[r'\quad '+value for value in row['formulas']]
        if kwargs['recipe'].name=='script-preflight' and kwargs['payload'].get('baseline'):
            seen.append('full-final-audit')
            assert [row['formulas'] for row in kwargs['payload']['candidate']['segments']]==expected
        return reply,meta
    monkeypatch.setattr(role_executor,'call_json_role',call)
    monkeypatch.setattr(audio_stage,'synthesize_and_build_timing',lambda **_:pytest.fail('must remain at script stop'))
    result=script_stage.run_script_stage(plan=prepared_review,session_id='session-1',cfg=object(),prompt_cache=None)
    assert result['script_prepared'] and seen==['full-final-audit']


def test_source_changes_invalidate_preproduction(prepared_review):
    from manimind.production_quality import require_preproduction
    from manimind.artifact_store import output_path_for_key

    plan = prepared_review
    script = json.loads(output_path_for_key(plan, 'session-1', f'{plan.project_id}.narration.script').read_text(encoding='utf-8'))
    require_preproduction(script, plan)
    Path(plan.source_bundle.paper_path).write_text('changed source', encoding='utf-8')
    with pytest.raises(ValueError, match='production_source_changed'):
        require_preproduction(script, plan)


def test_prepared_script_audio_never_rewrites_accepted_prose(prepared_review, monkeypatch):
    from manimind.artifact_store import output_path_for_key
    from legacy_stage_harness import _rerun_unattended as rerun
    path = output_path_for_key(prepared_review, 'session-1', f'{prepared_review.project_id}.narration.script')
    original = path.read_bytes()
    monkeypatch.setattr(role_executor, 'call_json_role', lambda **kwargs: pytest.fail('accepted script must not be rewritten'))
    result = rerun(plan=prepared_review, session_id='session-1', source_manifest='demo.json', runner_name='plan',
                   use_prepared_script=True)
    assert result['data']['reused_prepared_script'] is True
    assert path.read_bytes() == original


def test_prepared_manuscript_policy_recheck_does_not_require_future_visuals(prepared_review,monkeypatch):
    from manimind.artifact_store import output_path_for_key
    path=output_path_for_key(prepared_review,'session-1',f'{prepared_review.project_id}.narration.script')
    script=json.loads(path.read_text(encoding='utf-8'))
    text=script['full_narration']
    script['production_quality']['policy_sha256']='previous-text-policy'
    path.write_text(json.dumps(script,ensure_ascii=False),encoding='utf-8')
    original=role_executor.call_json_role
    calls=[]
    def call(**kwargs):
        calls.append(kwargs['recipe'].name)
        assert kwargs['recipe'].name=='script-preflight'
        assert kwargs['payload']['audit_scope']=='narration'
        assert kwargs['payload']['full_narration']==text
        assert kwargs['payload']['humanizer_task']['reconstruction']
        return original(**kwargs)
    monkeypatch.setattr(role_executor,'call_json_role',call)
    result=script_stage.resume_prepared_audio(plan=prepared_review,session_id='session-1',cfg=object())
    current=json.loads(path.read_text(encoding='utf-8'))
    assert result['reused_prepared_script'] and calls==['script-preflight']
    assert current['full_narration']==text and current['production_quality']['final_audit']['scope']=='narration'


def test_visual_replan_rejects_a_single_changed_word(prepared_review, monkeypatch):
    original = role_executor.call_json_role

    def change_prose(**kwargs):
        reply, meta = original(**kwargs)
        if kwargs['recipe'].name == 'approved-visual-plan':
            reply['script_outline'][0]['narration'] += '额外一句。'
        return reply, meta

    monkeypatch.setattr(role_executor, 'call_json_role', change_prose)
    with pytest.raises(ValueError, match='visual_replan_changed_accepted_script'):
        script_stage.replan_approved_visuals(plan=prepared_review, session_id='session-1', cfg=object(), prompt_cache=None)


def test_unreviewed_draft_still_requires_math_editor_and_final_audit(prepared_review, monkeypatch, tmp_path):
    from manimind.artifact_store import output_path_for_key
    from legacy_stage_harness import _rerun_unattended as rerun
    plan = prepared_review
    script = json.loads(output_path_for_key(plan, 'session-1', f'{plan.project_id}.narration.script').read_text(encoding='utf-8'))
    draft = tmp_path/'unreviewed.json'
    script['revision_request'] = {'summary':'untrusted prior feedback; never an approval'}
    draft.write_text(json.dumps(script), encoding='utf-8')
    original = role_executor.call_json_role
    calls = []

    def spy(**kwargs):
        calls.append(kwargs['recipe'].name)
        assert kwargs['recipe'].name not in {'continuous-script', 'coordinator-storyboard', 'planner-research'}
        return original(**kwargs)

    monkeypatch.setattr(role_executor, 'call_json_role', spy)
    result = rerun(plan=plan, session_id='session-1', source_manifest='demo.json', runner_name='plan',
                   script_only=True, script_draft=str(draft))
    assert result['data']['script_prepared'] is True
    assert calls.count('script-preflight') == 2
    assert calls[0] == 'script-repair'
    assert 'humanizer-editorial' in calls


def test_preproduction_repair_is_reviewed_again_before_editor(prepared_review, monkeypatch):
    original = role_executor.call_json_role
    calls = []

    def reject_first(**kwargs):
        calls.append(kwargs['recipe'].name)
        result, meta = original(**kwargs)
        if kwargs['recipe'].name == 'script-preflight' and calls.count('script-preflight') == 1:
            result['return_recommendation_if_needed']['should_return'] = True
            next(c for c in result['evidence_checks'] if c['name']=='mathematics').update(
                status='block',evidence='数学条件需要定向修正后重审。')
        return result, meta

    monkeypatch.setattr(role_executor, 'call_json_role', reject_first)
    result = script_stage.run_script_stage(plan=prepared_review, session_id='session-1', cfg=object(),
                                     prompt_cache=None)
    assert result['script_prepared'] is True
    assert calls.count('script-repair') == 1
    assert calls.count('script-preflight') == 3
    assert calls.index('script-repair') < calls.index('humanizer-editorial')


def test_return_requires_new_review_before_approval(prepared_review) -> None:
    plan = prepared_review
    apply_human_review_decision(plan, "session-1", decision="return")
    with pytest.raises(RuntimeError, match="review_not_ready"):
        apply_human_review_decision(plan, "session-1", decision="approve")


def test_finalize_rejects_legacy_unbound_approval(prepared_review) -> None:
    from manimind.artifact_store import output_path_for_key

    plan = prepared_review
    result = apply_human_review_decision(plan, "session-1", decision="approve")
    report_path = Path(result["review_report"])
    report = json.loads(report_path.read_text(encoding="utf-8"))
    report.pop("input_bindings")
    report_path.write_text(json.dumps(report), encoding="utf-8")
    with pytest.raises(RuntimeError, match="review_binding_required"):
        finalize_delivery(plan, "session-1", tts_provider="noop")
    assert not output_path_for_key(plan, "session-1", f"{plan.project_id}.asset.manifest").exists()


def test_finalize_does_not_finish_when_video_build_fails(prepared_review, monkeypatch: pytest.MonkeyPatch) -> None:
    plan = prepared_review
    apply_human_review_decision(plan, "session-1", decision="approve")
    monkeypatch.setattr("manimind.post_produce._build_final_video", lambda **_: (None, "missing_segment_videos:seg-1"))
    with pytest.raises(RuntimeError, match="final_video_failed:missing_segment_videos"):
        finalize_delivery(plan, "session-1", tts_provider="noop")
    assert load_project_runtime(plan).state["current_stage"] != "done"


def test_archive_failure_keeps_delivery_incomplete_and_reuses_composed_video(prepared_review,monkeypatch):
    from manimind import post_produce
    plan=prepared_review
    apply_human_review_decision(plan,'session-1',decision='approve')
    output=Path(plan.runtime_layout.output_dir)
    video=output/'final-recovery.mp4'
    builds=[]
    def build(**kwargs):
        builds.append(1);video.write_bytes(b'composed video');return str(video),None
    archive=post_produce._archive_delivery
    attempts=[]
    def fail_once(*args,**kwargs):
        attempts.append(1)
        if len(attempts)==1:raise OSError('fixture archive disk failure')
        return archive(*args,**kwargs)
    monkeypatch.setattr(post_produce,'_build_final_video',build)
    monkeypatch.setattr(post_produce,'_probe_video_duration',lambda _:4.5)
    monkeypatch.setattr(post_produce,'_archive_delivery',fail_once)
    with pytest.raises(OSError,match='fixture archive disk failure'):
        finalize_delivery(plan,'session-1',tts_provider='noop')
    assert next(t for t in plan.execution_tasks if t.id=='package.delivery').status.value!='completed'
    result=finalize_delivery(plan,'session-1',tts_provider='noop')
    assert len(builds)==1 and len(attempts)==2 and Path(result['archive']['manifest']).is_file()


def test_finalize_prefers_audio_timing_over_raw_hybrid_duration(prepared_review, monkeypatch: pytest.MonkeyPatch) -> None:
    plan = prepared_review
    apply_human_review_decision(plan, "session-1", decision="approve")
    video = Path(plan.runtime_layout.output_dir) / "preview.mp4"
    video.write_bytes(b"preview")
    monkeypatch.setattr("manimind.post_produce._build_final_video", lambda **_: (str(video), None))
    monkeypatch.setattr("manimind.post_produce._collect_segment_videos", lambda *_: ["part-a", "part-b"])
    monkeypatch.setattr("manimind.post_produce._probe_video_duration", lambda clip: {"part-a": 1.25, "part-b": 2.75}[clip])
    result = finalize_delivery(plan, "session-1", tts_provider="noop")
    assert "00:00:04,500" in Path(result["subtitle_file"]).read_text(encoding="utf-8")
    manifest = json.loads(Path(result["asset_manifest"]).read_text(encoding="utf-8"))
    assert manifest["subtitle_timing"]["segments"] == {"seg-1": 4.5}
    assert manifest["subtitle_timing"]["source"] == 'measured_audio_with_video_fallback'


def test_review_rejects_missing_render_evidence(prepared_review) -> None:
    from manimind.artifact_store import output_path_for_key, review_input_bindings

    plan = prepared_review
    path = output_path_for_key(plan, "session-1", f"{plan.project_id}.review.evidence")
    evidence = json.loads(path.read_text(encoding="utf-8"))
    evidence["render_evidence"].pop()
    path.write_text(json.dumps(evidence), encoding="utf-8")
    with pytest.raises(ValueError, match="review_evidence_coverage_mismatch"):
        review_input_bindings(plan, "session-1")


def test_selective_dispatch_preserves_other_segment_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from manimind.artifact_store import review_input_bindings
    from manimind.stages.dispatch import run_dispatch_stage

    source = tmp_path / "source.md"
    source.write_text("proof $$x^2$$", encoding="utf-8")
    plan = _build_demo_plan(tmp_path, source)
    segments = [plan.segments[0], SegmentSpec(id="seg-2", title="second", goal="goal",
                                             narration="second narration", modality=SegmentModality.MANIM)]
    expanded = build_project_plan(project_id=plan.project_id, title=plan.title,
                                  source_bundle=plan.source_bundle, segments=segments)
    expanded.runtime_layout = plan.runtime_layout
    _install_executor_stubs(monkeypatch)
    run_to_review(plan=expanded, session_id="session-1", source_manifest="demo.json")
    result = run_dispatch_stage(plan=expanded, session_id="session-1", segment_id="seg-1", call_role=role_executor.call_json_role)
    assert {item["segment_id"] for item in result["render_evidence"]} == {"seg-1", "seg-2"}
    assert review_input_bindings(expanded, "session-1")["files"]


def test_review_rejects_false_planner_skip(prepared_review) -> None:
    from manimind.artifact_store import output_path_for_key, review_input_bindings

    plan = prepared_review
    path = output_path_for_key(plan, "session-1", f"{plan.project_id}.review.evidence")
    evidence = json.loads(path.read_text(encoding="utf-8"))
    evidence["render_evidence"][0]["metadata"]["dispatch_decision"] = "skipped_by_plan"
    path.write_text(json.dumps(evidence), encoding="utf-8")
    with pytest.raises(ValueError, match="review_render_evidence_missing"):
        review_input_bindings(plan, "session-1")


def test_review_binds_remote_audio_receipt(prepared_review) -> None:
    from manimind.artifact_store import review_input_bindings

    plan = prepared_review
    audio = Path(plan.runtime_layout.output_dir) / "remote.wav"
    audio.write_bytes(b"audio")
    receipt = audio.with_suffix(".receipt.json")
    receipt.write_text('{"request_id": "original"}', encoding="utf-8")
    timing = Path(plan.runtime_layout.project_context_dir) / "timing_manifest.json"
    timing.write_text(json.dumps({"segments": {"seg-1": {"audio_path": str(audio)}}}), encoding="utf-8")
    before = review_input_bindings(plan, "session-1")
    receipt.write_text('{"request_id": "changed"}', encoding="utf-8")
    assert before != review_input_bindings(plan, "session-1")


@pytest.mark.parametrize("stage", ["plan", "finalize"])
def test_remote_speech_failure_does_not_fall_back_to_silent_success(
    prepared_review, monkeypatch: pytest.MonkeyPatch, stage: str,
) -> None:
    from types import SimpleNamespace
    from manimind.stages.audio import synthesize_and_build_timing

    plan = prepared_review

    def fail(_job):
        raise RuntimeError("speech unavailable")

    monkeypatch.setenv("MANIMIND_TTS_PROVIDER", "remote_speech")
    monkeypatch.setattr("manimind.tts.build_tts_adapter", lambda *_: SimpleNamespace(synthesize=fail))
    monkeypatch.setattr("manimind.post_produce.build_tts_adapter", lambda *_: SimpleNamespace(synthesize=fail))
    if stage == "finalize":
        # Audio is required before rendering/approval. Removing reviewed timing
        # must invalidate delivery instead of silently synthesizing new audio.
        apply_human_review_decision(plan, "session-1", decision="approve")
        timing = Path(plan.runtime_layout.project_context_dir) / "timing_manifest.json"
        timing.unlink(missing_ok=True)
    with pytest.raises(RuntimeError, match="remote_tts_failed" if stage=='plan' else 'review_inputs_changed'):
        if stage == "plan":
            synthesize_and_build_timing(plan=plan, session_id="session-1", cfg=object(),
                storyboard_outline=[{"segment_id": "seg-1", "narration_text": "hello"}], handoff_notes={})
        else:
            finalize_delivery(plan, "session-1", tts_provider="remote_speech")


def test_dispatch_failure_keeps_successful_evidence(prepared_review, monkeypatch):
    from manimind.artifact_store import output_path_for_key
    from manimind.worker_adapters import WorkerExecutionError

    plan = prepared_review
    render = dispatch_stage.render_with_worker

    def fail_one(**kwargs):
        if kwargs["task"].owner_role == "manim_worker":
            raise WorkerExecutionError("missing_render_dependency")
        return render(**kwargs)

    monkeypatch.setattr(dispatch_stage, "render_with_worker", fail_one)
    with pytest.raises(RuntimeError, match="render_failed"):
        dispatch_stage.run_dispatch_stage(plan=plan, session_id="session-1", call_role=role_executor.call_json_role)
    path = output_path_for_key(plan, "session-1", f"{plan.project_id}.review.evidence")
    evidence = json.loads(path.read_text(encoding="utf-8"))["render_evidence"]
    assert any(item["artifact_files"] for item in evidence if item["worker_role"] == "html_worker")
    assert any(item["metadata"].get("dispatch_decision") == "failed" for item in evidence)


@pytest.mark.parametrize('wrapped',[False,True])
def test_exhausted_shot_preserves_independent_dispatch_and_original_failure(prepared_review, monkeypatch, wrapped):
    from types import SimpleNamespace
    from manimind.agent_harness import CandidateRejected
    from manimind import agent_harness, worker_adapters
    from manimind.artifact_store import output_path_for_key
    seen=[]
    failure=CandidateRejected('agent_content_repair_limit:swiss_head_and_chart_required')
    def exhausted(**kwargs):
        raise failure
    monkeypatch.setattr(agent_harness,'run_worker_agent',exhausted)
    def fail(**kwargs):
        seen.append(kwargs['task'].id)
        if wrapped:
            return worker_adapters._generate_worker_candidate(cfg=None,role_id=kwargs['task'].owner_role,
                bundle=SimpleNamespace(system_prompt='fixture',user_prompt='fixture'),validate=lambda _:None,
                checked={},artifacts=lambda:[],source_check=None)
        raise failure
    monkeypatch.setattr(dispatch_stage,'render_with_worker',fail)
    monkeypatch.setenv('MANIMIND_ACTIVE_SHOTS','1')
    with pytest.raises(RuntimeError,match='render_failed') as caught:
        dispatch_stage.run_dispatch_stage(plan=prepared_review,session_id='session-1',call_role=role_executor.call_json_role)
    original = caught.value.__cause__
    assert (original.__cause__ is failure if wrapped else original is failure)
    path=output_path_for_key(prepared_review,'session-1',f'{prepared_review.project_id}.review.evidence')
    rows=json.loads(path.read_text(encoding='utf-8'))['render_evidence']
    failed = [row for row in rows if row['metadata'].get('dispatch_decision')=='failed']
    assert len(seen)==len(failed)==3 and len(set(seen))==3
    assert all('agent_content_repair_limit' in row['metadata']['blocked_reason'] for row in failed)
    assert not any(row['metadata'].get('blocked_reason')=='dispatch_stopped_after_blocked_request' for row in rows)


def test_dispatch_uses_the_supplied_role_engine_for_legacy_shot_planning(prepared_review, monkeypatch):

    original = role_executor.call_json_role
    calls = []
    def supplied(**kwargs):
        calls.append(kwargs['recipe'].name)
        return original(**kwargs)
    monkeypatch.setattr(role_executor, 'call_json_role', lambda **_: pytest.fail('dispatch must use its supplied engine'))
    result = dispatch_stage.run_dispatch_stage(plan=prepared_review, session_id='session-1', call_role=supplied)
    assert calls == ['swiss-shot-plan']
    assert result['rendered_tasks']


def test_dispatch_receives_measured_audio_duration_after_reload(prepared_review, monkeypatch):
    from manimind.artifact_store import output_path_for_key

    plan = prepared_review
    script_path = output_path_for_key(plan, "session-1", f"{plan.project_id}.narration.script")
    original_script = script_path.read_text(encoding="utf-8")
    timing_path = Path(plan.runtime_layout.project_context_dir) / "timing_manifest.json"
    from production_fixtures import write_voice
    from types import SimpleNamespace
    script=json.loads(original_script)
    measured=timing_path.with_name('measured.wav')
    monkeypatch.setattr('manimind.tts.build_tts_adapter',lambda *_:SimpleNamespace(
        synthesize=lambda job:write_voice(measured,job.script_text,duration=3.125)))
    audio_stage.synthesize_and_build_timing(plan=plan,session_id='session-1',cfg=object(),
        storyboard_outline=script['script_outline'],handoff_notes={})
    captured = []
    render = dispatch_stage.render_with_worker
    from dataclasses import replace
    original_segment_by_id = dispatch_stage._segment_by_id

    def stale_segment(current_plan, segment_id):
        return replace(original_segment_by_id(current_plan, segment_id),
                       narration="stale manifest narration", formulas=["stale formula"])

    monkeypatch.setattr(dispatch_stage, "_segment_by_id", stale_segment)

    def capture(**kwargs):
        captured.append((kwargs["segment"], kwargs["shared_context"]))
        return render(**kwargs)

    monkeypatch.setattr(dispatch_stage, "render_with_worker", capture)
    dispatch_stage.run_dispatch_stage(plan=plan, session_id="session-1", segment_id="seg-1", call_role=role_executor.call_json_role)
    assert captured
    for segment, shared in captured:
        assert segment.estimated_seconds == 4
        entry = shared["storyboard_outline"][0]
        assert entry["duration_seconds"] == 3.125
        assert entry["timing_source"] == "measured_audio"
        assert segment.narration == entry["narration"]
        assert segment.formulas == entry["formulas"]
        assert shared["handoff_notes"]["seg-1"]["duration_seconds"] == 3.125
    assert script_path.read_text(encoding="utf-8") == original_script


@pytest.mark.parametrize("duration", [0, -1, float("nan"), True])
def test_plan_context_rejects_invalid_measured_audio_duration(prepared_review, duration):
    from manimind.artifact_store import load_plan_context

    plan = prepared_review
    path = Path(plan.runtime_layout.project_context_dir) / "timing_manifest.json"
    path.write_text(json.dumps({"segments": {"seg-1": {"duration_seconds": duration}}}), encoding="utf-8")
    with pytest.raises(ValueError, match="invalid_audio_duration"):
        load_plan_context(plan, "session-1")


def test_timing_uses_canonical_narration_instead_of_handoff_draft(tmp_path, monkeypatch):
    from types import SimpleNamespace
    import wave
    from manimind.stages.audio import synthesize_and_build_timing
    from production_fixtures import install_voice
    install_voice(monkeypatch)

    calls = []

    def synthesize(job):
        calls.append(job.script_text)
        from production_fixtures import write_voice
        return write_voice(job.output_path,'声音有结构。')

    monkeypatch.setattr("manimind.tts.build_tts_adapter", lambda *_: SimpleNamespace(synthesize=synthesize))
    plan = SimpleNamespace(project_id="demo", speech_policy={'math_language': 'en-US'}, runtime_layout=SimpleNamespace(
        output_dir=str(tmp_path / "output"), project_context_dir=str(tmp_path / "context"),
        session_context_root=str(tmp_path/'sessions')))
    timing = synthesize_and_build_timing(plan=plan, session_id="test", cfg=object(),
        storyboard_outline=[{"segment_id": "seg-1", "narration": "正式讲稿。", "estimated_seconds": 20}],
        handoff_notes={"seg-1": {"narration_text": "旧草稿。"}})
    assert calls == ["正式讲稿。"]
    assert timing["segments"]["seg-1"]["duration_seconds"] == 1.25


def test_storyboard_task_remains_pending_when_pocket_tts_fails(tmp_path, monkeypatch):
    from types import SimpleNamespace

    source = tmp_path / "source.md"
    source.write_text("source", encoding="utf-8")
    plan = _build_demo_plan(tmp_path, source)
    _install_executor_stubs(monkeypatch)
    monkeypatch.setenv("MANIMIND_TTS_PROVIDER", "pocket_tts")

    def fail(_job):
        raise RuntimeError("local speech failed")

    monkeypatch.setattr("manimind.tts.build_tts_adapter", lambda *_: SimpleNamespace(synthesize=fail))
    with pytest.raises(RuntimeError, match="stage_failed:plan"):
        run_to_review(plan=plan, session_id="test", source_manifest="test.json")
    storyboard_task = next(task for task in plan.execution_tasks if task.id == "plan.storyboard")
    assert storyboard_task.status.value == "pending"


def test_subtitles_use_actual_milliseconds_and_keep_silent_segments(tmp_path: Path) -> None:
    from manimind.post_produce import _write_subtitle_file

    path = _write_subtitle_file(
        output_dir=tmp_path,
        outline=[{"segment_id": "silent", "narration": "", "estimated_seconds": 20},
                 {"segment_id": "proof", "narration": "先取 3.14。再看变化！", "estimated_seconds": 20}],
        segment_durations={"silent": 1.25, "proof": 2.5},
    )
    text = Path(path).read_text(encoding="utf-8")
    assert "00:00:01,250 -->" in text
    assert "00:00:03,750" in text
    assert "3.14。" in text
    assert "再看变化！" in text
    assert "00:00:20" not in text


@pytest.mark.parametrize("duration", [float("nan"), float("inf"), 0, -1, True])
def test_subtitles_reject_invalid_measured_duration(tmp_path: Path, duration: float) -> None:
    from manimind.post_produce import _write_subtitle_file

    with pytest.raises(RuntimeError, match="subtitle_duration_missing"):
        _write_subtitle_file(output_dir=tmp_path,
                             outline=[{"segment_id": "seg", "narration": "proof"}],
                             segment_durations={"seg": duration})


@pytest.mark.parametrize('judgement',[None, [{'shot_id':'any','system':{'status':'block'}}]])
def test_swiss_model_opinions_are_not_a_delivery_requirement(prepared_review,judgement):
    from manimind.review_workflow import require_current_review_draft
    plan=prepared_review
    events=Path(plan.runtime_layout.session_context_root)/'session-1'/'events.jsonl'
    records=[json.loads(line) for line in events.read_text(encoding='utf-8').splitlines()]
    for record in records:
        if record.get('event')=='review.draft':
            if judgement is not None:
                record['payload']['swiss_shot_checks'] = judgement
    events.write_text('\n'.join(json.dumps(record) for record in records),encoding='utf-8')
    assert require_current_review_draft(plan,'session-1')['review_kind'] == 'technical_delivery_check'


def test_cached_ai_failure_cannot_veto_user_delivery(prepared_review) -> None:
    plan = prepared_review
    events = Path(plan.runtime_layout.session_context_root) / "session-1" / "events.jsonl"
    records = [json.loads(line) for line in events.read_text(encoding="utf-8").splitlines()]
    for record in records:
        if record.get("event") == "review.draft":
            record['payload']['llm_generation'] = {'error':'model unavailable'}
    events.write_text("\n".join(json.dumps(record) for record in records), encoding="utf-8")
    apply_human_review_decision(plan, 'session-1', decision='approve')


def test_stale_model_return_recommendation_cannot_veto_user(prepared_review):
    plan = prepared_review
    events = Path(plan.runtime_layout.session_context_root) / "session-1" / "events.jsonl"
    records = [json.loads(line) for line in events.read_text(encoding="utf-8").splitlines()]
    for record in records:
        if record.get("event") == "review.draft":
            assert all(check['status'] == 'ok' for check in record['payload']['evidence_checks'])
            record['payload']['return_recommendation_if_needed'] = {'should_return':True}
            record['payload']['overall_quality'] = 'fail'
    events.write_text('\n'.join(json.dumps(record) for record in records), encoding='utf-8')
    apply_human_review_decision(plan, 'session-1', decision='approve')


def test_final_delivery_never_calls_a_picture_or_summary_judge(prepared_review, monkeypatch):
    from manimind.stages.review import run_review_stage
    from manimind.context_assembly import PromptSectionCache
    from manimind.review_workflow import require_current_review_draft
    from manimind.models import TaskStatus
    def fail(**kwargs):
        pytest.fail('final delivery must not call a model judge')
    monkeypatch.setattr(role_executor,'call_json_role',fail)
    run_review_stage(plan=prepared_review,session_id='session-1',cfg=None,
                     prompt_cache=PromptSectionCache(),call_role=fail)
    draft=require_current_review_draft(prepared_review,'session-1')
    assert draft['review_kind']=='technical_delivery_check'
    assert 'overall_quality' not in draft and 'swiss_shot_checks' not in draft
    assert next(t.status for t in prepared_review.execution_tasks if t.id=='review.outputs')==TaskStatus.IN_PROGRESS


def test_technical_check_cannot_publish_a_draft_after_inputs_change(prepared_review, monkeypatch):
    from manimind.stages.review import run_review_stage
    from manimind import artifact_store
    real=artifact_store.review_input_bindings
    calls=[]
    def changed(*args):
        binding=real(*args)
        calls.append(True)
        return binding if len(calls)==1 else {**binding,'changed':'during-check'}
    monkeypatch.setattr(artifact_store,'review_input_bindings',changed)
    events=Path(prepared_review.runtime_layout.session_context_root)/'session-1/events.jsonl'
    before=events.read_bytes()
    with pytest.raises(ValueError,match='inputs_changed_during_review'):
        run_review_stage(plan=prepared_review,session_id='session-1',cfg=None,prompt_cache=None)
    assert events.read_bytes()==before
