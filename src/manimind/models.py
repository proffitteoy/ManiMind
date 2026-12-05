"""ManiMind 核心数据模型定义。"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any


class PipelineStage(str, Enum):
    PRESTART = "prestart"
    INGEST = "ingest"
    SUMMARIZE = "summarize"
    PLAN = "plan"
    DISPATCH = "dispatch"
    REVIEW = "review"
    POST_PRODUCE = "post_produce"
    PACKAGE = "package"
    DONE = "done"
    BLOCKED = "blocked"


class ContextScope(str, Enum):
    LONG_TERM = "long_term"
    SHORT_TERM = "short_term"


class AgentMode(str, Enum):
    READ_ONLY = "read_only"
    STRUCTURED_WRITE = "structured_write"
    VERIFY_ONLY = "verify_only"


class SegmentModality(str, Enum):
    HTML = "html"
    MANIM = "manim"
    HYBRID = "hybrid"
    SVG = "svg"


class WorkerKind(str, Enum):
    HTML = "html"
    MANIM = "manim"
    SVG = "svg"
    REVIEW = "review"


class TaskStatus(str, Enum):
    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"


class FailureCategory(str, Enum):
    REQUEST_LIMIT = 'request_limit'
    REQUEST_BUDGET = 'request_budget'
    REQUEST_AUTH = 'request_auth'
    REQUEST_UNKNOWN = 'request_unknown'
    OUTPUT_TRUNCATED = 'output_truncated'
    RATE_LIMITED = 'rate_limited'
    INPUT_MISSING = "input_missing"
    PDF_EXTRACT_FAILED = "pdf_extract_failed"
    LLM_JSON_INVALID = "llm_json_invalid"
    SCHEMA_VALIDATION_FAILED = "schema_validation_failed"
    WORKER_OUTPUT_INVALID = "worker_output_invalid"
    HTML_RENDER_FAILED = "html_render_failed"
    MANIM_LATEX_ERROR = "manim_latex_error"
    MANIM_SYNTAX_ERROR = "manim_syntax_error"
    FFMPEG_MERGE_FAILED = "ffmpeg_merge_failed"
    AUDIO_VIDEO_DURATION_MISMATCH = "audio_video_duration_mismatch"
    REVIEW_NOT_COMPLETED = "review_not_completed"
    MISSING_REQUIRED_OUTPUTS = "missing_required_outputs"
    TTS_SYNTHESIS_FAILED = "tts_synthesis_failed"
    TIMEOUT = "timeout"
    UNKNOWN = "unknown"


class EventType(str, Enum):
    PLAN_SNAPSHOT = "plan_snapshot"
    DISPATCH_CONTEXT_PACK = "dispatch.context_pack"
    WORKER_PROGRESS = "worker.progress"
    WORKER_BLOCKER = "worker.blocker"
    WORKER_RESULT = "worker.result"
    REVIEW_DRAFT = "review.draft"
    REVIEW_RETURN = "review.return"
    REVIEW_DECISION = "review.decision"
    LEADER_COMMIT = "leader.commit"
    STAGE_CHANGED = "stage.changed"


class InputDocRole(str, Enum):
    RAW_MATERIAL = "raw_material"
    FOCUS_POINTS = "focus_points"
    ARRANGEMENT_GUIDE = "arrangement_guide"
    REFERENCE = "reference"
    STYLE_EXAMPLE = "style_example"


@dataclass(slots=True)
class InputDocument:
    path: str
    role: InputDocRole = InputDocRole.RAW_MATERIAL
    title: str = ""
    consumer_roles: list[str] = field(default_factory=list)
    notes: str = ""

    def __post_init__(self) -> None:
        self.role = InputDocRole(self.role)

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "role": self.role.value,
            "title": self.title,
            "consumer_roles": self.consumer_roles,
            "notes": self.notes,
        }


@dataclass(slots=True)
class SourceBundle:
    paper_path: str = ""
    note_paths: list[str] = field(default_factory=list)
    audience: str = "大众观众"
    style_refs: list[str] = field(default_factory=list)
    documents: list[InputDocument] = field(default_factory=list)
    creative_brief: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.creative_brief, dict):
            raise ValueError('creative_brief_must_be_object')
        if self.creative_brief:
            for name in ('central_question', 'communication_goal'):
                if not isinstance(self.creative_brief.get(name), str) or not self.creative_brief[name].strip():
                    raise ValueError('creative_brief_required:' + name)
        self.documents = [InputDocument(**item) if isinstance(item, dict) else item
                          for item in self.documents]

    def source_paths(self) -> list[str]:
        """Explicit documents are authoritative; empty legacy paths are not files."""
        paths = [d.path for d in self.documents] if self.documents else [self.paper_path, *self.note_paths]
        return list(dict.fromkeys(p for p in paths if p))

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["documents"] = [doc.to_dict() for doc in self.documents]
        if not self.creative_brief:
            d.pop('creative_brief')
        return d


@dataclass(slots=True)
class ContextRecord:
    key: str
    scope: ContextScope
    summary: str
    writer_role: str = "lead"
    consumer_roles: list[str] = field(default_factory=list)
    lifecycle: str = "project"
    invalidation_rule: str = "never"
    source_ids: list[str] = field(default_factory=list)
    sticky: bool = False

    def __post_init__(self) -> None:
        self.scope = ContextScope(self.scope)
        for name in ('key', 'summary', 'writer_role', 'invalidation_rule'):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f'context_metadata_required:{name}')
        if (not isinstance(self.consumer_roles, list) or not self.consumer_roles
                or any(not isinstance(role, str) or not role.strip() for role in self.consumer_roles)):
            raise ValueError('context_metadata_required:consumer_roles')
        expected = 'project' if self.scope == ContextScope.LONG_TERM else 'session'
        if self.lifecycle != expected:
            raise ValueError(f'context_scope_lifecycle_mismatch:{self.key}:{expected}')

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class SegmentSpec:
    id: str
    title: str
    goal: str
    narration: str
    modality: SegmentModality = SegmentModality.HYBRID
    formulas: list[str] = field(default_factory=list)
    html_motion_notes: list[str] = field(default_factory=list)
    requires_svg_motion: bool = False
    estimated_seconds: int = 20

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class WorkerTask:
    worker: WorkerKind
    segment_id: str
    objective: str
    input_context_keys: list[str] = field(default_factory=list)
    long_term_outputs: list[str] = field(default_factory=list)
    short_term_outputs: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class ShotSpec:
    """A visual task references text and measured audio, never owns narration."""
    shot_id: str
    text_spans: list[dict[str, int]]
    start_sample: int
    end_sample: int
    renderer: str
    title: str = ''
    visual_beats: list[dict] = field(default_factory=list)
    formula_refs: list[str] = field(default_factory=list)

    def validate(self, text: str, sample_count: int) -> None:
        if self.renderer not in {'html', 'manim', 'svg'} or not isinstance(self.shot_id,str) or not self.shot_id:
            raise ValueError('invalid_shot_renderer_or_id')
        if (type(self.start_sample) is not int or type(self.end_sample) is not int
                or not 0 <= self.start_sample < self.end_sample <= sample_count):
            raise ValueError('invalid_shot_sample_range')
        if not isinstance(self.text_spans,list) or not self.text_spans or any(not isinstance(s,dict) for s in self.text_spans):
            raise ValueError('shot_text_reference_required')
        if (not isinstance(self.visual_beats,list) or any(not isinstance(b,dict) for b in self.visual_beats)
                or not isinstance(self.formula_refs,list) or any(not isinstance(f,str) for f in self.formula_refs)):
            raise ValueError('invalid_shot_beats_or_formula_references')
        for span in self.text_spans:
            if (type(span.get('start_char')) is not int or type(span.get('end_char')) is not int
                    or not 0 <= span['start_char'] < span['end_char'] <= len(text)):
                raise ValueError('invalid_shot_text_span')
        from .manuscript import math_spans
        formulas = math_spans(text, strict=True)
        if any(formula['start_char'] < span[key] < formula['end_char']
               for span in self.text_spans for key in ('start_char','end_char') for formula in formulas):
            raise ValueError('shot_text_splits_formula:'+self.shot_id)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class ReviewCheckpoint:
    name: str
    stage: PipelineStage
    required_inputs: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class AgentProfile:
    id: str
    mode: AgentMode
    responsibility: str
    allowed_stages: list[PipelineStage] = field(default_factory=list)
    required_inputs: list[str] = field(default_factory=list)
    owned_outputs: list[str] = field(default_factory=list)
    output_contract: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "mode": self.mode.value,
            "responsibility": self.responsibility,
            "allowed_stages": [stage.value for stage in self.allowed_stages],
            "required_inputs": self.required_inputs,
            "owned_outputs": self.owned_outputs,
            "output_contract": self.output_contract,
        }


@dataclass(slots=True)
class ExecutionTask:
    id: str
    subject: str
    owner_role: str
    active_form: str
    stage: PipelineStage
    status: TaskStatus = TaskStatus.PENDING
    blocked_reason: str | None = None
    blocked_at: str | None = None
    last_progress: str | None = None
    last_progress_at: str | None = None
    blocked_by: list[str] = field(default_factory=list)
    blocks: list[str] = field(default_factory=list)
    required_outputs: list[str] = field(default_factory=list)
    verification_required: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "subject": self.subject,
            "owner_role": self.owner_role,
            "active_form": self.active_form,
            "stage": self.stage.value,
            "status": self.status.value,
            "blocked_reason": self.blocked_reason,
            "blocked_at": self.blocked_at,
            "last_progress": self.last_progress,
            "last_progress_at": self.last_progress_at,
            "blocked_by": self.blocked_by,
            "blocks": self.blocks,
            "required_outputs": self.required_outputs,
            "verification_required": self.verification_required,
        }


@dataclass(slots=True)
class RuntimeLayout:
    project_context_dir: str
    session_context_root: str
    output_dir: str
    bootstrap_report: str
    doctor_report: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class ProjectPlan:
    project_id: str
    title: str
    source_bundle: SourceBundle
    stages: list[PipelineStage]
    segments: list[SegmentSpec]
    tasks: list[WorkerTask]
    contexts: list[ContextRecord]
    review_checkpoints: list[ReviewCheckpoint]
    agent_profiles: list[AgentProfile]
    execution_tasks: list[ExecutionTask]
    runtime_layout: RuntimeLayout
    current_stage: PipelineStage = PipelineStage.PRESTART
    speech_policy: dict[str, str] = field(default_factory=lambda: {"math_language": "zh-CN"})
    # Explicit, ephemeral bridge for a running graph node. The coordinator
    # installs it; legacy adapters/ledger consume it; it is cleared on exit
    # and is deliberately absent from to_dict()/project checkpoints.
    production_context: dict[str, Any] | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if (not isinstance(self.speech_policy, dict) or set(self.speech_policy) != {"math_language"}
                or not isinstance(self.speech_policy["math_language"], str)
                or self.speech_policy["math_language"] not in {"zh-CN", "en-US"}):
            raise ValueError("invalid_speech_policy:math_language must be zh-CN or en-US")
        self.speech_policy = dict(self.speech_policy)

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_id": self.project_id,
            "title": self.title,
            "source_bundle": self.source_bundle.to_dict(),
            "speech_policy": dict(self.speech_policy),
            "stages": [stage.value for stage in self.stages],
            "segments": [segment.to_dict() for segment in self.segments],
            "tasks": [task.to_dict() for task in self.tasks],
            "contexts": [context.to_dict() for context in self.contexts],
            "review_checkpoints": [
                checkpoint.to_dict() for checkpoint in self.review_checkpoints
            ],
            "agent_profiles": [
                profile.to_dict() for profile in self.agent_profiles
            ],
            "execution_tasks": [
                task.to_dict() for task in self.execution_tasks
            ],
            "runtime_layout": self.runtime_layout.to_dict(),
            "current_stage": self.current_stage.value,
        }
