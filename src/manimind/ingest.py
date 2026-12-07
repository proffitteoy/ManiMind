"""输入摄取：支持文本/Markdown/PDF，支持多文档角色过滤。"""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import logging
import re
from pathlib import Path
from threading import get_ident
from typing import Any

from .artifact_store import write_role_output
from .runtime_store import log_progress
from .task_board import complete_task
from .models import ProjectPlan, SourceBundle


@dataclass(slots=True)
class SourceDocument:
    path: str
    kind: str
    text: str
    warning: str | None = None
    doc_role: str = "raw_material"
    consumer_roles: list[str] = field(default_factory=list)
    title: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "kind": self.kind,
            "text_length": len(self.text),
            "warning": self.warning,
            "doc_role": self.doc_role,
            "consumer_roles": self.consumer_roles,
            "title": self.title,
        }


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return path.read_text(encoding="utf-8", errors="ignore")


def _read_pdf(path: Path) -> tuple[str, str | None]:
    try:
        from pypdf import PdfReader  # type: ignore
    except Exception:
        return "", "missing_pypdf_dependency"

    # pypdf preserves unknown escape sequences but logs each occurrence. Keep
    # their counts in one diagnostic; leave other warnings and errors visible.
    logger = logging.getLogger("pypdf.generic._utils")
    thread_id = get_ident()
    escapes: dict[str, int] = {}

    def collect_escape(record: logging.LogRecord) -> bool:
        message = record.getMessage()
        if (record.thread == thread_id and record.levelno == logging.WARNING
                and message.startswith("Unexpected escaped string: ")):
            escapes[message] = escapes.get(message, 0) + 1
            return False
        return True

    logger.addFilter(collect_escape)
    try:
        reader = PdfReader(str(path))
        chunks: list[str] = []
        for page in reader.pages:
            content = page.extract_text() or ""
            if content.strip():
                chunks.append(content)
        return "\n\n".join(chunks), None
    except Exception as exc:
        return "", f"pdf_extract_failed:{type(exc).__name__}"
    finally:
        logger.removeFilter(collect_escape)
        if escapes:
            logging.getLogger(__name__).warning(
                "PDF 转义兼容提示 · %s · %s", path.name,
                "; ".join(f"{message} (x{count})" for message, count in escapes.items()),
            )


def _guess_kind(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        return "pdf"
    if suffix in {".md", ".markdown"}:
        return "markdown"
    if suffix in {".txt", ".text"}:
        return "text"
    return "unknown"


def load_source_documents(
    bundle: SourceBundle,
    base_dir: Path | None = None,
) -> list[SourceDocument]:
    if bundle.documents:
        return load_multi_documents(bundle, base_dir)
    root = base_dir or Path.cwd()
    raw_paths = [bundle.paper_path, *bundle.note_paths]
    docs: list[SourceDocument] = []

    for raw in raw_paths:
        if not raw:
            continue
        path = Path(raw)
        if not path.is_absolute():
            path = root / path
        kind = _guess_kind(path)
        if not path.exists():
            docs.append(
                SourceDocument(
                    path=str(path),
                    kind=kind,
                    text="",
                    warning="source_not_found",
                )
            )
            continue

        if kind == "pdf":
            text, warning = _read_pdf(path)
        else:
            text = _read_text(path)
            warning = None

        docs.append(
            SourceDocument(
                path=str(path),
                kind=kind,
                text=text,
                warning=warning,
            )
        )
    return docs


def concatenate_documents(docs: list[SourceDocument]) -> str:
    parts: list[str] = []
    for item in docs:
        if not item.text.strip():
            continue
        parts.append(f"# source:{item.path}\n{item.text}")
    return "\n\n".join(parts)


def load_multi_documents(
    bundle: SourceBundle,
    base_dir: Path | None = None,
) -> list[SourceDocument]:
    """加载多文档输入，向后兼容旧格式。

    如果 bundle.documents 非空，优先使用新格式；
    否则回退到 paper_path + note_paths 的旧格式。
    """
    if not bundle.documents:
        return load_source_documents(bundle, base_dir)

    root = base_dir or Path.cwd()
    docs: list[SourceDocument] = []

    for input_doc in bundle.documents:
        path = Path(input_doc.path)
        if not path.is_absolute():
            path = root / path
        kind = _guess_kind(path)

        if not path.exists():
            docs.append(
                SourceDocument(
                    path=str(path),
                    kind=kind,
                    text="",
                    warning="source_not_found",
                    doc_role=input_doc.role.value,
                    consumer_roles=input_doc.consumer_roles,
                    title=input_doc.title,
                )
            )
            continue

        if kind == "pdf":
            text, warning = _read_pdf(path)
        else:
            text = _read_text(path)
            warning = None

        docs.append(
            SourceDocument(
                path=str(path),
                kind=kind,
                text=text,
                warning=warning,
                doc_role=input_doc.role.value,
                consumer_roles=input_doc.consumer_roles,
                title=input_doc.title,
            )
        )

    return docs


def production_brief(docs: list[SourceDocument]) -> list[dict[str, Any]]:
    """User priorities are instructions for production, never scientific evidence."""
    return [{"path": d.path, "role": d.doc_role, "text": d.text,
             "start_char": 0, "end_char": len(d.text)} for d in docs
            if d.doc_role in {"focus_points", "arrangement_guide"}]


def documents_for_role(
    docs: list[SourceDocument],
    role_id: str,
) -> list[SourceDocument]:
    """按角色过滤文档。

    规则：
    - leader 角色可以看到所有文档
    - 如果文档的 consumer_roles 为空，所有角色都可以看到
    - 否则只有在 consumer_roles 列表中的角色可以看到
    """
    if role_id == "lead":
        return docs

    return [
        doc
        for doc in docs
        if not doc.consumer_roles or role_id in doc.consumer_roles
    ]


def extract_formulas(text: str) -> list[str]:
    from .manuscript import math_spans
    return [span['formula'].strip() for span in math_spans(text)]


def _clean_glossary_candidate(value: str) -> str:
    candidate = re.sub(r"\s+", " ", value).strip("：:;；,.，。[]()（）{}\"'“”`")
    if len(candidate) < 2 or len(candidate) > 40:
        return ""
    if any(token in candidate for token in ("$$", "\\", "->", "=>")):
        return ""
    return candidate


def _extract_glossary_seeds(source_text: str) -> list[str]:
    candidates: list[str] = []
    normalized = source_text.replace("\r\n", "\n")

    for line in normalized.splitlines():
        if line.lstrip().startswith("###"):
            heading = _clean_glossary_candidate(line.lstrip("# ").strip())
            if heading:
                candidates.append(heading)

    patterns = [
        r"[“\"]([^“”\"\n]{2,40})[”\"]",
        r"\[\[([^\]#]{2,40})(?:#[^\]]*)?\]\]",
        r"\*\*([^*\n]{2,40})\*\*",
    ]
    for pattern in patterns:
        for match in re.findall(pattern, normalized):
            candidate = _clean_glossary_candidate(match)
            if candidate:
                candidates.append(candidate)

    deduped: list[str] = []
    seen: set[str] = set()
    for item in candidates:
        key = item.replace(" ", "").lower()
        if key in seen:
            continue
        seen.add(key)
        deduped.append(item)
        if len(deduped) >= 12:
            break
    return deduped


def document_payloads(docs: list[Any]) -> list[dict[str, Any]]:
    payloads: list[dict[str, Any]] = []
    for item in docs:
        text = getattr(item, "text", "") or ""
        excerpt = text[:200000]
        payloads.append(
            {
                "path": getattr(item, "path", ""),
                "doc_role": getattr(item, 'doc_role', 'raw_material'),
                "consumer_roles": getattr(item, 'consumer_roles', []),
                "kind": getattr(item, "kind", ""),
                "warning": getattr(item, "warning", None),
                "excerpt": excerpt,
                "source_chars": len(text),
                "excerpt_truncated": len(excerpt) < len(text),
            }
        )
    return payloads


def load_source_context(plan: ProjectPlan, *, persist: bool = True) -> dict[str, Any]:
    from dataclasses import asdict
    from .execution_control import digest
    paths = plan.source_bundle.source_paths()
    identity = {'files':{str(p):hashlib.sha256(Path(p).read_bytes()).hexdigest() for p in paths},
                'documents':[d.to_dict() for d in plan.source_bundle.documents],
                'extractor':hashlib.sha256(Path(__file__).with_name('ingest.py').read_bytes()).hexdigest()}
    import importlib.metadata
    try:
        identity['pdf_runtime']=importlib.metadata.version('pypdf')
    except importlib.metadata.PackageNotFoundError:
        identity['pdf_runtime']=None
    cache = Path(plan.runtime_layout.project_context_dir).parent.parent/'cache/source-text'/f'{digest(identity)}.json'
    try:
        cached=json.loads(cache.read_text(encoding='utf-8')) if cache.exists() else {}
    except (OSError,json.JSONDecodeError):
        cached={}
    if not isinstance(cached,dict):cached={}
    if cached.get('identity')==identity and cached.get('extraction_sha256')==digest(cached.get('documents')):
        docs = [SourceDocument(**row) for row in cached['documents']]
    else:
        docs = load_source_documents(plan.source_bundle, base_dir=Path.cwd())
        from .runtime_store import _write_json
        rows=[asdict(doc) for doc in docs]
        if persist:
            _write_json(cache,{'identity':identity,'documents':rows,'extraction_sha256':digest(rows)})
    source_text = concatenate_documents(docs)
    source_excerpt = source_text[:12000] if source_text else ""
    return {
        "docs": docs,
        "source_text": source_text,
        "source_excerpt": source_excerpt,
        "seed_formulas": extract_formulas(source_text),
        "seed_glossary": _extract_glossary_seeds(source_text),
    }


def source_chunks(plan: ProjectPlan, *, persist: bool = True) -> list[dict]:
    """Cover every source character once, preserving reproducible offsets."""
    chunks = []
    for doc in load_source_context(plan, persist=persist)['docs']:
        start = 0
        while start < len(doc.text) or (not doc.text and start==0):
            low, high = start, len(doc.text)
            while low < high:
                middle = (low+high+1)//2
                if len(doc.text[start:middle].encode('utf-8')) <= 72000:
                    low=middle
                else:
                    high=middle-1
            end = low
            if end < len(doc.text):
                paragraph=doc.text.rfind('\n',start,end)
                if paragraph > start+(end-start)*.7:
                    end=paragraph+1
            text=doc.text[start:end]
            chunks.append({**doc.to_dict(),'excerpt':text,'source_chars':len(doc.text),
                           'start_char':start,'end_char':end,'excerpt_truncated':False,
                           'source_sha256':hashlib.sha256(doc.text.encode()).hexdigest()})
            if not doc.text:
                break
            start=end
    return chunks


def relevant_documents(plan: ProjectPlan, candidate: Any, max_bytes: int = 72000) -> list[dict]:
    """Deterministic source windows with offsets; incomplete coverage is explicit."""
    query=json.dumps(candidate,ensure_ascii=False)
    terms=set(re.findall(r'[A-Za-z][A-Za-z0-9_-]{2,}',query.lower()))
    for phrase in re.findall(r'[\u3400-\u9fff]+',query):
        terms.update(phrase[i:i+2] for i in range(len(phrase)-1))
    documents=load_source_context(plan)['docs']
    result=[]
    allowance=max_bytes//max(1,len(documents))
    for doc in documents:
        windows=[]
        for start in range(0,len(doc.text),2500):
            text=doc.text[start:start+2500]
            score=sum(min(3,text.lower().count(term)) for term in terms)
            windows.append((score,start,text))
        picked=[];used=0
        for score,start,text in sorted(windows,key=lambda row:(-row[0],row[1])):
            size=len(text.encode())
            if used+size>allowance:
                continue
            picked.append((start,text));used+=size
        result.append({**doc.to_dict(),'source_chars':len(doc.text),
            'source_sha256':hashlib.sha256(doc.text.encode()).hexdigest(),
            'windows':[{'start_char':start,'end_char':start+len(text)}
                       for start,text in sorted(picked)],
            'excerpt':'\n\n'.join(text for _,text in sorted(picked)),
            'excerpt_truncated':used<len(doc.text.encode()),
            'coverage':'selected source windows; mark missing rather than approve claims requiring unseen material'})
    return result


def run_ingest_stage(
    *,
    plan: ProjectPlan,
    session_id: str,
) -> dict[str, Any]:
    bundle = load_source_context(plan)
    docs = bundle["docs"]
    source_text = bundle["source_text"]
    log_progress(
        session_id,
        "ingest",
        f"loaded_docs={len(docs)} source_chars={len(source_text)}",
    )
    ingest_payload = {
        "source_bundle": plan.source_bundle.to_dict(),
        "documents": [item.to_dict() for item in docs],
        "note": "ingest complete",
    }
    write_role_output(
        plan=plan,
        session_id=session_id,
        role_id="lead",
        key=f"{plan.project_id}.session.handoff",
        payload={
            "project_id": plan.project_id,
            "stage": "ingest",
            "handoff": ingest_payload,
        },
    )
    complete_task(plan, session_id, "ingest.sources", "lead")
    log_progress(session_id, "ingest", "ingest.sources completed")
    return {
        "source_excerpt": bundle["source_excerpt"],
        "seed_formulas": bundle["seed_formulas"],
        "seed_glossary": bundle["seed_glossary"],
        "documents": document_payloads(docs),
    }
