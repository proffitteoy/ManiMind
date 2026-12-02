"""独立提示词系统：按角色、阶段和任务动态拼装系统提示词。"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
import json
from pathlib import Path
from typing import Any

from .context_assembly import (
    PromptSection,
    PromptSectionCache,
    build_context_packet,
    build_default_prompt_sections,
    section,
)
from .models import PipelineStage, ProjectPlan

_REPO_ROOT = Path(__file__).resolve().parents[2]
ROLE_PROMPT_DIR = _REPO_ROOT / "resources" / "prompts" / "roles"
SHARED_PROMPT_DIR = _REPO_ROOT / "resources" / "prompts" / "shared"
SKILL_DIR = _REPO_ROOT / "resources" / "skills"

# A recipe selects its working instructions; roles alone span several stages.
RECIPE_SKILLS = {
    "explorer-findings": ("paper-research",),
    "lead-summary": ("paper-research",),
    "planner-brief": ("narrative-planning",),
    "narrative-options": ("narrative-planning",),
    "continuous-script": ("mathematician-humanizer",),
    "humanizer-editorial": ("mathematician-humanizer",),
    "script-repair": ("mathematician-humanizer",),
    "script-preflight": ("production-review",),
    "coordinator-storyboard": ("storyboard",),
    "approved-visual-plan": ("storyboard", "html-animation"),
    "audio-visual-plan": ("storyboard", "html-animation", "visual-layout"),
    "visual-preparation": ("storyboard", "html-animation", "manim", "svg-animation"),
    "swiss-shot-plan": ("storyboard", "html-animation", "visual-layout"),
    "html-worker": ("html-animation", "visual-layout"),
    "svg-worker": ("svg-animation", "visual-layout"),
    "manim-generate": ("manim", "visual-layout"),
    "manim-repair": ("manim", "visual-layout"),
    "review-draft": ("production-review", "delivery"),
    "visual-unit-review": ("production-review",),
}


def load_skill_prompt(name: str) -> str:
    return (SKILL_DIR / name / "SKILL.md").read_text(encoding="utf-8")


def video_writing_research() -> str:
    return (SKILL_DIR/'mathematician-humanizer/references/video-explanation-research.md').read_text(encoding='utf-8')


def spoken_reading_instructions() -> tuple[str, str]:
    skill = load_skill_prompt('speech-production')
    readings = (SKILL_DIR/'speech-production/references/mathematical-readings.md').read_text(encoding='utf-8')
    return tuple(skill+'\n\n'+readings+'\n\n'+(SHARED_PROMPT_DIR/name).read_text(encoding='utf-8')
                 for name in ('spoken-reading.md', 'spoken-reading-audit.md'))


def spoken_reading_input(plan: ProjectPlan, outline: list[dict]) -> dict:
    """Bind both reading requests to the same manuscript, policy and definitions."""
    import hashlib
    import re
    import unicodedata
    from .artifact_store import read_project_output
    source = ''.join(row['narration'] for row in outline)
    spans, boundaries, paragraphs, offset = [], [], [], 0
    pattern = (r"[A-Za-z0-9\\$^_%⁰¹²³⁴⁵⁶⁷⁸⁹\u2070-\u209f\u1d2c-\u1d6a\u1d9b-\u1dbf\u0370-\u03ff\u2100-\u22ff"
               r"\U0001d400-\U0001d7ff\uff01-\uff5e()\[\]{},.;:=+*/<>×÷√−﹣‐‑‒–—′″'|!‖ \t-]+")
    for index, row in enumerate(outline):
        text = row['narration']
        for match in re.finditer(pattern, text):
            # Fullwidth punctuation may be internal to a formula, but ordinary
            # sentence separators must stay outside its replacement range.
            written = match.group().strip(' \t，；：')
            normalized = unicodedata.normalize('NFKC', written)
            if not (re.search(r'[A-Za-z0-9\\$^_%\u0370-\u03ff]', normalized)
                    or any(unicodedata.category(c) == 'Sm' for c in normalized)):
                continue
            start = offset + match.start() + len(match.group()) - len(match.group().lstrip(' \t，；：'))
            spans.append({'start_char': start, 'end_char': start + len(written), 'written': written})
        paragraphs.append({'segment_id': row['segment_id'], 'start_char': offset,
            'end_char': offset + len(text), 'narration': text, 'formulas': row.get('formulas', [])})
        offset += len(text)
        if index + 1 < len(outline):
            boundaries.append(offset)
    return {'source_sha256': hashlib.sha256(source.encode()).hexdigest(), 'full_narration': source,
        'speech_policy': dict(plan.speech_policy), 'reading_policy_version': 1,
        'math_context': {'paragraphs': paragraphs,
            'formula_catalog': read_project_output(plan, 'formula.catalog'),
            'glossary': read_project_output(plan, 'glossary')},
        'source_spans': spans, 'paragraph_boundaries': boundaries}


def narration_prosody_instructions() -> tuple[str, str]:
    rules = (SHARED_PROMPT_DIR/'narration-prosody.md').read_text(encoding='utf-8')
    return ('你负责断句规划，只输出规划契约，不自行审核。\n\n' + rules,
            '你是独立断句审核者，只输出审核契约，不重新规划。\n\n' + rules)


def load_role_prompt(role_id: str) -> str:
    path = ROLE_PROMPT_DIR / f"{role_id}.md"
    if not path.exists():
        return ""
    return path.read_text(encoding="utf-8")


def load_shared_prompts() -> str:
    parts = []
    for name in ["manimind-core.md", "anti-bad-script.md"]:
        path = SHARED_PROMPT_DIR / name
        if path.exists():
            parts.append(path.read_text(encoding="utf-8"))
    return "\n\n---\n\n".join(parts)


@dataclass(slots=True)
class PromptRecipe:
    name: str
    focus: str
    deliverable: str
    task_brief: str
    response_contract: str
    extra_rules: list[str] = field(default_factory=list)


@dataclass(slots=True)
class PromptBundle:
    packet: dict[str, object]
    prompt_sections: list[str]
    system_prompt: str
    user_prompt: str


def _default_quality_rules(role_id: str) -> list[str]:
    shared = [
        "严格忠于输入材料，不得捏造数学结论、证明步骤或外部事实。",
        "术语、符号、变量名和结论口径必须前后一致。",
        "避免占位内容、空泛修辞和模板化官话，输出必须可直接进入下一步执行。",
        "如果信息不足，只能做最小必要假设，并在输出中显式标记该假设。",
    ]
    if role_id == "reviewer":
        return shared + [
            "审核只基于结构化证据，不依赖模糊记忆或主观好感。",
            "不能替人工做 approve，只能输出待人工确认的审核草案。",
        ]
    if role_id.endswith("_worker"):
        return shared + [
            "优先选择稳定、可渲染、可审阅的实现，避免炫技和脆弱 API。",
            "输出必须可落盘、可复跑、可进入审核证据。",
        ]
    return shared + [
        "事实、来源和审核记录放进当前契约的对应字段；full_narration写成完整自然的讲解，不把内部字段名读进正文。",
    ]


def build_recipe_sections(
    packet: dict[str, object],
    recipe: PromptRecipe,
) -> list[PromptSection]:
    role_id = str(packet["role_id"])

    def _system_section() -> str:
        return (
            "你在 ManiMind 多 Agent 编排系统中工作。\n"
            f"当前聚焦：{recipe.focus}\n"
            f"本轮交付：{recipe.deliverable}"
        )

    def _quality_section() -> str:
        lines = [f"- {item}" for item in _default_quality_rules(role_id)]
        lines.extend(f"- {item}" for item in recipe.extra_rules)
        return "质量门槛：\n" + "\n".join(lines)

    def _contract_section() -> str:
        output_contract = packet.get("output_contract")
        lines = [
            f"交付说明：{recipe.deliverable}",
            f"任务说明：{recipe.task_brief}",
            f"响应契约：{recipe.response_contract}",
        ]
        if isinstance(output_contract, str) and output_contract.strip():
            lines.append(f"角色输出契约：{output_contract.strip()}")
        return "\n".join(lines)

    sections = [
        section(f"{role_id}.shared-contract", load_shared_prompts),
        section(f"{role_id}.{recipe.name}.role-prompt", lambda:
            '现有Planner先做内容取舍再提出候选路线；只返回本轮响应契约，不写讲稿，不替人类选择。'
            if recipe.name == 'narrative-options' else
            '依据人类已经批准的唯一路线完成当前写稿任务；内容范围与上下文以本轮响应契约及实际载荷为准。'
            if packet.get('narrative_first') and role_id == 'coordinator' else load_role_prompt(role_id)),
        section(f"{role_id}.{recipe.name}.system", _system_section),
        section(f"{role_id}.{recipe.name}.quality", _quality_section),
        section(f"{role_id}.{recipe.name}.contract", _contract_section),
    ]
    sections[2:2] = [
        section(f"{role_id}.{recipe.name}.skill.{name}", lambda name=name: load_skill_prompt(name))
        for name in RECIPE_SKILLS.get(recipe.name, ())
    ]
    if recipe.name in {'coordinator-storyboard', 'approved-visual-plan', 'audio-visual-plan',
                       'manim-generate', 'manim-repair'}:
        sections.append(section(f'{role_id}.{recipe.name}.manim-components', lambda:
            (SKILL_DIR / 'manim/references/components.md').read_text(encoding='utf-8')))
    if recipe.name in {'manim-generate', 'manim-repair'}:
        sections.append(section(f'{role_id}.{recipe.name}.manim-component-source', lambda:
            '可按需复制到当前场景文件的CE组件函数（不导入整个插件）：\n' +
            (SKILL_DIR / 'manim/components.py').read_text(encoding='utf-8')))
    return sections


def _render_sections(
    sections: list[PromptSection],
    cache: PromptSectionCache | None,
) -> list[str]:
    if cache is not None:
        return cache.resolve(sections)
    rendered: list[str] = []
    for item in sections:
        value = item.render()
        if value:
            rendered.append(value)
    return rendered


def _render_user_prompt(recipe: PromptRecipe, payload: dict[str, Any]) -> str:
    # Deeply nested Humanizer receipts need no pretty-printing on the wire.
    # Keep other recipes byte-identical so their saved responses still match.
    encoded = (json.dumps(payload, ensure_ascii=False, separators=(',', ':'))
               if recipe.name == 'humanizer-editorial'
               else json.dumps(payload, ensure_ascii=False, indent=2))
    return "\n\n".join(
        [
            f"任务：{recipe.task_brief}",
            "输入载荷（JSON）：",
            encoded,
        ]
    )


def build_prompt_bundle(
    *,
    plan: ProjectPlan,
    session_id: str,
    role_id: str,
    stage: PipelineStage,
    recipe: PromptRecipe,
    payload: dict[str, Any],
    cache: PromptSectionCache | None = None,
    allow_disallowed_stage: bool = False,
) -> PromptBundle:
    packet = build_context_packet(
        plan=plan,
        role_id=role_id,
        stage=stage,
        session_id=session_id,
        allow_disallowed_stage=allow_disallowed_stage,
    )
    if recipe.name in {'html-worker', 'svg-worker', 'manim-generate', 'manim-repair'}:
        from .visual_preparation import reference
        drafts = reference(plan, payload.get('storyboard_entry') or {})
        if drafts.get('units'):
            payload = {**payload, 'visual_preparation': drafts}
            packet['constraints'].append('visual_preparation仅是原稿绑定的未测时代码/SVG参考；适配当前实测镜头，保留current_source优先，不复用媒体或批准。')
    if plan.source_bundle.creative_brief and recipe.name == 'coordinator-storyboard':
        raise ValueError('narrative_first_requires_continuous_script')
    if plan.source_bundle.creative_brief and recipe.name in {'continuous-script', 'humanizer-editorial', 'script-repair'}:
        from .context_assembly import script_writer_payload
        payload = script_writer_payload(plan, payload)
        packet['narrative_first'] = True
        packet['context_specs'] = []
        packet['required_inputs'] = ['approved_narrative']
        packet['constraints'].append('只依据获批路线与选中知识写作；narrative_contract逐字保留，不自行扩大选题。')
        recipe = replace(recipe, task_brief='依据narrative_plan与selected_content完成当前初稿、编辑或返修；'
            '不再自主选择叙事方向。遵守required_math_conditions，以necessary_sources核对已选结论；'
            '依据当前稿件、review_feedback和Humanizer实测反馈修正表达。全量原文重建由独立reviewer使用，'
            'humanizer_task仅含本稿实测反馈，mathematical_audit仅含当前回执摘要；缺失事实报告缺口。')
    # Stable, reusable rules precede paths, project metadata and human feedback.
    sections = build_recipe_sections(packet, recipe)
    if recipe.name == 'script-preflight' and payload.get('approved_narrative'):
        sections.append(section('production.narrative-review', lambda:
            '依据approved_narrative单独审核mainline_relevance、abstraction_level、cognitive_continuity三项，'
            '加入evidence_checks，status=ok|block|missing。逐段判断是否推进核心问题、深入是否必要、'
            '前段是否建立后段前提。失败项必须给findings=[{segment_id,quote,reason,suggestion}]，'
            'quote须是对应正文段落的逐字引文，指出失败位置及具体修法。通过项也须给具体evidence，不能打总体分。'
            '保留科学核验；发现选中材料缺必要前提时报告缺口，不要求写作者自行引入未批准的支线。'))
    if recipe.name in {'continuous-script','coordinator-storyboard','humanizer-editorial','script-preflight','script-repair'}:
        from .production_quality import NARRATION_PROFILE
        sections.append(section('production.narration-profile',lambda:
            '全片统一语言与讲述基准（逐句及跨段核对）：\n'+json.dumps(NARRATION_PROFILE,ensure_ascii=False)))
    if role_id in {"planner", "coordinator", "html_worker", "svg_worker", "manim_worker", "reviewer"}:
        sections.append(section("production.visual-style", lambda:
            "统一视觉规范（旧会话style_guide、visual_master及style_refs中的外观要求以此为准；内容事实不变）：\n" +
            (_REPO_ROOT / "configs/visual-style.json").read_text(encoding="utf-8")))
    sections.extend(build_default_prompt_sections(packet))
    prompt_sections = _render_sections(sections, cache)
    return PromptBundle(
        packet=packet,
        prompt_sections=prompt_sections,
        system_prompt="\n\n".join(prompt_sections),
        user_prompt=_render_user_prompt(recipe, payload),
    )


def explorer_recipe() -> PromptRecipe:
    return PromptRecipe(
        name="explorer-findings",
        focus="从原始材料里提取结构化数学事实、叙事线索和风险点。",
        deliverable="只读探索结果 JSON",
        task_brief=(
            "阅读源材料，提取关键命题、证明骨架、术语候选、章节风险和适合镜头化的切分线索。"
        ),
        response_contract=(
            "只输出一个 JSON 对象。字段必须包含 "
            "`document_findings`, `formula_candidates`, `glossary_candidates`, "
            "`story_beats`, `risk_flags`, `source_highlights`。"
            "document_findings 为对象数组；其余字段均为字符串数组，不要嵌套对象或按类别分组。"
            "当前documents仅一个原文区间：document_findings仅1项，给path、start_char、end_char、summary（不超过2000字）。"
            "formula_candidates最多12条、每条400字；glossary_candidates最多12条、每条220字；"
            "story_beats最多8条、每条200字；risk_flags与source_highlights分别最多8条、每条300字。"
        ),
        extra_rules=[
            "不要直接改写脚本或分镜，只给结构化发现。",
            "风险点要具体到术语、证明缺口、符号歧义或镜头负担。",
            "优先核对 documents 中的方法与实验正文；excerpt_truncated=true 时须标明未覆盖范围。",
            "每条document_findings须保留带document_id/start/end/quote的原文证据和证明用途；focus_points及arrangement_guide只提取制作要求，不当科学证据。完整覆盖当前输入区间，但按视频目标提取必要结论，不逐式抄录或穷尽术语。重要条件与遗漏的证据需求须明确；不要将精简摘要说成全文数学审核。",
        ],
    )


def lead_summary_recipe() -> PromptRecipe:
    return PromptRecipe(
        name="lead-summary",
        focus="沉淀长期上下文：研究总结、术语表、公式目录和风格规范。",
        deliverable="项目级长期上下文 JSON",
        task_brief=(
            "基于探索结果，把原始数学材料整理成可复用的长期事实层，服务后续 planner、coordinator 和 workers。"
        ),
        response_contract=(
            "只输出一个 JSON 对象。字段必须包含 "
            "`research_summary`, `glossary_terms`, `formula_catalog`, `style_guide`。"
            "research_summary 必须为非空中文字符串；glossary_terms 和 style_guide 必须为字符串数组；"
            "formula_catalog 必须为对象数组，每项含 formula（LaTeX 字符串）、explanation、usage（三者均为字符串）。另返回humanizer_annotations，严格遵循humanizer_contract：document_id使用humanizer_sources首项，nodes/edges/main_theorems/arguments/coverage/reading_coverage/claims带真实原文区间与逐字quote。未识别的结果可人工锚定external_result；实验结果注明实验范围而非证明。外部文档由程序注入。不可补造证据。"
        ),
        extra_rules=[
            "研究总结要先讲结论，再讲证明主线和应用价值。",
            "公式目录要保留用途说明，不能只列公式字符串。",
            "从 documents 正文核对公式、方法和结论边界，不要将 source_excerpt 当作全部材料。",
        ],
    )


def narrative_options_recipe() -> PromptRecipe:
    return PromptRecipe(
        name='narrative-options', focus='依照人类创作目标取舍内容，再提出可选叙事路线。',
        deliverable='内容选择表与2–3条独立完整路线；等待人工选择。',
        task_brief='先按creative_brief的核心问题筛选研究结果。每项说明为什么推进主线，'
            '选择KEEP/SUPPORT/OMIT。KEEP为所有路线都必须讲的核心，SUPPORT仅在选中时讲，OMIT不进入写稿上下文。'
            '不得因删技术细节而删去结论成立的必要条件。再用KEEP及必要SUPPORT提出2–3条不同完整路线，不能混写。',
        response_contract='只输出JSON：content_selection=[{id,title,decision,reason,explanation,required_conditions:[字符串],'
            'sources:[{path,quote,start_char,end_char}]}]；routes=[{id,title,rationale,central_question,throughline,'
            'ending_answer,content_ids:[内容id],narrative_arc:[字符串]}]。source.quote必须逐字引用给定文献，'
            '不确定偏移可省略start_char/end_char，但quote须唯一。每条路线引用全部KEEP，不能引用OMIT。',
        extra_rules=['研究主题不等于视频主题；路线必须回答创作约束中的问题，并解释每次深入的用途。'])


def planner_recipe() -> PromptRecipe:
    return PromptRecipe(
        name="planner-brief",
        focus="从研究事实选择具体问题、贯穿例子与解释顺序。",
        deliverable="结构化规划建议 JSON",
        task_brief=(
            "先选适合当前受众的具体任务和贯穿例子，说明每步操作、观察与下一步为何需要；"
            "visual_briefs只记录帮助理解的对象和动作建议，不锁定正式镜头、段数或秒数。"
        ),
        response_contract=(
            "只输出一个 JSON 对象。字段必须包含 "
            "`segment_priorities`（每条必须含 semantic_type、cognitive_goal、why_this_worker）, "
            "`must_checks`, `risk_flags`, `visual_briefs`, `narrative_arc`。"
            "must_checks、risk_flags、narrative_arc 均为字符串数组；visual_briefs 为对象数组。"
        ),
        extra_rules=[
            video_writing_research(),
            "每个 segment 的目标必须清晰可审阅，不能写成泛泛的’介绍背景’。",
            "如果某段数学负荷过高，要主动提出降载或拆段建议。",
            "初始segments只是内容提纲；不要为每段设置独立开场，先提出全片叙事建议。",
            "通过同一对象、真实障碍和新方法推进叙事；降载可调整解释或画面，不为密度标签强插桥接段。",
        ],
    )


def coordinator_recipe() -> PromptRecipe:
    return PromptRecipe(
        name="coordinator-storyboard",
        focus="生成真正可执行的旁白脚本、分镜和 worker handoff。",
        deliverable="讲解脚本与分镜 JSON",
        task_brief=(
            "围绕既定 segments 生成每段旁白、公式呈现、视觉节拍、以及 html/manim/svg 的执行说明。"
        ),
        response_contract=(
            "只输出一个 JSON 对象。字段必须包含 "
            "`script_outline`, `storyboard_master`, `handoff_notes`, `quality_self_check`。"
            "script_outline 必须完整覆盖输入segments，逐项使用原始segment_id（禁止改成id或新编号），"
            "每项含 narration、purpose、input_from、input_state、output_state、formulas、visual_beats；"
            "每个visual_beat含start_fraction/end_fraction/action/on_screen_text。"
            "`quality_self_check` 可记录 every_formula_has_motivation, "
            "adjacent_segments_have_bridge, no_consecutive_high_density, "
            "last_segment_has_summary, narration_sounds_like_speech 的真实自查结果；不能预填通过或将自评作为审核。"
        ),
        extra_rules=[
            "脚本必须像成片旁白，而不是摘要条目。",
            "每段都要显式说明该段要让观众理解什么，而不是只重复公式。",
            "输入包含 continuous_script 时，只按语义边界分镜，拼接旁白必须逐字保持通稿；不得每段重写一遍引子。",
            "每段保留purpose、input_state、output_state；首段input_from为空，后段input_from逐字填写上一段segment_id。input_state描述如何使用前段output_state，正文须实际解释承接；不要求两段状态说明文字相同。",
            "每段 visual_beats 使用 start_fraction/end_fraction 覆盖 0 到 1，含 action、on_screen_text 字符串数组；屏幕只保留关键标注，详细解释放旁白。",
            "全片只需要一个开场；中段直接承接前段结论并说明新操作为何需要。禁止逐段重新提问、反复概括或机械加‘接下来’。",
            "handoff_notes 中每个 segment 必须有 worker_type、why_this_worker、narration_text。",
        ],
    )


def continuous_script_recipe() -> PromptRecipe:
    return PromptRecipe(
        name="continuous-script", focus="先写一篇可以连续讲完的数学讲解，再安排画面。",
        deliverable="全片通稿及论证主线 JSON",
        task_brief="从原材料中选一条可解释的主线，连起具体对象、当前障碍、采用的方法和所得结论；通读整篇后再交给分镜阶段。",
        response_contract="JSON 必须含 narrative_contract={central_question,throughline,ending_answer}、full_narration（完整连续口播字符串，按完整论证段落用空行分段）；兼容角色契约的 script_outline=[]、storyboard_master={}、handoff_notes={}。",
        extra_rules=[video_writing_research(),
                     (_REPO_ROOT/'resources/skills/mathematician-humanizer/references/video-narration.md').read_text(encoding='utf-8'),
                     "此阶段不安排每段hook或镜头，不按输入segments的数量分段；它们只提供内容覆盖要求。围绕具体对象和问题说明操作与结果；材料确有障碍时再引入新方法，不为套叙事步骤虚构困难或悬念。",
                     "输入分镜中的旧旁白仅为历史草稿；从研究事实重写全片，不沿用旧稿逐段润色。",
                     "按论证焦点分段，前段建立的对象在后段继续使用；转换主题时解释已有结果如何支持下一步。",
                     "保留关键条件与实验范围，但将重复边界说明放在第一次相关结论出现处；不逐句加免责话术。"],
    )


def humanizer_edit_recipe() -> PromptRecipe:
    root = _REPO_ROOT / "resources/skills/mathematician-humanizer"
    return PromptRecipe(
        name="humanizer-editorial", focus="依据 Mathematician Humanizer v2 通读并改写整片口播。",
        deliverable="修订后的完整讲稿 JSON", task_brief="先读本稿数学审核，再通读整片；修复割裂、抽象空话、拗口术语和重复铺垫，保留数学条件、公式与来源范围。",
        response_contract="返回 full_narration（完整连续正文）、narrative_contract、editorial_changes；script_outline=[]、storyboard_master={}、handoff_notes={}仅作角色载体。不要安排镜头或固定段数。依据humanizer_task的当前数学回执和真实测量编辑，保护公式、条件和归属。",
        extra_rules=[video_writing_research(),(root/'references/video-narration.md').read_text(encoding='utf-8'),
                     "视频适配：以受众能理解核心机制为目标，优先修正细节淹没主线和重复防御性表述。内部证明依赖不要求逐项讲出；已选入正文的必要条件与受保护公式保持准确。文章公式块预算不限制口播稿，屏幕预算留在视觉阶段。",
                     "逐句连读全稿，对照统一语言基准修正人称、语体、术语称呼、句法节奏和句尾语气的突然切换；相邻句应像同一个人继续解释。保留必要的强调和自然变化，不把每句改成同一模板。",
                     "正文直接谈对象和因果关系，不把内部字段、审核条目、‘信息互补的可能’式概括当成解释。",
                     "此阶段只编辑完整正文，不安排镜头、visual_beats或屏幕标签；分镜在人工认可正文并锁定配音后制作。"],
    )


def script_audit_recipe(*, narration_only: bool = False) -> PromptRecipe:
    check_names = 'mathematics/claim_scope/continuity/spoken_language' + ('' if narration_only else '/visual_load')
    return PromptRecipe(
        name="script-preflight", focus=("核验完整口播稿的数学、范围与语言；此时尚未制作分镜。" if narration_only
                                       else "在花费配音与渲染前核验完整口播稿及视觉负担。"),
        deliverable="绑定当前稿件指纹的审核 JSON",
        task_brief="读取humanizer_task并返回humanizer_review={document_id,candidate_sha256,reconstruction_sha256,checks}，SHA取对应原值；checks恰含hypotheses/dependencies/mechanisms/attribution/scope，每项有status=pass|fail|unresolved、候选正文start/end/quote、reason以及原文evidence=[{document_id,start,end,quote}]。candidate_sha256为full_narration UTF8 SHA256，与外层candidate_sha256不同。另返回focus_coverage逐行覆盖production_brief所有非空行，每项path/start_char/end_char/source_quote/status=covered|omitted，covered给narration_quote，omitted给reason。回查原文核对数学、条件与归属，并逐对通读相邻段落；明确指出前段取得什么、后段为何需要承接它，不能仅检查有没有连接词。",
        response_contract="JSON 含 summary、decision=pending_human_confirmation、risk_notes、must_check、candidate_sha256（输入原值）、evidence_checks 和 continuity_pairs、return_recommendation_if_needed。evidence_checks 必须分别有 name="+check_names+"，status=ok|block|missing，evidence=具体核验理由。continuity_pairs 完整覆盖相邻段，每项含 from_segment/to_segment/from_quote/to_quote/reason/status；引文必须逐字来自实际旁白。退回建议含 should_return bool。" + ("必须返回audit_scope=narration，不返回visual_load项。" if narration_only else ''),
        # Keep this in the existing audit, without adding another paid round.
        extra_rules=[video_writing_research(),
                     "布尔自评、hook/bridge 字段存在和术语重合都不能证明连贯；拿不出正文依据就标 block。",
                     "正文按科普目标选择内容，不以讲完内部证明图、全部参数或全部风险为通过条件。focus_coverage允许omitted并给具体取舍理由；不能把合理省略退回为必须补讲的技术支线。同一范围在相关判断附近已经说清时，不要求各段再次免责声明。",
                     "evidence_checks另须有language_consistency。逐句对照全片语言基准检查人称、语体、术语、句法节奏和句尾语气；language_checks完整覆盖每段，每项含segment_id、status=ok|block、first_quote、last_quote（分别逐字引用本段首句和末句的片段，各不超过80字符）、evidence。证据说明段内及与前后句的具体一致性或跳变；不能只检查段落是否衔接。",
                     "口播要能顺畅连续说出；检查指代不明、抽象名词堆叠、重复开场、孤立边界声明。",
                     ("候选segments仅为按正文段落生成的技术视图，visual_beats是兼容旧协议的占位，不是已制作的分镜。不得因占位、空标签、单段或没有镜头表退回正文，也不要求作者补画面。" if narration_only else "对剪辑友好不等于一屏放满字；检查 visual_beats 每个时段的短标注数量和动作，长解释放在旁白。"),
                     ("本轮只审数学、条件、范围、归属、正文承接与语言；should_return只反映这些正文问题。真实音频、分镜、屏幕负担与帧检查均在各自后续关卡执行，不能在此假定通过或据其缺失退回。" if narration_only else "这是配音和渲染之前的预审，不因尚未生成的音频或OCR报告缺失而阻断；visual_load只审核当前分镜计划，实际帧检查留在渲染后。"),
                     "payload标明narration_user_accepted时，保留用户已认可文字的语言偏好；重复措辞等风格建议记入risk_notes，不能要求改写已认可稿。事实错误和指代矛盾仍应阻断。pending_audio表示估时会被实测WAV替换，不能推断流水线会强制压缩语速。",
                     ("本回执只覆盖正文，不能作为音频、分镜、实际画面或最终交付的批准。" if narration_only else "这只是文本与分镜审核，不声称已经听过未生成的音频或看过未渲染的画面。")],
    )


def script_repair_recipe() -> PromptRecipe:
    return PromptRecipe(
        name='script-repair', focus='根据实际预审意见修复全片讲解与分镜',
        deliverable='修复后的完整脚本、叙事契约与分镜JSON',
        task_brief='逐项处理audit指出的数学、范围、正文承接与屏幕负担；回查原文后通读全片修复，不只添加连接词或免责声明。',
        response_contract='返回full_narration完整修订正文、narrative_contract、repair_notes，并含script_outline=[]、storyboard_master={}、handoff_notes={}。不固定技术段数，保留经核对的公式及事实范围。',
        extra_rules=[video_writing_research(),
                     (_REPO_ROOT/'resources/skills/mathematician-humanizer/references/video-narration.md').read_text(encoding='utf-8'),
                     '旧audit只是返修问题清单，不是新稿通过回执；修复后必须重新审核。',
                     '输入audit_scope=narration时只修完整正文；不补镜头、visual_beats或屏幕标签，分镜留在锁定配音后制作。',
                     '数学错误可依据原文修正公式与条件；不为保留旧稿维持错误。事实不支持的承诺应删除或收缩范围。',
                     '降低同屏标签与公式叠加；来源标题写实际短标题，不写“两篇论文标题”等占位。',
                     '修复完成返回全片，不能仅返回补丁；按共享卡片墙规范，不调用配音或渲染。'],
    )


def approved_visual_recipe() -> PromptRecipe:
    return PromptRecipe(
        name='approved-visual-plan', focus='只改进已认可口播的视觉表达，保持文字和公式逐字不变',
        deliverable='完整script_outline、原narrative_contract、storyboard_master和handoff_notes',
        task_brief='按用户指定的AI_Animation卡片墙样板编排画面：暖纸、金边集换卡、属性槽与贴纸，跨镜头保持同一对象链；叙事、旁白和公式均已认可，不能改写。',
        response_contract='script_outline为完整分镜对象数组，segment_id、narration、formulas与输入逐字一致；保留purpose/input_from/input_state/output_state，改进visual_beats/action/on_screen_text与worker_instructions。返回原narrative_contract和完整handoff_notes/storyboard_master。',
        extra_rules=['每个时段只突出一个主要图形和一个动作；标题固定在左上，主图占主体区，标签就近附着对象，不并排堆三张说明卡。',
                     '跨段保持对象形状、焦点位置和类别色含义；红色为当前重点，金色为卡边，蓝紫绿为固定类别。',
                     '图像/V1旁证使用局部块与活动点阵的实际变换；三圆与克莱因瓶用不同阶段显示，不把两者Betti数混写。',
                     '引子和结尾只设一次；每个长段在论证转折处切换图形状态，不能让观众盯同一张卡几十秒。',
                     '只使用资料已有数值；实验比较用同尺度线图/点图，保留比较对象与范围；无数据时使用明确示意而不是虚构曲线。',
                     '屏幕文字每拍最多4条且总70单位，单条26；来源分时显示；不照搬上游吉祥物、音效、播放按钮或在线字体。'],
    )


def visual_reference_context() -> dict:
    from .swiss_production import skill_context
    return skill_context()


def swiss_shot_plan_recipe() -> PromptRecipe:
    return PromptRecipe(
        name='swiss-shot-plan', focus='执行固定卡片墙第0步，锁定声音，仅做内容与镜头选型',
        deliverable='swiss_shots 分配表',
        task_brief='逐段通读已认可稿件及实测秒数，选择图型并拆成15至45秒的连续镜头；整段短于15秒时只用一镜。不得改动文字、声音或事实。',
        response_contract='JSON: swiss_shots=[{segment_id,shot_id,title,start_seconds,end_seconds,chart_type,page_class,composition,selection_reason,source,narration_quote,visual_action}]；另返回script_outline:[]、storyboard_master:{}、handoff_notes:{}满足协调角色载体。',
        extra_rules=['每段从0开始，按顺序连续覆盖duration_seconds；shot_id全局唯一且只含字母数字下划线短横线。',
                     'chart_type只能来自available_chart_types；page_class为A信息动效/B拟真仿真。source写真实短来源或明确示意，narration_quote逐字摘本段原文。',
                     'composition必须从available_compositions选择card/workbench/filter/document/wall/diagram，决定实际场景结构。selection_reason说明为何选该组合，visual_action写清对象如何操作和改变；图型名称不代替布局。优先沿用前镜对象，在任务改变时调整场景，不把每镜都套进主卡。',
                     '选型理由解释图形如何承载这句内容；相邻镜头继承对象，不能只切换说明卡。遵守完整skill与ADAPTATION，不另改风格。'])


def reviewer_recipe() -> PromptRecipe:
    return PromptRecipe(
        name="review-draft",
        focus="基于结构化证据给出审核草案和人工检查重点。",
        deliverable="审核草案 JSON",
        task_brief=(
            "审查脚本、分镜和 worker 产物是否数学正确、叙事一致、渲染可信，并输出待人工确认的草案。"
        ),
        response_contract=(
            "只输出一个 JSON 对象。字段必须包含 "
            "`summary`, `decision`, `risk_notes`, `must_check`, `evidence_checks`, "
            "`script_quality`, `return_recommendation_if_needed`；"
            "`decision` 必须固定为 `pending_human_confirmation`。"
            "`script_quality` 必须含 has_hooks, has_motivation_before_formulas, "
            "has_bridges, sounds_like_speech, no_consecutive_high_density, weak_points。"
            "`return_recommendation_if_needed` 必须含 should_return, target_roles, must_fix, prompt_patch。"
        ),
        extra_rules=[
            "不能输出 approve/approved。",
            "若 preparation_audit.status=human_final，正文是用户亲自定稿，不能质疑、改写或以正文内容、文风、钩子或论述取舍否决它。只核对画面、字幕和执行是否忠于定稿及媒体是否可用；script_quality 的正文建议不构成退回理由，不得因此填写 overall_quality=fail、should_return=true 或 dimension_checks.fail。",
            "evidence_checks 的每项必须含 name 和 status；通过用 ok，缺证据用 missing，发现阻断问题用 block。不得用通过项覆盖已有的 schema 检查。",
            "必须指出人工还需要看的具体风险，而不是只写’整体良好’。",
            "evidence_checks 核验现有结构化产物、数学依据与技术检查；人工听审和完整播放的待办写入 must_check，由 human_reviewer 最终确认。decision=pending_human_confirmation 已表示尚未人工批准。",
            "必须检查配音语速与时长对齐：每段视觉产物时长与 timing_manifest 偏差是否 < 10%。",
            "引用当前旁白检查对象、操作、条件和段间承接；旧hook或bridge字段为空不能单独作为退回理由。",
            "按固定卡片墙审核 swiss_production 逐镜计划、源码和实测帧证据，返回 swiss_shot_checks 数组。保留协议字段system/flatness/hierarchy/chart_match，分别核对组件一致、纸面与金边材质、文字图形层级、内容图型匹配；暖纸渐变与投影符合样板。每项{status:ok|block|missing,evidence:具体依据}。无法从证据判断时填missing，不声称看过未提供的图像。",
            "chart_match对照shot.composition与实际帧中的对象操作，核对筛选、文档形成、归入集合等动作是否真正发生；结合相邻镜头指出重复大框加文字。组件类名或图形容器面积本身不算动作证据，开放场景不要求套主卡。",
        ],
    )


def html_worker_recipe() -> PromptRecipe:
    return PromptRecipe(
        name="html-worker",
        focus="执行固定卡片墙第1步，只生成所选母版的可改插槽。",
        deliverable="JSON 插槽 css / markup / cue_code",
        task_brief="按swiss_shot分配表与完整skill实现一镜，保留统一底盘、图表优先和口播对齐。程序复制母版，不能输出或重写整份HTML。",
        response_contract=(
            "只输出JSON对象，字段css、markup、cue_code均为字符串；无Markdown。"
            "markup只含画面层，必须有id=head（eyebrow+h1）和id=chart内容区域；按swiss_shot.composition实现对应组件组合，仅card使用外层cardFrame/cardInner，其他场景用开放画布。每条CSS选择器必须以 '#shot-content ' 开始。"
        ),
        extra_rules=[
            "版式要适合 16:9 画面预览。",
            "实际组件CSS已装配：原#doc/#filter/#wall/#sticky/#goldw/#pen等使用tpl-doc/tpl-filter/tpl-wall/tpl-sticky/tpl-goldw/tpl-pen类名，无需复制固定ID样式。用本镜ID定位，按composition.required放入实际组件；按画布重排原件尺寸与位置。底部240px留给字幕，不能只在大框里换标题和箭头。",
            "storyboard_entry 含 duration_seconds 时，以该实测配音时长作为完整动画长度，按该时长安排所有节拍。",
            "避免依赖外部字体、外链脚本和网络资源。",
            "cue_code只用on(ms,callback)、tws.push({t,d,e:eo,f:p=>{...}})及eo/ei/eio；时长为本镜end-start，不是整段时长。没有cnt/after函数。注释逐字引用口播及相对时间。不能重写DUR/tick/时钟，不能setTimeout或CSS自播放。复用卡片墙组件；所有绘制从本镜零时刻起播。",
            "用$与$$在本镜画面层中选择元素；不直接用document/window，不接触底盘元素。所有节点与图形放在markup中，由cue/tws改变其状态。",
            "使用 narrative_contract 和 storyboard_entry 的 input_state/output_state 保持对象连续；严格按 visual_beats 展示少量标注，长解释由旁白承担。",
        ],
    )


def svg_worker_recipe() -> PromptRecipe:
    return PromptRecipe(
        name="svg-worker",
        focus="生成可审阅的单文件 SVG 动效片段。",
        deliverable="完整 SVG 文本",
        task_brief="输出一个可直接保存为 `.svg` 的视觉片段，用于补充概念关系、流程或强调动画。",
        response_contract=(
            "只输出完整 SVG 文本，不要 Markdown，不要解释。输出必须以 `<svg` 开头。"
        ),
        extra_rules=[
            "尺寸按共享visual-style.json的画布设计，viewBox与该配置一致。",
            "storyboard_entry 含 duration_seconds 时，以该实测配音时长安排动效。",
            "优先使用稳定 SVG 元素和 SMIL/CSS 动画，不引用外部资源。",
            "按唯一卡片墙规范使用暖纸、深墨、金边奶油圆角内容区和标题缎带；红色为当前重点，蓝紫绿为固定类别。标题ZCOOL KuaiLe、西文Baloo 2、批注Long Cang，已由外层HTML离线加载。",
        ],
    )


def manim_generate_recipe(backend: str = "manimce") -> PromptRecipe:
    renderer = "ManimGL" if backend == "manimgl" else "Manim Community"
    import_line = "from manimlib import *" if backend == "manimgl" else "from manim import *"
    return PromptRecipe(
        name="manim-generate",
        focus="生成可渲染的 Manim 场景代码，用于进入最终成片。",
        deliverable="完整 Manim Python 文件",
        task_brief=f"输出一个可直接渲染的 {renderer} Scene，突出数学证明、结构关系和视觉节奏。",
        response_contract=(
            f"只输出完整 Python 代码，不要 Markdown。必须使用 `{import_line}`，"
            "只定义一个 Scene 类，类名必须与输入提供的 `scene_class` 一致。"
        ),
        extra_rules=[
            "优先使用稳定 Manim API；可从已注入的组件片段选用所需函数写进当前场景文件，不安装额外插件或引入新的渲染流程。",
            "所有play与wait的总时长等于storyboard_entry.duration_seconds；不足时只补剩余秒数，超时则调整动作，不额外强加结尾停留。",
            f"本次后端为 {renderer}，不得混用另一套后端的导入和 API；ManimGL 使用 Tex/ShowCreation 等原生对象。",
            "不要在 always_redraw 的 lambda 中创建 Tex/MathTex；动态数值使用 DecimalNumber 或更新已有对象，避免逐帧重新编译 LaTeX。",
            "画面要适合最终视频，禁止只打印一页静态文本后结束。",
            "严格按 visual_beats 分步呈现，保持 narrative_contract 中对象与术语连续；禁止把完整旁白或成段结论同时铺满画面。",
            "画面固定为卡片墙：暖纸底、金边奶油圆角内容区、深墨标题缎带，红色焦点与固定类别色，字号按共享配置。数学图形仍用原生对象精确绘制。",
            "标题字体通过register_font读取visual_references.font_paths中的ZCOOLKuaiLe-Regular.ttf，西文用Baloo2.ttf，少量手写批注用LongCang-Regular.ttf；路径按输入原值使用，不安装系统字体。CE使用manim.register_font，GL使用manimlib.register_font；正文Microsoft YaHei，公式MathTex/Tex。",
        ],
    )


def manim_repair_recipe(backend: str = "manimce") -> PromptRecipe:
    return PromptRecipe(
        name="manim-repair",
        focus="基于渲染日志做最小修复，直到场景真正渲染成功。",
        deliverable="修复后的完整 Manim Python 文件",
        task_brief="阅读渲染日志，在最小变更前提下修复 Manim 代码，保留原叙事目标。",
        response_contract=(
            "只输出完整 Python 代码，不要 Markdown。必须保留同一个 Scene 类名。"
        ),
        extra_rules=[
            f"保持 render_backend={backend} 的导入和 API，不得通过切换渲染引擎绕过错误。",
            "不要大改故事，只修复导致渲染失败或明显不稳定的问题。",
            "如果LaTeX报错，保留数学含义并修复当前后端的MathTex/Tex表达；普通中文用Text，不以文字近似替代公式。",
            "dynamic_tex_redraw 预检错误必须移除 always_redraw 中的 Tex/MathTex 创建，改用 DecimalNumber 或更新已有对象。",
        ],
    )
