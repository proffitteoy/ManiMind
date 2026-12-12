"""ManiMind CLI 入口。"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys

from .bootstrap import check_tools, ensure_workspace, sanitize_identifier
from .artifact_store import has_output_key
from .context_assembly import (
    PromptSectionCache,
    build_context_packet,
    build_default_prompt_sections,
)
from .production_control import advance as run_to_review
from .models import (
    EventType,
    PipelineStage,
    TaskStatus,
)
from .post_produce import finalize_delivery
from .review_workflow import apply_human_review_decision
from .stage_orchestrator import rerun as rerun_stage
from .trace_store import query_traces
from .runtime_store import (
    load_execution_task_snapshot,
    persist_agent_message,
    persist_context_packet,
    persist_plan_snapshot,
    persist_task_update,
)
from .task_board import update_execution_task_status
from .workflow import load_project_plan as _build_plan_model_from_manifest

DEFAULT_SESSION_ID = "manual-session"


def console_mode(*, plain=False, panel=False, stdin=None, stdout=None, environ=None):
    """No terminal control sequences in pipes, dumb terminals or NO_COLOR mode."""
    stdin = sys.stdin if stdin is None else stdin
    stdout = sys.stdout if stdout is None else stdout
    environ = os.environ if environ is None else environ
    if (plain or 'NO_COLOR' in environ or environ.get('TERM') == 'dumb'
            or not getattr(stdin, 'isatty', lambda:False)()
            or not getattr(stdout, 'isatty', lambda:False)()):
        return 'plain'
    return 'panel'


def build_plan_from_manifest(manifest_path: Path) -> dict:
    return _build_plan_model_from_manifest(manifest_path).to_dict()


def _configure_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="ManiMind 项目工具")
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser("bootstrap", help="创建并校验工作区目录")
    subparsers.add_parser("doctor", help="检查工具链可用性")
    metrics_parser = subparsers.add_parser('traffic-report', help='只读导出分层请求、工具与耗时基线')
    metrics_parser.add_argument('project_dir', type=Path)
    metrics_parser.add_argument('--session-dir', type=Path, action='append', default=[])
    metrics_parser.add_argument('--output', type=Path)
    admission_status = subparsers.add_parser('request-admission-status', help='只读查看应用级共享请求占额')
    admission_status.add_argument('--store', type=Path)
    admission_reset = subparsers.add_parser('request-admission-reset', help='记录已核实的路线恢复，解除认证或余额阻塞')
    admission_reset.add_argument('scope_id')
    admission_reset.add_argument('--store', type=Path)
    admission_reset.add_argument('--evidence', required=True)

    command_parser=subparsers.add_parser('production-command',help='向当前制作 Graph 提交命令')
    command_parser.add_argument('manifest',type=Path)
    command_parser.add_argument('action',choices=['continue','approve','return','realign','update_timing','cancel','reconcile_request','use_script'])
    command_parser.add_argument('--checkpoint-id')
    command_parser.add_argument('--target-version')
    command_parser.add_argument('--payload',type=Path,help='命令参数JSON文件')
    command_parser.add_argument('--session-id',default=DEFAULT_SESSION_ID)
    migration_parser=subparsers.add_parser('migration-preview',help='只读预览旧项目迁移')
    migration_parser.add_argument('manifest',type=Path)

    realign_parser=subparsers.add_parser('production-realign',help='保留完整录音重新分析和对齐')
    realign_parser.add_argument('manifest',type=Path)
    realign_parser.add_argument('--session-id',default=DEFAULT_SESSION_ID)

    plan_parser = subparsers.add_parser("plan", help="从 JSON 清单构建项目计划")
    plan_parser.add_argument("manifest", type=Path)
    plan_parser.add_argument(
        "--session-id",
        type=str,
        default=DEFAULT_SESSION_ID,
        help="本次计划构建对应的会话标识",
    )

    context_parser = subparsers.add_parser(
        "context-pack",
        help="按角色与阶段装配上下文包",
    )
    context_parser.add_argument("manifest", type=Path)
    context_parser.add_argument("role_id", type=str)
    context_parser.add_argument("stage", type=str)
    context_parser.add_argument(
        "--session-id",
        type=str,
        default=DEFAULT_SESSION_ID,
        help="上下文装配对应的会话标识",
    )
    context_parser.add_argument(
        "--render-prompt-sections",
        action="store_true",
        help="额外输出提示词分段渲染结果",
    )
    context_parser.add_argument(
        "--allow-disallowed-stage",
        action="store_true",
        help="允许在角色未声明支持的阶段生成 context packet",
    )

    task_parser = subparsers.add_parser("task-update", help="按状态机规则推进执行任务")
    task_parser.add_argument("manifest", type=Path)
    task_parser.add_argument("task_id", type=str)
    task_parser.add_argument("status", type=str)
    task_parser.add_argument("actor_role", type=str)
    task_parser.add_argument(
        "--session-id",
        type=str,
        default=DEFAULT_SESSION_ID,
        help="任务更新对应的会话标识",
    )

    message_parser = subparsers.add_parser(
        "agent-message",
        help="写入 worker/reviewer 结构化消息事件",
    )
    message_parser.add_argument("manifest", type=Path)
    message_parser.add_argument("event_type", type=str)
    message_parser.add_argument("role_id", type=str)
    message_parser.add_argument("stage", type=str)
    message_parser.add_argument(
        "--task-id",
        type=str,
        default=None,
        help="可选：关联的执行任务 ID",
    )
    message_parser.add_argument(
        "--payload",
        type=str,
        default="{}",
        help="JSON 字符串，写入事件 payload",
    )
    message_parser.add_argument(
        "--session-id",
        type=str,
        default=DEFAULT_SESSION_ID,
        help="消息写入对应的会话标识",
    )

    run_parser = subparsers.add_parser(
        "run-to-review",
        help="执行当前获准工作并停在下一处人工检查点",
    )
    run_parser.add_argument("manifest", type=Path)
    for name, help_text in [('console','交互式制作终端'),('work-plan','离线工作清单'),('rework-plan','离线预览返工目标与影响'),('production-status','持久化制作状态'),('samples','生成当前分镜代表样片')]:
        control_parser = subparsers.add_parser(name,help=help_text)
        control_parser.add_argument('manifest', type=Path, metavar='项目清单.json')
        control_parser.add_argument('--session-id',default=DEFAULT_SESSION_ID)
        if name in {'work-plan', 'production-status'}:
            control_parser.add_argument('--summary', action='store_true', help='只看摘要，默认输出完整 JSON')
        if name=='console':
            control_parser.epilog = '示例：python -m manimind.main console configs/pipeline.example.json'
            modes = control_parser.add_mutually_exclusive_group()
            modes.add_argument('--panel', action='store_true', help='兼容参数：使用 Textual 工作台（交互终端默认）')
            modes.add_argument('--plain', action='store_true', help='纯文本交互与事件摘要，不重绘终端')
        if name=='work-plan':
            control_parser.add_argument('--all',action='store_true')
            control_parser.add_argument('--output',type=Path)
        if name=='rework-plan':
            control_parser.add_argument('--checkpoint',required=True,choices=['facts','narrative','script','audio','storyboard','batch','final'])
            control_parser.add_argument('--segment')
            control_parser.add_argument('--shot')
    timeline_parser = subparsers.add_parser('timeline-update',help='导入人工句子/关键词时间标记JSON')
    timeline_parser.add_argument('manifest',type=Path)
    timeline_parser.add_argument('segment_id')
    timeline_parser.add_argument('timeline_json',type=Path)
    timeline_parser.add_argument('--session-id',default=DEFAULT_SESSION_ID)
    run_parser.add_argument(
        "--session-id",
        type=str,
        default=DEFAULT_SESSION_ID,
        help="执行链路对应的会话标识",
    )

    rerun_parser = subparsers.add_parser(
        "rerun",
        help="续跑当前 Graph 已授权工作（可选指定镜头）",
    )
    preview_parser = subparsers.add_parser('review-video', help='AI审核通过后导出可播放视频，不记录人工批准')
    preview_parser.add_argument('manifest',type=Path)
    preview_parser.add_argument('--session-id',type=str,default=DEFAULT_SESSION_ID)
    rerun_parser.add_argument("manifest", type=Path)
    rerun_parser.add_argument("runner_name", type=str)
    rerun_parser.add_argument("--script-only", action="store_true",help="旧兼容参数；制作始终按 Graph 人工停点推进")
    rerun_parser.add_argument('--script-draft', type=str, default=None, help='仅plan：以未审JSON草稿继续；仍须数学审查、编辑与复核')
    rerun_parser.add_argument('--use-prepared-script', action='store_true', help='仅plan：核验现有正式稿并配音，不重写已认可的文字')
    rerun_parser.add_argument('--replan-visuals', action='store_true', help='仅plan：锁定已认可旁白，只重排视觉并复审')
    rerun_parser.add_argument('--shot',default=None,help='只返工指定HTML物理镜头，须同时指定--segment')
    rerun_parser.add_argument(
        "--segment",
        type=str,
        default=None,
        help="可选：仅重跑指定 segment（主要用于 dispatch）",
    )
    rerun_parser.add_argument(
        "--session-id",
        type=str,
        default=DEFAULT_SESSION_ID,
        help="重跑对应的会话标识",
    )

    trace_parser = subparsers.add_parser(
        "trace",
        help="查询会话级 LLM trace",
    )
    trace_parser.add_argument("manifest", type=Path)
    trace_parser.add_argument(
        "--session-id",
        type=str,
        default=DEFAULT_SESSION_ID,
        help="要查询的会话标识",
    )
    trace_parser.add_argument("--stage", type=str, default=None)
    trace_parser.add_argument("--role", type=str, default=None)
    trace_parser.add_argument("--failed-only", action="store_true")

    review_parser = subparsers.add_parser(
        "human-review",
        help="人工审核决定（approve 或 return）",
    )
    review_parser.add_argument("manifest", type=Path)
    review_parser.add_argument("decision", type=str, help="approve 或 return")
    review_parser.add_argument(
        "--session-id",
        type=str,
        default=DEFAULT_SESSION_ID,
        help="人工审核对应的会话标识",
    )
    review_parser.add_argument("--reason", type=str, default=None)
    review_parser.add_argument('--checkpoint',choices=['facts','narrative','script','audio','storyboard','batch','final'])
    review_parser.add_argument('--segment',default=None)
    review_parser.add_argument('--shot',default=None)
    review_parser.add_argument('--binding',default=None)
    review_parser.add_argument('--timing-only',action='store_true',help='退回音频时只修正时间标记，保留WAV')
    review_parser.add_argument('--listened',action='store_true',help='已完整试听并确认发音、句间连贯、音色一致与自然语调；仅批准音频时使用')
    review_parser.add_argument("--must-fix", type=str, default=None)
    review_parser.add_argument("--should-keep", type=str, default=None)
    review_parser.add_argument("--prompt-patch", type=str, default=None)
    review_parser.add_argument(
        "--target-roles",
        type=str,
        default="coordinator,reviewer,html_worker,manim_worker,svg_worker",
        help="逗号分隔目标角色，仅 return 时有效",
    )

    finalize_parser = subparsers.add_parser(
        "finalize",
        help="在审核通过后执行后处理并完成 package",
    )
    finalize_parser.add_argument("manifest", type=Path)
    finalize_parser.add_argument(
        "--session-id",
        type=str,
        default=DEFAULT_SESSION_ID,
        help="后处理对应的会话标识",
    )
    finalize_parser.add_argument(
        "--tts-provider",
        type=str,
        default=None,
        help="已退役，显式传值会拒绝；请在音频阶段前配置 MANIMIND_TTS_PROVIDER。原 TTS provider: powershell_sapi | command | f5_tts | remote_speech | elevenlabs | vibevoice | pocket_tts | noop",
    )

    role_exec_parser = subparsers.add_parser(
        "role-exec",
        help="预览角色提示词（需 --preview-only）；实际执行使用 production-command",
    )
    role_exec_parser.add_argument("manifest", type=Path)
    role_exec_parser.add_argument("role_id", type=str)
    role_exec_parser.add_argument("stage", type=str)
    role_exec_parser.add_argument(
        "--session-id",
        type=str,
        default=DEFAULT_SESSION_ID,
        help="执行对应的会话标识",
    )
    role_exec_parser.add_argument(
        "--segment",
        type=str,
        default=None,
        help="指定 segment ID（worker 角色需要）",
    )
    role_exec_parser.add_argument(
        "--preview-only",
        action="store_true",
        help="只输出完整 prompt，不调用 LLM",
    )

    return parser


def main() -> None:
    parser = _configure_parser()
    args = parser.parse_args()

    if args.command in {'request-admission-status','request-admission-reset'}:
        from . import request_admission
        path = args.store or request_admission.store_path()
        if args.command=='request-admission-reset':
            request_admission.clear_route_block(path,args.scope_id,evidence=args.evidence)
        print(json.dumps(request_admission.status(path),ensure_ascii=False,indent=2))
        return

    if args.command=='traffic-report':
        from .production_metrics import production_report
        result = production_report(args.project_dir,args.session_dir)
        if args.output:
            from .runtime_store import _write_json
            _write_json(args.output,result)
        print(json.dumps(result,ensure_ascii=False,indent=2))
        return

    if args.command in {'production-command','migration-preview','production-realign'}:
        from .production_control import command,status,migration_preview
        plan=_build_plan_model_from_manifest(args.manifest)
        if args.command=='migration-preview':result=migration_preview(plan)
        else:
            current=status(plan)
            payload=json.loads(args.payload.read_text(encoding='utf-8-sig')) if getattr(args,'payload',None) else {}
            result=command(plan,action='realign' if args.command=='production-realign' else args.action,session_id=args.session_id,
                source_manifest=str(args.manifest),
                checkpoint_id=args.checkpoint_id if getattr(args,'checkpoint_id',None) else current['checkpoint_id'],
                target_version=args.target_version if getattr(args,'target_version',None) else current['target_version'],**payload)
        print(json.dumps(result,ensure_ascii=False,indent=2));return

    if args.command in {'console','work-plan','rework-plan','production-status','samples','timeline-update'}:
        if not args.manifest.is_file():
            parser.exit(2, f'找不到项目清单 {args.manifest}。请检查路径，例如 configs/pipeline.example.json。\n')
        if args.command=='console':
            if console_mode(plain=args.plain, panel=args.panel) == 'plain':
                from .simple_console import run_console
                run_console(args.manifest,args.session_id)
                return
            import sys
            try:
                from .console import run_console
            except ModuleNotFoundError as exc:
                if exc.name != 'textual':
                    raise
                print('Textual 未安装，使用纯文本模式。更新标准安装即可启用工作台。', file=sys.stderr)
                from .simple_console import run_console
            run_console(args.manifest,args.session_id)
            return
        from .production_control import status, work_list, full_work_list, samples, save_timeline, rework_preview, sync_routes
        plan = _build_plan_model_from_manifest(args.manifest)
        if args.command != 'production-status':
            load_execution_task_snapshot(plan)
            sync_routes(plan)
        if args.command=='work-plan':
            result = full_work_list(plan) if args.all else work_list(plan, read_only=True)
            if args.output:
                from .runtime_store import _write_json
                _write_json(args.output,result)
        elif args.command=='rework-plan':
            result=rework_preview(plan,args.checkpoint,args.segment,args.shot)
        elif args.command=='samples':
            result = samples(plan,args.session_id,str(args.manifest))
        elif args.command=='timeline-update':
            payload = json.loads(args.timeline_json.read_text(encoding='utf-8-sig'))
            result = save_timeline(plan,args.segment_id,payload['sentences'],payload.get('bookmarks',[]),payload.get('confirmed',False))
        else:
            result = status(plan, summary=args.summary)
        if getattr(args, 'summary', False):
            from .progress_model import STAGES
            print(plan.title)
            if args.command == 'work-plan':
                for phase in result.get('phases', [result]):
                    print(f"{STAGES.get(phase['action'], phase['action'])} · {len(phase['allowed'])} 项任务")
                print(f"预计发送 {result['totals']['estimated_sends']} 次请求，仅供规划。")
            else:
                state = {'ready':'待开始', 'running':'执行中', 'blocked':'已暂停', 'waiting_for_human':'等待审阅',
                         'complete':'已完成', 'cancelled':'已停止'}.get(result['status'], result['status'])
                print(f"{state} · {STAGES.get(result['action'], result['action'])}")
                if result['blocking_requests']:
                    print(f"需要核对请求 {result['blocking_requests'][0]['attempt_id']}，避免重复发送。")
            print(f'打开工作台  python -m manimind.main console "{args.manifest}"')
            return
        print(json.dumps(result,ensure_ascii=False,indent=2))
        return

    if args.command == "bootstrap":
        print(json.dumps(ensure_workspace(), ensure_ascii=False, indent=2))
        return

    if args.command == "doctor":
        print(json.dumps(check_tools(), ensure_ascii=False, indent=2))
        return

    if args.command == "plan":
        plan = _build_plan_model_from_manifest(args.manifest)
        persisted = persist_plan_snapshot(
            plan=plan,
            session_id=args.session_id,
            source_manifest=str(args.manifest),
        )
        print(
            json.dumps(
                {
                    "plan": plan.to_dict(),
                    "persisted_paths": persisted,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return

    if args.command == "context-pack":
        plan = _build_plan_model_from_manifest(args.manifest)
        load_execution_task_snapshot(plan)
        stage = PipelineStage(args.stage)
        try:
            packet = build_context_packet(
                plan=plan,
                role_id=args.role_id,
                stage=stage,
                allow_disallowed_stage=args.allow_disallowed_stage,
                session_id=args.session_id,
            )
        except PermissionError as exc:
            raise SystemExit(str(exc)) from exc

        output: dict[str, object] = {"context_packet": packet}
        prompt_sections: list[str] | None = None
        if args.render_prompt_sections:
            cache = PromptSectionCache()
            prompt_sections = cache.resolve(build_default_prompt_sections(packet))
            output["prompt_sections"] = prompt_sections
        output["persisted_paths"] = persist_context_packet(
            plan=plan,
            session_id=args.session_id,
            packet=packet,
            prompt_sections=prompt_sections,
        )
        print(json.dumps(output, ensure_ascii=False, indent=2))
        return

    if args.command == "task-update":
        plan = _build_plan_model_from_manifest(args.manifest)
        load_execution_task_snapshot(plan)
        result = update_execution_task_status(
            plan=plan,
            task_id=args.task_id,
            new_status=TaskStatus(args.status),
            actor_role=args.actor_role,
            output_checker=lambda key: has_output_key(plan, args.session_id, key),
        )
        mutation = {
            "success": result.success,
            "task_id": result.task_id,
            "from_status": result.from_status,
            "to_status": result.to_status,
            "reason": result.reason,
            "verification_nudge_needed": result.verification_nudge_needed,
        }
        persisted = persist_task_update(
            plan=plan,
            session_id=args.session_id,
            mutation=mutation,
        )
        print(
            json.dumps(
                {
                    "mutation": mutation,
                    "execution_tasks": [task.to_dict() for task in plan.execution_tasks],
                    "persisted_paths": persisted,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return

    if args.command == "agent-message":
        plan = _build_plan_model_from_manifest(args.manifest)
        load_execution_task_snapshot(plan)
        try:
            event_type = EventType(args.event_type)
        except ValueError as exc:
            raise SystemExit(f"unsupported_event_type: {args.event_type}") from exc
        try:
            stage = PipelineStage(args.stage)
        except ValueError as exc:
            raise SystemExit(f"unsupported_stage: {args.stage}") from exc
        try:
            payload = json.loads(args.payload)
        except json.JSONDecodeError as exc:
            raise SystemExit(f"invalid_payload_json: {exc}") from exc
        if not isinstance(payload, dict):
            raise SystemExit("invalid_payload_json: payload must be JSON object")
        persist_agent_message(
            plan=plan,
            session_id=args.session_id,
            event_type=event_type,
            role_id=args.role_id,
            stage=stage,
            payload=payload,
            task_id=args.task_id,
        )
        safe_session_id = sanitize_identifier(args.session_id)
        print(
            json.dumps(
                {
                    "event_type": event_type.value,
                    "role_id": args.role_id,
                    "stage": stage.value,
                    "task_id": args.task_id,
                    "payload": payload,
                    "persisted_paths": {
                        "project_events": str(
                            Path(plan.runtime_layout.project_context_dir) / "events.jsonl"
                        ),
                        "session_events": str(
                            Path(plan.runtime_layout.session_context_root)
                            / safe_session_id
                            / "events.jsonl"
                        ),
                    },
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return

    if args.command == "run-to-review":
        plan = _build_plan_model_from_manifest(args.manifest)
        result = run_to_review(
            plan=plan,
            session_id=args.session_id,
            source_manifest=str(args.manifest),
        )
        print(
            json.dumps(
                {
                    "result": result,
                    "execution_tasks": result["task_results"],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return

    if args.command == "rerun":
        plan = _build_plan_model_from_manifest(args.manifest)
        try:
            result = rerun_stage(
                plan=plan,
                session_id=args.session_id,
                source_manifest=str(args.manifest),
                runner_name=args.runner_name,
                script_only=args.script_only,
                script_draft=args.script_draft,
                use_prepared_script=args.use_prepared_script,
                replan_visuals=args.replan_visuals,
                segment_id=args.segment,
                shot_id=args.shot,
            )
        except (ValueError, RuntimeError, PermissionError) as exc:
            raise SystemExit(str(exc)) from exc
        print(json.dumps({"result": result}, ensure_ascii=False, indent=2))
        return

    if args.command == "trace":
        plan = _build_plan_model_from_manifest(args.manifest)
        traces = query_traces(
            plan=plan,
            session_id=args.session_id,
            stage=args.stage,
            role=args.role,
            failed_only=args.failed_only,
        )
        print(
            json.dumps(
                {
                    "project_id": plan.project_id,
                    "session_id": args.session_id,
                    "total": len(traces),
                    "items": traces,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return

    if args.command == 'review-video':
        from .production_control import status,advance
        plan=_build_plan_model_from_manifest(args.manifest)
        current=status(plan)
        if current.get('checkpoint')=='final' and current['status']=='waiting_for_human':
            result=current['preview']
        elif current.get('action')=='final' and current['status'] in {'ready','blocked'}:
            result=advance(plan,args.session_id,str(args.manifest))['preview']
        else:raise SystemExit('final_review_not_ready')
        print(json.dumps(result,ensure_ascii=False,indent=2));return

    if args.command == "human-review":
        plan = _build_plan_model_from_manifest(args.manifest)
        from .production_control import ensure_control
        ensure_control(plan)
        load_execution_task_snapshot(plan)
        target_roles = [item.strip() for item in args.target_roles.split(",") if item.strip()]
        try:
            result = apply_human_review_decision(
                plan=plan,
                session_id=args.session_id,
                decision=args.decision,
                reason=args.reason,
                must_fix=args.must_fix,
                should_keep=args.should_keep,
                prompt_patch=args.prompt_patch,
                target_roles=target_roles or None,
                checkpoint=args.checkpoint,segment_id=args.segment,shot_id=args.shot,binding=args.binding,timing_only=args.timing_only,
                listening_checks=({key:True for key in ('pronunciation','sentence_flow','voice_consistency','prosody')} if args.listened else None),
            )
        except (ValueError, RuntimeError) as exc:
            raise SystemExit(str(exc)) from exc
        print(
            json.dumps(
                {
                    "result": result,
                    "current_stage": result["current_stage"],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return

    if args.command == "finalize":
        if args.tts_provider is not None:
            raise SystemExit("finalize_tts_provider_retired:交付复用锁定音轨；请在音频阶段前配置 MANIMIND_TTS_PROVIDER")
        plan = _build_plan_model_from_manifest(args.manifest)
        from .production_control import ensure_control, status
        ensure_control(plan)
        try:
            result = finalize_delivery(
                plan=plan,
                session_id=args.session_id,
                tts_provider=args.tts_provider,
            )
        except RuntimeError as exc:
            raise SystemExit(str(exc)) from exc
        print(
            json.dumps(
                {
                    "result": result,
                    "execution_tasks": status(plan)["task_results"],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return

    if args.command == "role-exec":
        if not args.preview_only:
            raise SystemExit("role-exec 仅支持 --preview-only；执行请使用 production-command，由 Graph 冻结工作后推进。")
        from .role_executor import RoleExecutor

        plan = _build_plan_model_from_manifest(args.manifest)
        load_execution_task_snapshot(plan)
        stage = PipelineStage(args.stage)
        payload: dict = {
            "project_id": plan.project_id,
            "title": plan.title,
            "segments": [seg.to_dict() for seg in plan.segments],
        }
        if args.segment:
            payload["segment_id"] = args.segment

        executor = RoleExecutor(args.role_id, cfg=None if not args.preview_only else "skip")

        if args.preview_only:
            bundle = executor.preview_prompt(
                plan=plan,
                session_id=args.session_id,
                stage=stage,
                payload=payload,
            )
            print(
                json.dumps(
                    {
                        "role_id": args.role_id,
                        "stage": args.stage,
                        "system_prompt": bundle.system_prompt,
                        "user_prompt": bundle.user_prompt,
                        "prompt_sections_count": len(bundle.prompt_sections),
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return



if __name__ == "__main__":
    main()
