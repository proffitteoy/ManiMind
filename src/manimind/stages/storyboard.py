"""构建并验证既有正文与完整录音的独立分镜。"""

from __future__ import annotations

import json

from ..artifact_store import read_project_output
from ..context_assembly import PromptSectionCache
from ..execution_control import digest
from ..models import PipelineStage


def build_storyboard(*, plan, session_id, cfg, script, previous, call_role) -> dict:
    from ..prompt_system import PromptRecipe, swiss_shot_plan_recipe, visual_reference_context
    from ..audio_timeline import validate_timeline, measured_audio_words
    from ..production_assets import shot_view, require_audio_text_correspondence, script_formula_catalog
    from ..swiss_production import validate_shot_plan,shot_plan_contract
    from ..visual_preparation import reference
    from ..streaming_audio import require_candidate, ready_candidates
    from ..contract_store import validate_math_spec, validate_visual_elements
    candidate_context = (plan.production_context or {}).get('stream_candidate')
    if candidate_context:
        require_candidate(plan)
    records = ready_candidates(plan)
    locked = [shot for record in records for shot in record['board']['shots']]
    # Full-storyboard planning requires measured paragraph ranges, but does not
    # require confirmed sentence subtitles or repeat the listening approval.
    words=measured_audio_words(plan)
    timeline = validate_timeline(plan,script,require_confirmed=False,allow_partial=bool(words))
    text=script.get('full_narration') or ''.join(r['narration'] for r in script['script_outline'])
    formulas=script_formula_catalog(plan,script)
    from ..audio_timeline import measured_markers, measured_audio_words
    markers=sorted(measured_markers(plan,script,stream_records=records))
    require_audio_text_correspondence(plan,script,[{'shot_id':'complete_narration','start_sample':0,
        'end_sample':markers[-1],'text_spans':[{'start_char':0,'end_char':len(text)}]}],
        timeline=timeline,words=words,stream_records=records)
    recipe=PromptRecipe('audio-visual-plan','为已批准正文和完整录音规划独立镜头','镜头与媒介理由',
        'Markdown正文与录音只读。一个段落可多镜，一个镜头可跨相邻段落；不得在公式内部截断text_spans。'
        '公式从提供的目录引用，其中含来源公式与主稿公式；保留主稿LaTeX、标签和展示意图，不添加到段落。'
        '镜头采样范围必须使用提供的实测标记；镜头按顺序完整且不重不漏覆盖正文和录音。'
        '缺段落切片但有可信ASR词边界时可用词边界定位镜头，保留字幕缺口，不估时或重录。'
        '正文必须与实际语音对应；不能把无定位证据的剩余正文塞入尾部。'
        '缺定位时报告阻断，不估计时间，也不通过切换媒介绕过。保留已有稳定shot_id，HTML镜头最长45秒；'
        '所有媒介的单个视觉节拍最长45秒，长Manim镜头必须有多个实测锚点和具体动作。'
        '先定义可计算的数学对象与坐标映射再设计动画。每个新Manim镜头必须提供worker_instructions.math_spec，'
        '明确来源/构造例、参数域/单位、跨镜换元、度量/投影、不变量、带预期值与容差的核验和近似误差。'
        '不能用随机散点、手排条形码或标示意替代实际计算。'
        '所有新镜头在worker_instructions.visual_elements逐项给出有意义组件的id、源码locator、represents、source、'
        '当前镜头的narration_quote、可见action与conclusion；Manim组件另用math_object_id引用构造对象。',
        'JSON包含shots数组、storyboard_master、handoff_notes。每镜包含shot_id、text_spans=[{start_char,end_char}]（Unicode半开区间）、'
        'start_sample、end_sample（完整WAV半开采样范围）、renderer=html|manim|svg、title、reason、formula_refs、visual_beats、worker_instructions。'
        '另返回transitions=[]或少量{start_sample,end_sample,next_shot_id,style:"paper_cut",reason}。'
        '仅在必要内容转折并有measured_pauses时选择，整个区间须在一个给定停顿内，end_sample等于下一镜start_sample。'
        '在停顿中淡出至纸色，按原采样点切下一镜；不机械按自然段添加，不重录、插静音、移动字幕或改变总时长。')
    if candidate_context:
        recipe.focus = '为整稿生成期间已实测的当前段落制作候选分镜'
        recipe.extra_rules.append('当前是显式 audio_prefix_candidate：输入只有一个已定位完整段落，'
            '范围覆盖当前有限WAV与当前正文视图，采样和字符均从0开始。尚未整体试听，不声称批准；'
            'shot_id 必须使用 candidate_scope.shot_prefix。完整录音及试听后由原Graph核验采纳。')
    outline=[]
    def validate(value):
        nonlocal outline
        try:
            if candidate_context and any(not shot.get('shot_id','').startswith(candidate_context['shot_prefix'])
                                         for shot in value.get('shots',[])):
                raise ValueError('stream_shot_prefix_required:'+candidate_context['shot_prefix'])
            if any(shot not in value.get('shots',[]) for shot in locked):
                raise ValueError('verified_stream_shots_must_be_preserved')
            outline=shot_view(plan,value.get('shots'),require_complete=True)
            errors,diagnostics=[],[]
            for shot,entry in zip(value['shots'],outline):
                if shot not in locked:
                    checks=((validate_math_spec,validate_visual_elements) if shot['renderer']=='manim'
                            else (validate_visual_elements,))
                    for check in checks:
                        try:
                            check(entry)
                        except ValueError as exc:
                            errors.append(exc)
                            diagnostics.append({'shot_id':shot['shot_id'],'error':str(exc),
                                'text_spans':shot['text_spans'],'narration':entry['narration'],
                                'visual_elements':entry.get('worker_instructions',{}).get('visual_elements')})
            if errors:
                error=ValueError(str(errors[0])+':shot_contract_errors='+str(len(errors)))
                error.quality_diagnostic={'stage':'storyboard','shot_contract_errors':diagnostics,
                    'instruction':'逐项修复所列镜头契约错误。narration_quote 必须逐字取自该镜头 narration 的书面原稿；'
                        '保留原始 LaTeX 反斜线和空白，不得替换为渲染符号或口播读法。'
                        '保留已通过的镜头结构、正文范围与录音采样绑定；不要改写讲稿或重录。'}
                raise error from errors[0]
            if 'transitions' in value:
                from ..post_produce import transition_plan
                transition_plan(plan,value['transitions'],shots=value['shots'])
            if value.get('handoff_notes',{}).get('blocking_issues'):
                raise ValueError('storyboard_blocking_issues:'+json.dumps(value['handoff_notes']['blocking_issues'],ensure_ascii=False))
        except (KeyError,TypeError,AttributeError) as exc:
            raise ValueError('independent_shot_contract_invalid:'+str(exc)) from exc
        return value
    reply,_=call_role(plan=plan,session_id=session_id,cfg=cfg,role_id='coordinator',
        stage=PipelineStage.PLAN,task_id='plan.storyboard',recipe=recipe,
        payload={'full_text':text,'blocks':script['script_outline'],'formula_catalog':formulas,
                 'visual_preparation':reference(plan),
                 'audio_timeline':timeline,'measured_sample_markers':markers,
                 'measured_audio_words':words,
                 'measured_pauses':[{'start_sample':a['end_sample'],'end_sample':b['start_sample']}
                     for a,b in zip(words,words[1:]) if b['start_sample']>a['end_sample']],
                 **({'candidate_scope':{'shot_prefix':candidate_context['shot_prefix']}} if candidate_context else {}),
                 **({'locked_shots':locked,
                     'locked_shots_instruction':'原样保留已核验镜头，仅补齐其余正文和采样区间。'} if locked else {}),
                 'previous_shots':previous.get('shots',[]),'research_summary':read_project_output(plan,'research.summary')},
        prompt_cache=PromptSectionCache(),validate=validate)
    validate(reply)
    choices=[{'segment_id':r['segment_id'],'renderer':r['modality'],
              'reason':r.get('reason') or '依据实测音轨和正文引用','object_continuity':r.get('object_continuity','')} for r in outline]
    master={**reply,'script_outline':outline,'media_choices':choices,
            'planner_brief':{**script.get('planner_brief',{}),'segment_priorities':[{'segment_id':c['segment_id'],
                'primary_worker_path':c['renderer']} for c in choices]}}
    saved_html = [s for record in records for s in record['board'].get('swiss_shots',[])]
    saved_ids = {s['segment_id'] for s in saved_html}
    html=[r for r in outline if r['modality']=='html' and r['segment_id'] not in saved_ids]
    if html:
        def validate_html(value):
            value['swiss_shots']=validate_shot_plan(value.get('swiss_shots'),html,normalize=True)
            return value
        html_recipe=swiss_shot_plan_recipe()
        html_recipe.response_contract=json.dumps(shot_plan_contract(),ensure_ascii=False)
        html_recipe.extra_rules.append('本任务的 HTML 镜头输出 JSON Schema：\n'+html_recipe.response_contract)
        value,_=call_role(plan=plan,session_id=session_id,cfg=cfg,role_id='coordinator',
            stage=PipelineStage.PLAN,task_id='plan.storyboard',recipe=html_recipe,
            payload={'entries':html,'visual_references':visual_reference_context()},
            prompt_cache=PromptSectionCache(),validate=validate_html)
        validate_html(value);master['swiss_shots']=value['swiss_shots']
    if saved_html:
        master['swiss_shots'] = saved_html+master.get('swiss_shots',[])
        validate_shot_plan(master['swiss_shots'],[r for r in outline if r['modality']=='html'])
    if records:
        master['stream_adoptions'] = [r['reference'] for r in records]
    return master
