---
name: pdf-ingest
description: Read PDF inputs through ManiMind's existing text ingestion and report extraction limits.
---

# PDF inputs for ManiMind

This is an original ManiMind workflow note. The implementation is
`src/manimind/ingest.py`; this directory contains instructions, not a PDF toolkit.

## Read the input

1. Use the manifest's `source_bundle.documents` to identify each file and its
   role. If no documents are specified, ingestion uses `paper_path` and
   `note_paths`. Paths are resolved from the repository working directory.
2. Install the optional PDF dependency with `python -m pip install -e ".[pdf]"`.
   The existing reader uses `pypdf.PdfReader` and joins nonempty page text in order.
   UTF-8 Markdown and plain text are also accepted without the PDF extra.
3. Preserve the source document ID, text ranges and extraction warnings when
   reporting findings. Distinguish the paper's claims from notes and your own
   mathematical reconstruction. Follow
   `resources/skills/paper-research/SKILL.md` for research outputs.

## Check the limits

Missing `pypdf` produces `missing_pypdf_dependency`; PDF read failures produce
`pdf_extract_failed:<exception type>`. Empty output does not establish that a
paper is empty or has been read. Scanned pages need separately prepared OCR or
transcription; the current pipeline does not perform PDF OCR. Equations, tables,
columns and figure labels can lose their reading order or formatting. Verify
consequential statements against the original pages and report unread sections.
Do not invent missing text, formula symbols, page coverage or confidence.

Ingestion does not edit forms, annotate pages, extract table structure or export
page images. No such helper scripts are bundled here. Frame OCR used to review
rendered video is a separate capability.

Reference: [pypdf text extraction documentation](https://pypdf.readthedocs.io/en/stable/user/extract-text.html).
