"""失败分类与异常归因。"""

from __future__ import annotations

from typing import Any

from .models import FailureCategory


FAILURE_LABELS = {
    'request_limit':'请求容量或次数限制', 'request_budget':'费用限制',
    'request_auth':'服务认证失败', 'request_unknown':'请求结果未确认',
    'output_truncated':'模型回答被截断', 'rate_limited':'服务限流',
    'input_missing':'输入文件缺失', 'pdf_extract_failed':'PDF 提取失败',
    'llm_json_invalid':'模型响应格式错误', 'schema_validation_failed':'数据契约校验失败',
    'worker_output_invalid':'制作产物无效', 'html_render_failed':'HTML 渲染失败',
    'manim_latex_error':'Manim 公式编译失败', 'manim_syntax_error':'Manim 代码错误',
    'ffmpeg_merge_failed':'视频合成失败', 'audio_video_duration_mismatch':'音画时长不匹配',
    'review_not_completed':'审核未完成', 'missing_required_outputs':'必要产物缺失',
    'tts_synthesis_failed':'语音合成失败', 'timeout':'执行超时', 'unknown':'未归类异常',
}


def failure_scope(error: BaseException) -> str:
    """Choose the smallest proven stop scope; unknown shared failures stop the project."""
    chain, seen, current = [], set(), error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        chain.append(current)
        current = current.__cause__ or current.__context__
    text = ' '.join(str(item).lower() for item in chain)
    if (any(isinstance(item, KeyboardInterrupt) for item in chain) or any(code in text for code in (
            'execution_stop_requested', 'work_inputs_changed', 'inputs_changed_during_request',
            'execution_policy_changed', 'production_work_not_running', 'unplanned_task',
            'model_route_changed', 'project_budget_exceeded', 'invalid_shot_budget', 'invalid_execution_'))):
        return 'project'
    if any(getattr(item, 'metadata', {}).get('failure_scope') == 'shot' for item in chain):
        return 'shot'
    if any(code in text for code in ('http_401', 'http_403', 'http_429', 'codex_cli_model_at_capacity',
                                    'budget_requires_price_and_resource_bound', 'budget_currency_mismatch')):
        return 'route'
    if any(getattr(item, 'metadata', {}).get('status') in {'sent', 'unknown'}
           and getattr(item, 'metadata', {}).get('attempt_id') is not None for item in chain):
        return 'shot'
    if any(type(item).__name__ == 'CandidateRejected' for item in chain) or any(code in text for code in (
            'shot_budget_', 'shot_no_progress_limit', 'operation_send_limit', 'request_resource_limit',
            'request_result_unknown', 'tool_result_unknown', 'schema_validation_failed',
            'worker_output_invalid', 'agent_content_repair_limit', 'agent_submission_required')):
        return 'shot'
    return 'project'


def failure_feedback(error: Exception) -> dict[str, Any]:
    """Keep the actual exception chain available to the repairing role."""
    import traceback
    from .execution_control import redact_log
    feedback = {'error_type': type(error).__name__, 'message': redact_log(str(error)),
                'traceback': redact_log(''.join(traceback.format_exception(error)))}
    def redact_value(value):
        if isinstance(value,str):return redact_log(value)
        if isinstance(value,dict):return {redact_log(str(key)):redact_value(item) for key,item in value.items()}
        if isinstance(value,list):return [redact_value(item) for item in value]
        return value
    tool_results, quality_diagnostics, cause_types, seen, current = [], [], [], set(), error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if type(current).__name__ not in cause_types:cause_types.append(type(current).__name__)
        diagnostic=getattr(current,'quality_diagnostic',None)
        if isinstance(diagnostic,dict):
            diagnostic=redact_value(diagnostic)
            if diagnostic not in quality_diagnostics:quality_diagnostics.append(diagnostic)
        result = {}
        for key in ('cmd','returncode','stdout','stderr','output'):
            value = getattr(current,key,None)
            if value is not None:
                if isinstance(value,bytes):value = value.decode('utf-8',errors='replace')
                result[key] = redact_log(str(value))
        if result:tool_results.append(result)
        metadata=getattr(current,'metadata',{})
        saved = metadata.get('failure_feedback',{}) if isinstance(metadata,dict) else {}
        if isinstance(saved,dict):
            for diagnostic in redact_value(saved.get('quality_diagnostics',[])):
                if isinstance(diagnostic,dict) and diagnostic not in quality_diagnostics:quality_diagnostics.append(diagnostic)
            tool_results.extend(redact_value(saved.get('tool_results',[])))
        current = current.__cause__ or current.__context__
    if tool_results:feedback['tool_results'] = tool_results
    if quality_diagnostics:feedback['quality_diagnostics'] = quality_diagnostics
    feedback['cause_types']=cause_types
    return feedback


def worker_failure_category(feedback: dict, tool_name: str) -> str:
    """Separate known execution failures from candidate defects before any summary is shortened."""
    if feedback.get('category'):return feedback['category']
    if feedback.get('message','').startswith(('candidate_source_changed_or_missing','candidate_base_revision_changed',
                                            'source_edit_requires_its_own_tool_batch')):
        return 'source_conflict'
    if tool_name in {'read_evidence','inspect_detail'} or (tool_name=='read_frame' and feedback.get('message','').startswith(
            ('frame_not_registered','frame_index_not_registered','frame_reference_conflict'))):
        return 'evidence_access'
    diagnostics=feedback.get('quality_diagnostics',[])
    stages={feedback.get('stage'),*[row.get('stage') for row in diagnostics]}
    if tool_name in {'write_source','patch_source','check_source'} or 'source_check' in stages:return 'source_repair'
    detail=' '.join([feedback.get('message',''),*[str(row.get('stderr_tail',''))+' '+str(row.get('issues','')) for row in diagnostics],
                     *[str(row.get('stderr',''))+' '+str(row.get('stdout','')) for row in feedback.get('tool_results',[])]]).lower()
    source_types={'SyntaxError','NameError','TypeError','AttributeError','AssertionError','IndexError','KeyError'}
    if (source_types.intersection(feedback.get('cause_types',[])) or any(token in detail for token in (
            'syntaxerror:','nameerror:','typeerror:','attributeerror:','assertionerror:','indexerror:','keyerror:',
            'cannot read properties of undefined','cannot read properties of null',
            'cannot set properties of undefined','cannot set properties of null',
            'latex error','undefined control sequence','pageerror:','console:','error initializing filter'))):
        return 'source_repair'
    if stages.intersection({'preflight','visual_quality'}):return 'media_quality'
    if (stages.intersection({'browser_load','browser_launch','fonts','frame_export','encoding'})
            or set(feedback.get('cause_types',[])).intersection({'OSError','PermissionError','FileNotFoundError','BrokenPipeError','TimeoutExpired','MemoryError'})
            or any(token in detail for token in ('brokenpipeerror','no space left','out of memory','resource temporarily unavailable'))):
        return 'infrastructure'
    return 'source_repair' if 'manim_render' in stages else 'protocol'


def classify_failure(reason: str | Exception | None) -> FailureCategory:
    if reason is None:
        return FailureCategory.UNKNOWN
    if isinstance(reason,FileNotFoundError):
        return FailureCategory.INPUT_MISSING
    if isinstance(reason, Exception):
        text = f"{type(reason).__name__}:{reason}"
    else:
        text = str(reason)
    lowered = text.lower()
    code=str(reason).lower().split(':',1)[0]
    if code in {'valueerror','runtimeerror'} and ':' in str(reason):
        code=str(reason).lower().split(':',2)[1]
    if code in {'swiss_segment_coverage_mismatch','swiss_measured_duration_required',
                'swiss_shot_plan_required','swiss_shot_id_invalid','swiss_shot_timing_invalid',
                'swiss_shot_duration_outside_15_45','swiss_chart_selection_required',
                'swiss_composition_required','swiss_shot_missing','swiss_cue_quote_not_in_narration',
                'swiss_shot_coverage_incomplete'}:
        return FailureCategory.SCHEMA_VALIDATION_FAILED

    if 'budget' in lowered:
        return FailureCategory.REQUEST_BUDGET
    if any(value in lowered for value in ('resource_limit', 'send_limit', 'shot_no_progress_limit', 'http_413', 'context_length',
                                         'context length','too many tokens','request too large')):
        return FailureCategory.REQUEST_LIMIT
    if 'http_401' in lowered or 'http_403' in lowered:
        return FailureCategory.REQUEST_AUTH
    if 'http_429' in lowered or 'codex_cli_model_at_capacity' in lowered:
        return FailureCategory.RATE_LIMITED
    if 'output_truncated' in lowered:
        return FailureCategory.OUTPUT_TRUNCATED
    if any(value in lowered for value in ('request_result_unknown', 'tool_result_unknown',
                                         'unknown_or_in_flight', 'unknown_in_prior_scope',
                                         'connection_reset', 'incomplete_read')):
        return FailureCategory.REQUEST_UNKNOWN
    if 'timeout' in lowered:
        return FailureCategory.TIMEOUT

    if "missing_required_outputs" in lowered:
        return FailureCategory.MISSING_REQUIRED_OUTPUTS
    if "review_not_completed" in lowered:
        return FailureCategory.REVIEW_NOT_COMPLETED
    if any(value in lowered for value in ('model_output_not_json_object','empty_output_text','empty_model_output')):
        return FailureCategory.LLM_JSON_INVALID
    if any(part in lowered for part in ('schema_validation_failed','humanizer_annotation','humanizer_review_',
                                       'coordinator_segment_coverage','review_protocol:',
                                       'shot_math_spec_invalid','shot_visual_elements_invalid')):
        return FailureCategory.SCHEMA_VALIDATION_FAILED
    if any(value in lowered for value in ('html_render_failed','html_render_or_visual_quality_failed',
                                          'visual_quality_failed','too_much_screen_text','too_many_small_labels')):
        return FailureCategory.HTML_RENDER_FAILED
    if "manim_render_failed" in lowered and "latex_error" in lowered:
        return FailureCategory.MANIM_LATEX_ERROR
    if "manim_render_failed" in lowered and "syntax_error" in lowered:
        return FailureCategory.MANIM_SYNTAX_ERROR
    if "ffmpeg_merge_failed" in lowered or "ffmpeg_audio_mux_failed" in lowered:
        return FailureCategory.FFMPEG_MERGE_FAILED
    if any(code in lowered for code in ('shot_duration_mismatch', 'segment_timing_mismatch', 'manim_duration_mismatch')):
        return FailureCategory.AUDIO_VIDEO_DURATION_MISMATCH
    if "tts" in lowered and any(code in lowered for code in ('failed','complete_narration_unsupported')):
        return FailureCategory.TTS_SYNTHESIS_FAILED
    if "timeout" in lowered:
        return FailureCategory.TIMEOUT
    if "input" in lowered and ("missing" in lowered or "not_found" in lowered):
        return FailureCategory.INPUT_MISSING
    if code in {'agent_content_repair_limit','agent_source_conflict_limit','agent_evidence_access_limit','agent_submission_required'}:
        return FailureCategory.WORKER_OUTPUT_INVALID
    return FailureCategory.UNKNOWN


def failure_summary(reason: str | BaseException) -> dict[str, Any]:
    """Actionable bounded UI details; full traceback and source stay in logs."""
    from .execution_control import redact_log
    category=classify_failure(reason if isinstance(reason,Exception) else str(reason))
    chain, context, seen, current = [], {}, set(), reason
    saved = {}
    while isinstance(current,BaseException) and id(current) not in seen:
        seen.add(id(current))
        chain.append({'type':type(current).__name__,'message':redact_log(str(current))})
        if isinstance(getattr(current,'failure_context',None),dict):context.update(current.failure_context)
        metadata=getattr(current,'metadata',{})
        if isinstance(metadata,dict) and isinstance(metadata.get('failure_feedback'),dict):
            saved=metadata['failure_feedback']
        current=current.__cause__ or current.__context__
    detail=redact_log(str(saved.get('message') or (chain[-1]['message'] if chain else str(reason))))
    text=' '.join([str(reason),detail,*(row['message'] for row in chain)]).lower()
    if category==FailureCategory.UNKNOWN:category=classify_failure(text)
    messages={
        FailureCategory.REQUEST_LIMIT:'当前任务达到请求或输入容量上限；保留已返回结果，等待修复后复用。',
        FailureCategory.REQUEST_BUDGET:'达到项目费用限制，已停止新增请求。',
        FailureCategory.REQUEST_AUTH:'模型认证未通过，请核对当前路由的认证配置。',
        FailureCategory.REQUEST_UNKNOWN:'上次请求或工具结果未确认，已停止自动重发。请核对原记录；付费请求可通过请求对账明确处置。',
        FailureCategory.OUTPUT_TRUNCATED:'模型服务未返回完整回答，已保存结果与用量；可继续重新请求。',
        FailureCategory.SCHEMA_VALIDATION_FAILED:'模型输出仍未满足数据契约；候选与修复记录已保存。',
        FailureCategory.LLM_JSON_INVALID:'模型输出仍无法解析；原始响应与修复记录已保存。',
        FailureCategory.RATE_LIMITED:'模型服务限流，当前结果和请求次数已保留。',
        FailureCategory.TIMEOUT:'请求超时，结果尚未确认，已停止自动重发。',
        FailureCategory.INPUT_MISSING:'输入文件不存在，请检查路径后重新提交操作。',
        FailureCategory.AUDIO_VIDEO_DURATION_MISMATCH:'当前镜头时长与锁定录音不匹配，录音和其他镜头保留。',
        FailureCategory.TTS_SYNTHESIS_FAILED:'本地配音遇到运行故障，已保留合格块与返修位置。',
    }
    stopped=isinstance(reason,KeyboardInterrupt) or 'stop_requested' in text or 'execution_stop' in text
    message='已停止本轮执行，合格缓存和检查点已保留。' if stopped else messages.get(category,'这一部分未完成，已保存诊断和可复用结果。')
    if 'codex_cli_model_at_capacity' in text:
        message='所选模型暂时满载，已有产物和请求记录保留；稍后输入“继续”可重试。'
    local_timeout=(category==FailureCategory.TIMEOUT and 'codex_cli_timeout' not in text
                   and any(row['type']=='TimeoutExpired' for row in chain))
    if local_timeout:message='本地工具执行超时，候选与已有产物保留，由执行 Agent 核对工具诊断并恢复。'
    if 'interrupted_run' in text:
        message='上次执行已中断；输入继续可恢复，未确认的付费请求不会自动重发。'
    if 'tool_result_unknown' in text:
        message='工具执行结果未确认，已停止自动重复执行。请核对原回执和产物；明确需要重做时退回该镜头。'
    if 'work_inputs_changed' in text or 'inputs_changed_during_request' in text:
        message='本轮代码、输入或配置发生变化，已停止执行；请等待修改完成后重新打开终端继续。已有批准与已返回响应保留。'
    if 'tts_complete_narration_unsupported' in text:
        message='当前配音后端不支持整稿连续配音，已停止；不会拆句合成、拼接旧候选或自动切换服务。'
    if 'complete_audio_alignment_required' in text:
        message='完整音轨已保存，但后端缺少实测时间戳，已停在对齐前；不会按字数估时或重新逐段配音。'
    if 'timeline_segment_coverage_mismatch' in text or 'timeline_master_coverage_incomplete' in text:
        message='时间映射尚未覆盖完整讲稿和录音，请先输入“重新对齐”或补入实测时间，再继续制作分镜；已有录音和试听批准保留。'
        missing=getattr(reason,'audio_diagnostic',{}).get('missing_segments',[])
        if missing:
            message+=' 缺失段落：'+'、'.join(row['title'] for row in missing)+'。重复“继续”不会补齐时间。'
    if 'timeline_confirmation_required' in text or 'caption_measured_timing_required' in text:
        message='字幕缺少已确认的句级时间或可核验的ASR词边界。请补入实测时间（终端“更新时间 <JSON路径>”）；已有画面、录音和试听批准保留，重复“继续”不会补齐缺口。'
        diagnostic=getattr(reason,'audio_diagnostic',{})
        if diagnostic.get('segment_id'):
            message+=' 段落：'+diagnostic['segment_id']+'；待核对原文：'+diagnostic.get('unresolved_text','')+'。'
    if 'shot_audio_text_correspondence_required' in text:
        message='正文与所选音频缺少对应证据，已停止分镜和后续制作。请先核对疑点录音：识别不准可补入已确认的实测句级时间；实际漏读须明确退回整稿录音。整体试听批准不替代对齐，继续不会自动重录。'
    if 'swiss_' in text and category==FailureCategory.SCHEMA_VALIDATION_FAILED:
        message='HTML分镜计划校验未通过，已停止后续制作。具体错误列出镜头编号、缺失或多余项、期望值与实际值；已有讲稿、录音和返回候选保留，修复流程后复用。'
    if 'visual_quality_failed' in text or 'too_much_screen_text' in text:
        message='镜头画面质量检查未通过，已停止本批制作。具体错误列出镜头、时间和实测值/上限，完整报告保留逐行OCR文字与阅读量；继续修正当前镜头，保留其他合格镜头、讲稿和录音。'
    if 'visual_unit_review_blocked' in text or 'swiss_image_review_blocked' in text:
        message='这是历史独立画面审核记录；现行流程不以该记录否决制作。技术检查及用户明确的返修仍保留。'
        for unit in getattr(reason,'quality_diagnostic',{}).get('blocked_units',[])[:2]:
            evidence=unit.get('check',{}).get('evidence','')
            message+=' '+unit['unit_id']+'：'+str(evidence)[:240]
    if 'visual_unit_repair_exhausted' in text:
        message='这是历史自动画面返修耗尽记录；由执行流程退役旧标记，不要求人类监工或恢复独立 AI 画面关卡。'
    if 'agent_source_conflict_limit' in text or 'candidate_source_changed_or_missing' in text:
        message='制作 Agent 连续使用了过期的候选源码哈希，当前候选和已完成镜头保留。修复后的工具会返回当前哈希并要求逐次修改；输入“继续”恢复未完成镜头，无需手动改源码。'
    if 'tts_formula_reading_required' in text:
        message='公式尚缺明确口播，已在配音前停止；请核对诊断中的公式读法，不让通用数字规范化猜测。'
    if 'spoken_reading_' in text:
        message='数学口播转换未通过当前语言策略的校验或独立审核，已停在配音前，原稿保留。'
    if 'complete_audio_actual_transcript_required' in text:
        message='尚未配置完整音轨的实际转写命令，已停止；TTS返回的文字时间戳不能替代对声音的转写检查。'
    if 'local_speech_setup_required' in text:
        message='本地语音环境尚未准备好，请核对下方缺失项。'
    if any(code in text for code in ('visual_quality_failed','too_much_screen_text','too_many_small_labels')):
        message='镜头画面质量检查未通过。下面列出失败位置、实测值和阈值，完整报告保留具体画面与文字。'
    feedback=failure_feedback(reason) if isinstance(reason,Exception) else {}
    checks, reports, issue_count = [], [], 0
    for diagnostic in feedback.get('quality_diagnostics',[]):
        count=diagnostic.get('issue_count')
        issue_count+=count if type(count) is int and count>=0 else len(diagnostic.get('issues',[]))
        for key in ('report_path','video_path'):
            path=diagnostic.get(key)
            if path and path not in reports:reports.append(path)
        for issue in diagnostic.get('issues',[]):
            if isinstance(issue,dict) and issue not in checks:checks.append(issue)
    for key in ('agent_work_dir','log_path','response_path','prepared_request_path'):
        path=getattr(reason,'metadata',{}).get(key) if isinstance(getattr(reason,'metadata',None),dict) else None
        if path and path not in reports:reports.append(redact_log(str(path)))
    if checks:detail=f'画面检测共 {issue_count} 处问题；以下列出 {min(len(checks),6)} 处，各项实测值与要求见下表。'
    next_step = ('核对原工具回执和产物，明确需要重做时仅退回该镜头。' if 'tool_result_unknown' in text else
        '由执行 Agent 检查本地工具日志、资源占用和超时设置，恢复当前步骤。' if local_timeout else
        '核对文件是否存在、路径和扩展名是否正确，再重新输入命令。' if category==FailureCategory.INPUT_MISSING else
        '核对供应商记录并执行请求对账；确认结果前不要重复发送。'
        if category in {FailureCategory.REQUEST_UNKNOWN,FailureCategory.TIMEOUT} else
        '核对当前模型路由和认证配置后继续。' if category==FailureCategory.REQUEST_AUTH else
        '运行 scripts/setup-local-speech.ps1 准备语音环境，检查权重和参考音频后继续。' if 'local_speech_setup_required' in text else
        '等待相关代码修改完成后重新预检；保留现有账本、响应和已批准产物。' if 'work_inputs_changed' in text else
        '制作 Agent 按下表定位并修正当前镜头；其他合格镜头和录音保留。' if checks else
        '制作 Agent 仅修正所列镜头的播放和等待时长，通过画面检查后再继续合成。'
        if category==FailureCategory.AUDIO_VIDEO_DURATION_MISMATCH else
        '由执行 Agent 根据已保存的异常链和工具证据修复当前步骤，无需人类手工修改镜头源码。')
    worker_repair=any(code in text for code in ('agent_content_repair_limit','agent_source_conflict_limit',
        'agent_evidence_access_limit','agent_submission_required','invalid_tool_arguments','invalid_tool_identity','empty_model_output'))
    infrastructure_limit='agent_infrastructure_repair_limit' in text
    planning_repair=any(code in text for code in ('shot_math_spec_invalid','shot_visual_elements_invalid'))
    human_required=(category in {FailureCategory.REQUEST_LIMIT,FailureCategory.REQUEST_BUDGET,FailureCategory.REQUEST_AUTH,
        FailureCategory.REQUEST_UNKNOWN,FailureCategory.TIMEOUT,FailureCategory.INPUT_MISSING} and not local_timeout)
    owner='harness' if infrastructure_limit or local_timeout else 'coordinator' if planning_repair else 'worker' if worker_repair else 'human' if human_required else 'harness'
    if infrastructure_limit:
        message='本地执行恢复达到本轮上限，候选与完整诊断保留；该问题归 Harness 工程恢复，不是内容取舍或人工验收。'
        next_step='由执行 Agent 处理原工具环境并恢复当前步骤，保留候选源码；无需人类手工修改镜头。'
        human_required=False
    elif worker_repair:
        message='制作 Agent 尚未完成当前候选的源码或工具协议修复，候选和定位证据已保存；无需人类手工改代码。'
        next_step='由原制作 Agent 根据当前源码 SHA 和具体诊断继续修复；人类仅在缺少内容输入或需取舍时决定。'
        human_required=False
    elif planning_repair:
        message='分镜 Agent 尚未完成数学构造或组件对应契约的修复，具体镜头、字段及候选已保存；无需人类填写内部结构。'
        next_step='由原分镜 Agent 根据镜头与字段诊断修复候选，保留讲稿、录音及已有批准。'
        human_required=False
    if ('shot_budget_' in text or 'shot_no_progress_limit' in text) and isinstance(reason, BaseException) and failure_scope(reason) == 'shot':
        message='当前镜头达到累计额度或无进展上限，已有候选、证据和请求账本保留。'
        next_step='检查该镜头的已解决约束和当前诊断；需要继续时明确调整镜头预算，换模型或重启不会重置额度。'
        owner, human_required = 'coordinator', True
    return {'category':category.value,'message':message,'error_type':type(reason).__name__,
            'failure_scope':failure_scope(reason) if isinstance(reason, BaseException) else 'project',
            'recovery_owner':owner,'human_action_required':human_required,
            'reason':redact_log(detail if len(detail)<=2200 else detail[:300]+'\n…\n'+detail[-1800:]),
            'context':{key:redact_log(str(value)) if isinstance(value,str) else value for key,value in context.items()},
            'causes':[{'type':row['type'],'message':row['message'][:1000]} for row in chain[-3:]],
            'checks':checks[:6], 'reports':reports,'next_step':next_step,
            'retry_mode':'inspect_tool_result' if 'tool_result_unknown' in text else
                'resume_after_fix' if local_timeout else
                'reconcile_request' if category in {FailureCategory.REQUEST_UNKNOWN,FailureCategory.TIMEOUT}
                else 'local_replay' if 'send_limit' in text else 'resume_after_fix'}
