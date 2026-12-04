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
        "rel_path": "src/manimind/ingest.py",
        "roles": ["lead", "explorer"],
        "stages": ["ingest", "summarize"],
        "purpose": "PDF text ingestion with pypdf",
        "summary": "src/manimind/ingest.py",
    },
    {
        "name": "html_animation_skill",
        "rel_path": "resources/skills/html-animation",
        "roles": ["explorer", "planner", "coordinator", "html_worker"],
        "stages": ["summarize", "plan", "dispatch"],
        "purpose": "HTML template and motion patterns for intro/bridge/explainer segments",
        "summary": "resources/skills/html-animation",
    },
    {
        "name": "manim_skill",
        "rel_path": "resources/skills/manim",
        "roles": ["explorer", "planner", "coordinator", "manim_worker"],
        "stages": ["summarize", "plan", "dispatch"],
        "purpose": "Manim math animation generation and repair",
        "summary": "resources/skills/manim",
    },
    {
        "name": "paper_research_skill",
        "rel_path": "src/manimind/contracts/explorer_output.json",
        "roles": ["lead", "explorer"],
        "stages": ["ingest", "summarize"],
        "purpose": "论文阅读、原文证据与事实整理",
        "summary": "src/manimind/contracts/explorer_output.json",
    },
    {
        "name": "narrative_planning_skill",
        "rel_path": "src/manimind/contracts/planner_output.json",
        "roles": ["planner"],
        "stages": ["plan"],
        "purpose": "讲解顺序、必要背景与内容取舍",
        "summary": "src/manimind/contracts/planner_output.json",
    },
    {
        "name": "humanizer_skill",
        "rel_path": "resources/skills/mathematician-humanizer/SOURCE.json",
        "roles": ["lead", "coordinator", "reviewer"],
        "stages": ["summarize", "plan"],
        "purpose": "数学理解与中文讲稿写作编辑",
        "summary": "resources/skills/mathematician-humanizer/SOURCE.json",
    },
    {
        "name": "speech_production_skill",
        "rel_path": "src/manimind/stages/audio.py",
        "roles": ["coordinator", "reviewer"],
        "stages": ["plan", "review"],
        "purpose": "口播转换、独立读法审核与整轨配音检查",
        "summary": "src/manimind/stages/audio.py",
    },
    {
        "name": "storyboard_skill",
        "rel_path": "src/manimind/stages/storyboard.py",
        "roles": ["coordinator"],
        "stages": ["plan", "dispatch"],
        "purpose": "锁定音轨后的分镜、媒介与镜头衔接",
        "summary": "src/manimind/stages/storyboard.py",
    },
    {
        "name": "svg_animation_skill",
        "rel_path": "src/manimind/contracts/svg_worker_output.json",
        "roles": ["svg_worker"],
        "stages": ["dispatch"],
        "purpose": "单文件SVG关系图与动效",
        "summary": "src/manimind/contracts/svg_worker_output.json",
    },
    {
        "name": "production_review_skill",
        "rel_path": "src/manimind/contracts/reviewer_output.json",
        "roles": ["reviewer"],
        "stages": ["plan", "review"],
        "purpose": "正文、分镜及实际媒体的分阶段审核",
        "summary": "src/manimind/contracts/reviewer_output.json",
    },
    {
        "name": "delivery_skill",
        "rel_path": "src/manimind/post_produce.py",
        "roles": ["lead", "reviewer"],
        "stages": ["review", "post_produce"],
        "purpose": "审阅片、正式交付与有范围的恢复",
        "summary": "src/manimind/post_produce.py",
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
