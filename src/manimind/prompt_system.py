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
from .contract_store import audio_output_contract, load_contract_for_role

_REPO_ROOT = Path(__file__).resolve().parents[2]
SKILL_DIR = _REPO_ROOT / "resources" / "skills"

def spoken_reading_instructions() -> tuple[str, str]:
    return tuple(json.dumps({'operation':name,'output_contract':audio_output_contract(name),
        'manuscript_contract': 'full_narration是只读Markdown原稿。仅替换source_spans列出的完整范围；'
            '数学公式含定界符、多行及中文标签，必须整体转换，按speech_policy.math_language保留数学含义。'
            'markup_replacements由程序固定处理，不要在replacements中输出或更改它们。'
            'full_spoken_text必须用全部口播替换和markup_replacements从原稿精确重建；其余正文逐字保留。'},ensure_ascii=False)
                 for name in ('spoken-reading','spoken-reading-audit'))


def spoken_reading_input(plan: ProjectPlan, outline: list[dict]) -> dict:
    """Bind both reading requests to the same manuscript, policy and definitions."""
    import hashlib
    import re
    import unicodedata
    from .artifact_store import read_project_output
    from .manuscript import math_spans, markdown_replacements, parser_fingerprint
    source = ''.join(row['narration'] for row in outline)
    spans, boundaries, paragraphs, markup, mathematics, offset = [], [], [], [], [], 0
    pattern = (r"[A-Za-z0-9\\$^_%⁰¹²³⁴⁵⁶⁷⁸⁹\u2070-\u209f\u1d2c-\u1d6a\u1d9b-\u1dbf\u0370-\u03ff\u2100-\u22ff"
               r"\U0001d400-\U0001d7ff\uff01-\uff5e()\[\]{},.;:=+*/<>×÷√−﹣‐‑‒–—′″'|!‖ \t-]+")
    for index, row in enumerate(outline):
        text = row['narration']
        formulas = math_spans(text, strict=True)
        edits = markdown_replacements(text)
        masked = list(text)
        for span in [*formulas, *edits]:
            a, b = span['start_char'], span['end_char']
            masked[a:b] = '\0' * (b-a)
        for formula in formulas:
            mathematics.append({**formula, 'start_char': offset+formula['start_char'],
                                'end_char': offset+formula['end_char']})
            spans.append({key: mathematics[-1][key] for key in ('start_char','end_char','written')})
        markup.extend({**item, 'start_char': offset+item['start_char'], 'end_char': offset+item['end_char']}
                      for item in edits)
        for match in re.finditer(pattern, ''.join(masked)):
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
        'speech_policy': dict(plan.speech_policy), 'reading_policy_version': 2,
        'manuscript_parser_sha256': parser_fingerprint(),
        'math_context': {'paragraphs': paragraphs,
            'formula_catalog': read_project_output(plan, 'formula.catalog'),
            'glossary': read_project_output(plan, 'glossary')},
        'source_spans': sorted(spans, key=lambda span: span['start_char']),
        'math_spans': mathematics, 'markup_replacements': markup, 'paragraph_boundaries': boundaries}


def narration_prosody_instructions() -> tuple[str, str]:
    return tuple(json.dumps({'operation':name,'output_contract':audio_output_contract(name)},ensure_ascii=False)
                 for name in ('prosody','prosody-audit'))


@dataclass(slots=True)
class PromptRecipe:
    name: str
    focus: str
    deliverable: str
    task_brief: str
    response_contract: str = ''
    extra_rules: list[str] = field(default_factory=list)


@dataclass(slots=True)
class PromptBundle:
    packet: dict[str, object]
    prompt_sections: list[str]
    system_prompt: str
    user_prompt: str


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

    def _quality_section() -> str | None:
        return '\n'.join(recipe.extra_rules) if recipe.extra_rules else None

    def _contract_section() -> str:
        lines = [
            f"交付说明：{recipe.deliverable}",
            f"任务说明：{recipe.task_brief}",
        ]
        schema = load_contract_for_role(role_id, recipe.name)
        if schema and recipe.name not in {'svg-worker','manim-generate','manim-repair'}:
            lines.append(json.dumps({'output_schema':schema},ensure_ascii=False))
        elif recipe.response_contract:
            lines.append(recipe.response_contract)
        if recipe.name in {'narrative-options', 'continuous-script', 'humanizer-editorial', 'script-repair'}:
            lines.append('production_brief 是用户的创作指令：arrangement_guide 决定主线与解释顺序，'
                         'focus_points 决定强调项。reference 用于核对相关事实、条件与来源，'
                         '不把参考论文逐篇串成主线。发现事实冲突时明确指出，保留用户决定内容的权利。')
        if recipe.name=='narrative-options':
            import inspect
            from .context_assembly import validate_narrative_options
            lines.append(inspect.getsource(validate_narrative_options))
        if recipe.name=='script-preflight':
            import inspect
            from .production_quality import require_script_audit, require_narrative_audit
            lines.extend(inspect.getsource(fn) for fn in (require_script_audit, require_narrative_audit))
        if recipe.name in {'coordinator-storyboard','approved-visual-plan','audio-visual-plan',
                           'swiss-shot-plan','visual-preparation'}:
            import ast
            import inspect
            from .contract_store import math_spec_contract, validate_visual_elements
            from .models import ShotSpec
            lines.extend(inspect.getsource(fn) for fn in (ShotSpec,validate_visual_elements))
            lines.append(json.dumps({'math_spec_schema':math_spec_contract()},ensure_ascii=False))
            if recipe.name=='visual-preparation':
                from .visual_preparation import prepare
                source = inspect.getsource(prepare)
                validator = next(node for node in ast.walk(ast.parse(source))
                    if isinstance(node,ast.FunctionDef) and node.name=='validate')
                lines.append(ast.get_source_segment(source,validator))
            tree = ast.parse((SKILL_DIR/'manim/components.py').read_text(encoding='utf-8'))
            lines.append(json.dumps({'manim_components':[{ 'name':node.name,'arguments':ast.unparse(node.args)}
                for node in tree.body if isinstance(node,ast.FunctionDef)]},ensure_ascii=False))
        return "\n".join(lines)

    sections = [
        section(f"{role_id}.{recipe.name}.system", _system_section),
        section(f"{role_id}.{recipe.name}.quality", _quality_section),
        section(f"{role_id}.{recipe.name}.contract", _contract_section),
    ]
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
        from .candidate_protocol import enabled, shot_state_payload
        if enabled(plan):
            profile = json.loads((_REPO_ROOT/'configs/visual-style.json').read_text(encoding='utf-8'))
            prompt_sections = [
                (f'角色：{role_id}。生成当前镜头的可编辑内容或结构化数学对象；固定外壳由宿主生成。'
                 if role_id=='html_worker' else f'角色：{role_id}。当前目标：{recipe.focus}。{recipe.task_brief}'),
                recipe.response_contract,
                '当前只制作 ShotState 所指镜头。保留数学条件、对象身份、来源和实测口播绑定；'
                '缺少表达能力时报告具体缺口，不删除内容。候选技术提交不代表用户批准画面。',
                '固定视觉规范：'+json.dumps({k:profile[k] for k in ('colors','sizes_px')},ensure_ascii=False),
                '已有人工反馈：'+json.dumps(packet.get('human_feedback'),ensure_ascii=False),
                '当前约束：'+json.dumps(packet['constraints'],ensure_ascii=False)]
            packet['candidate_protocol'] = 1
            return PromptBundle(packet=packet,prompt_sections=prompt_sections,
                system_prompt='\n\n'.join(prompt_sections),
                user_prompt='ShotState 初始任务：\n'+json.dumps(shot_state_payload(payload),ensure_ascii=False,separators=(',',':')))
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
    )


def lead_summary_recipe() -> PromptRecipe:
    return PromptRecipe(
        name="lead-summary",
        focus="沉淀长期上下文：研究总结、术语表、公式目录和风格规范。",
        deliverable="项目级长期上下文 JSON",
        task_brief=(
            "基于探索结果，把原始数学材料整理成可复用的长期事实层，服务后续 planner、coordinator 和 workers。"
        ),
    )


def narrative_options_recipe() -> PromptRecipe:
    return PromptRecipe(
        name='narrative-options', focus='依照人类创作目标取舍内容，再提出可选叙事路线。',
        deliverable='内容选择表与2–3条独立完整路线；等待人工选择。',
        task_brief='先按creative_brief的核心问题筛选研究结果。每项说明为什么推进主线，'
            '选择KEEP/SUPPORT/OMIT。KEEP为所有路线都必须讲的核心，SUPPORT仅在选中时讲，OMIT不进入写稿上下文。'
            '不得因删技术细节而删去结论成立的必要条件。再用KEEP及必要SUPPORT提出2–3条不同完整路线，不能混写。',

        )


def planner_recipe() -> PromptRecipe:
    return PromptRecipe(
        name="planner-brief",
        focus="从研究事实选择具体问题、贯穿例子与解释顺序。",
        deliverable="结构化规划建议 JSON",
        task_brief=(
            "先选适合当前受众的具体任务和贯穿例子，说明每步操作、观察与下一步为何需要；"
            "visual_briefs只记录帮助理解的对象和动作建议，不锁定正式镜头、段数或秒数。"
        ),
    )


def coordinator_recipe() -> PromptRecipe:
    return PromptRecipe(
        name="coordinator-storyboard",
        focus="生成真正可执行的旁白脚本、分镜和 worker handoff。",
        deliverable="讲解脚本与分镜 JSON",
        task_brief=(
            "围绕既定 segments 生成每段旁白、公式呈现、视觉节拍、以及 html/manim/svg 的执行说明。"
        ),
    )


def continuous_script_recipe() -> PromptRecipe:
    return PromptRecipe(
        name="continuous-script", focus="先写一篇可以连续讲完的数学讲解，再安排画面。",
        deliverable="Markdown全片通稿及论证主线 JSON",
        task_brief="从原材料中选一条可解释的主线，连起具体对象、当前障碍、采用的方法和所得结论；full_narration使用Markdown，行内公式用$...$，展示公式用独立的$$块，保留LaTeX与论证条件；口播读法由后续阶段派生，通读整篇后再交给分镜阶段。",
    )


def humanizer_edit_recipe() -> PromptRecipe:
    return PromptRecipe(
        name="humanizer-editorial", focus="依据 Mathematician Humanizer v2 通读并改写整片口播。",
        deliverable="修订后的完整讲稿 JSON", task_brief="先读本稿数学审核，再通读整片；修复割裂、抽象空话、拗口术语和重复铺垫，保留数学条件、Markdown结构、$行内公式$、$$展示公式$$及来源范围；不把书面公式改成读法。",
    )


def script_audit_recipe(*, narration_only: bool = False) -> PromptRecipe:
    return PromptRecipe(
        name="script-preflight", focus=("核验完整口播稿的数学、范围与语言；此时尚未制作分镜。" if narration_only
                                       else "在花费配音与渲染前核验完整口播稿及视觉负担。"),
        deliverable="绑定当前稿件指纹的审核 JSON",
        task_brief="读取humanizer_task并返回humanizer_review={document_id,candidate_sha256,reconstruction_sha256,checks}，SHA取对应原值；checks恰含hypotheses/dependencies/mechanisms/attribution/scope，每项有status=pass|fail|unresolved、候选正文start/end/quote、reason以及原文evidence=[{document_id,start,end,quote}]。candidate_sha256为full_narration UTF8 SHA256，与外层candidate_sha256不同。另返回focus_coverage逐行覆盖production_brief所有非空行，每项path/start_char/end_char/source_quote/status=covered|omitted，covered给narration_quote，omitted给reason。回查原文核对数学、条件与归属，并逐对通读相邻段落；明确指出前段取得什么、后段为何需要承接它，不能仅检查有没有连接词。",
    )


def script_repair_recipe() -> PromptRecipe:
    return PromptRecipe(
        name='script-repair', focus='根据实际预审意见修复全片讲解与分镜',
        deliverable='修复后的完整脚本、叙事契约与分镜JSON',
        task_brief='逐项处理audit指出的数学、范围、正文承接与屏幕负担；回查原文后通读全片修复，不只添加连接词或免责声明。',
    )


def approved_visual_recipe() -> PromptRecipe:
    return PromptRecipe(
        name='approved-visual-plan', focus='只改进已认可口播的视觉表达，保持文字和公式逐字不变',
        deliverable='完整script_outline、原narrative_contract、storyboard_master和handoff_notes',
        task_brief='按用户指定的AI_Animation卡片墙样板编排画面：暖纸、金边集换卡、属性槽与贴纸，跨镜头保持同一对象链；叙事、旁白和公式均已认可，不能改写。',
    )


def visual_reference_context() -> dict:
    from .swiss_production import skill_context
    return skill_context()


def swiss_shot_plan_recipe() -> PromptRecipe:
    return PromptRecipe(
        name='swiss-shot-plan', focus='执行固定卡片墙第0步，锁定声音，仅做内容与镜头选型',
        deliverable='swiss_shots 分配表',
        task_brief='逐段通读已认可稿件及实测秒数，选择图型并拆成15至45秒的连续镜头；整段短于15秒时只用一镜。不得改动文字、声音或事实。',

        )


def reviewer_recipe() -> PromptRecipe:
    return PromptRecipe(
        name="review-draft",
        focus="基于结构化证据给出审核草案和人工检查重点。",
        deliverable="审核草案 JSON",
        task_brief=(
            "审查脚本、分镜和 worker 产物是否数学正确、叙事一致、渲染可信，并输出待人工确认的草案。"
        ),
    )


def html_worker_recipe() -> PromptRecipe:
    return PromptRecipe(
        name="html-worker",
        focus="执行固定卡片墙第1步，只生成所选母版的可改插槽。",
        deliverable="JSON 插槽 css / markup / cue_code",
        task_brief="按swiss_shot分配表与已提供组件CSS实现一镜，保留统一底盘、图表优先和口播对齐。程序复制母版，不能输出或重写整份HTML。",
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
    )
