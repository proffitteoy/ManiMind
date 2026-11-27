"""能力注册表：管理第三方资源和 skills 的角色分发。"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from .bootstrap import repo_root


@dataclass(slots=True)
class CapabilityRef:
    name: str
    path: str
    roles: list[str] = field(default_factory=list)
    stages: list[str] = field(default_factory=list)
    purpose: str = ""
    summary: str = ""
    available: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "path": self.path,
            "roles": self.roles,
            "stages": self.stages,
            "purpose": self.purpose,
            "summary": self.summary,
            "available": self.available,
        }


CAPABILITY_DEFINITIONS: list[dict[str, object]] = [
    {
        "name": "pdf_ingest_skill",
        "rel_path": "pdf",
        "roles": ["lead", "explorer"],
        "stages": ["ingest", "summarize"],
        "purpose": "PDF text/OCR/table/form/image extraction",
        "summary": (
            "本地 PDF 处理能力包，支持 pypdf 文本抽取、pdfplumber 表格解析、"
            "OCR 扫描件处理、表单字段提取和页面图像导出。"
            "入口文档：pdf/SKILL.md；辅助脚本：pdf/scripts/。"
        ),
    },
    {
        "name": "html_animation_skill",
        "rel_path": "resources/skills/html-animation",
        "roles": ["explorer", "planner", "coordinator", "html_worker"],
        "stages": ["summarize", "plan", "dispatch"],
        "purpose": "HTML template and motion patterns for intro/bridge/explainer segments",
        "summary": (
            "HTML 科普动画 skill，仅使用用户指定的卡片墙样板。"
            "暖纸、金边集换卡、彩色属性槽与贴纸；共用本地字体。"
            "适用于开头引子、段间衔接、弱科普说明和轻量信息卡。"
            "入口文档：SKILL.md、ADAPTATION.md；唯一模板：assets/template.html。"
        ),
    },
    {
        "name": "hyperframes_reference",
        "rel_path": "resources/references/hyperframes",
        "roles": ["explorer", "planner", "coordinator", "html_worker", "svg_worker"],
        "stages": ["summarize", "plan", "dispatch"],
        "purpose": "Video composition framework with GSAP timelines and transitions",
        "summary": (
            "HyperFrames 视频合成框架参考，包含 GSAP 时间线、过渡动画、"
            "字幕系统和音频响应视觉。"
            "docs/ 提供渲染指南和 HTML schema；"
            "registry/ 提供 blocks（data-chart, flowchart, transitions）"
            "和 components（grain-overlay, shimmer-sweep 等）。"
        ),
    },
    {
        "name": "manim_skill",
        "rel_path": "resources/skills/manim",
        "roles": ["explorer", "planner", "coordinator", "manim_worker"],
        "stages": ["summarize", "plan", "dispatch"],
        "purpose": "Manim math animation generation and repair",
        "summary": (
            "Manim数学画面生成与修复，按指定CE/GL后端及实测音轨安排动画。"
            "配音、字幕和交付由项目编排负责。"
            "入口文档：SKILL.md。"
        ),
    },
    {
        "name": "paper_research_skill", "rel_path": "resources/skills/paper-research",
        "roles": ["lead", "explorer"], "stages": ["ingest", "summarize"],
        "purpose": "论文阅读、原文证据与事实整理", "summary": "入口SKILL.md；区分论文证据、重点笔记、数学重建和未读范围。",
    },
    {
        "name": "narrative_planning_skill", "rel_path": "resources/skills/narrative-planning",
        "roles": ["planner"], "stages": ["plan"],
        "purpose": "讲解顺序、必要背景与内容取舍", "summary": "入口SKILL.md；初步规划不锁定通稿段数或正式时长。",
    },
    {
        "name": "humanizer_skill", "rel_path": "resources/skills/mathematician-humanizer",
        "roles": ["lead", "coordinator", "reviewer"], "stages": ["summarize", "plan"],
        "purpose": "数学理解与中文讲稿写作编辑", "summary": "入口SKILL.md；视频表达见references/video-narration.md，固定上游运行库继续核验证据。",
    },
    {
        "name": "speech_production_skill", "rel_path": "resources/skills/speech-production",
        "roles": ["coordinator", "reviewer"], "stages": ["plan", "review"],
        "purpose": "口播转换、独立读法审核与整轨配音检查", "summary": "入口SKILL.md；专用转换与审核提示词在resources/prompts/shared，声音调用由既有适配器负责。",
    },
    {
        "name": "storyboard_skill", "rel_path": "resources/skills/storyboard",
        "roles": ["coordinator"], "stages": ["plan", "dispatch"],
        "purpose": "锁定音轨后的分镜、媒介与镜头衔接", "summary": "入口SKILL.md；连续覆盖实测时长，保持已认可旁白和数学公式。",
    },
    {
        "name": "svg_animation_skill", "rel_path": "resources/skills/svg-animation",
        "roles": ["svg_worker"], "stages": ["dispatch"],
        "purpose": "单文件SVG关系图与动效", "summary": "入口SKILL.md；按获批分镜、共享画布和实测时长制作。",
    },
    {
        "name": "production_review_skill", "rel_path": "resources/skills/production-review",
        "roles": ["reviewer"], "stages": ["plan", "review"],
        "purpose": "正文、分镜及实际媒体的分阶段审核", "summary": "入口SKILL.md；按audit_scope和真实证据给出具体问题，不代替人工批准。",
    },
    {
        "name": "delivery_skill", "rel_path": "resources/skills/delivery",
        "roles": ["lead", "reviewer"], "stages": ["review", "post_produce"],
        "purpose": "审阅片、正式交付与有范围的恢复", "summary": "入口SKILL.md；由production_control/review_workflow/post_produce执行，不新增模型请求。",
    },
]


def resolve_capabilities(root: Path | None = None) -> list[CapabilityRef]:
    """解析所有能力定义，检查路径是否存在。"""
    base = root or repo_root()
    result: list[CapabilityRef] = []
    for defn in CAPABILITY_DEFINITIONS:
        rel_path = str(defn["rel_path"])
        full_path = base / rel_path
        result.append(
            CapabilityRef(
                name=str(defn["name"]),
                path=rel_path,
                roles=list(defn.get("roles", [])),  # type: ignore[arg-type]
                stages=list(defn.get("stages", [])),  # type: ignore[arg-type]
                purpose=str(defn.get("purpose", "")),
                summary=str(defn.get("summary", "")),
                available=full_path.exists(),
            )
        )
    return result


def capabilities_for_role(
    role_id: str,
    stage: str,
    root: Path | None = None,
) -> list[CapabilityRef]:
    """返回某角色在某阶段可用的能力引用。"""
    all_caps = resolve_capabilities(root)
    return [
        cap
        for cap in all_caps
        if cap.available and role_id in cap.roles and stage in cap.stages
    ]


def build_capability_summaries(
    role_id: str,
    stage: str,
    root: Path | None = None,
) -> str:
    """构建注入 prompt 的能力摘要文本。"""
    caps = capabilities_for_role(role_id, stage, root)
    if not caps:
        return ""

    is_worker = role_id.endswith("_worker")
    lines = ["可用能力资源："]
    for cap in caps:
        if is_worker:
            lines.append(
                f"- [{cap.name}] {cap.purpose}\n"
                f"  路径：{cap.path}\n"
                f"  说明：{cap.summary}"
            )
        else:
            lines.append(f"- [{cap.name}] {cap.purpose} → {cap.path}")
    return "\n".join(lines)
