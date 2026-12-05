"""Written Markdown stays immutable; derived views retain source offsets.

Math delimiters are scanned before Markdown syntax so TeX commands, underscores,
line breaks and Chinese labels remain one protected source span.
"""
from __future__ import annotations

import re


def code_spans(text: str) -> list[tuple[int, int]]:
    spans = []
    fence = None
    offset = 0
    for line in text.splitlines(keepends=True):
        match = re.match(r' {0,3}(`{3,}|~{3,})(.*)', line)
        if fence:
            if match and match[1][0] == fence[0] and len(match[1]) >= fence[1] and not match[2].strip():
                spans.append((fence[2], offset + len(line)))
                fence = None
        elif match:
            fence = (match[1][0], len(match[1]), offset)
        offset += len(line)
    if fence:
        spans.append((fence[2], len(text)))
    masked = list(text)
    for start, end in spans:
        masked[start:end] = ' ' * (end-start)
    for match in re.finditer(r'(`+)(?!`)([\s\S]*?)(?<!`)\1(?!`)', ''.join(masked)):
        spans.append(match.span())
    return sorted(spans)


def math_spans(text: str, *, strict: bool = False) -> list[dict]:
    """All four explicit delimiters, in order, excluding escaped/code literals."""
    excluded = sorted(code_spans(text) + [match.span() for match in re.finditer(
        r'\]\((?:[^()\n]|\([^()\n]*\))*\)', text)])
    spans, index, code_index = [], 0, 0
    def escaped(pos):
        start = pos
        while start and text[start-1] == '\\':
            start -= 1
        return (pos-start) % 2 == 1
    while index < len(text):
        while code_index < len(excluded) and excluded[code_index][1] <= index:
            code_index += 1
        if code_index < len(excluded) and excluded[code_index][0] <= index:
            index = excluded[code_index][1]
            continue
        opener = next((s for s in ('$$', r'\[', r'\(', '$') if text.startswith(s, index)), None)
        if not opener or escaped(index):
            index += 1
            continue
        closer = {r'\[': r'\]', r'\(': r'\)'}.get(opener, opener)
        end = index + len(opener)
        while True:
            end = text.find(closer, end)
            if end < 0:
                if strict:
                    raise ValueError(f'manuscript_unclosed_math:{index}:{opener}')
                break
            if not escaped(end):
                break
            end += len(closer)
        if end < 0:
            index += len(opener)
            continue
        stop = end + len(closer)
        formula = text[index+len(opener):end]
        if formula.strip():
            spans.append({'start_char': index, 'end_char': stop, 'written': text[index:stop],
                          'formula': formula, 'display': opener in ('$$', r'\[')})
        elif strict:
            raise ValueError(f'manuscript_empty_math:{index}')
        index = stop
    return spans


def markdown_replacements(text: str) -> list[dict]:
    """Remove presentation syntax only; keep prose, link labels and code text.

    These local edits are separate from model-authored pronunciation edits. No
    model may delete a heading, formula or other manuscript content as markup.
    """
    masked = list(text)
    formulas = math_spans(text)
    for span in formulas:
        a, b = span['start_char'], span['end_char']
        masked[a:b] = '\0' * (b-a)
    edits = []
    def remove(start, end, spoken=''):
        if start < end:
            if any(start < span['end_char'] and end > span['start_char'] for span in formulas):
                raise ValueError('markdown_markup_overlaps_formula')
            edits.append({'start_char': start, 'end_char': end, 'written': text[start:end],
                          'spoken': spoken, 'kind': 'markdown'})
            masked[start:end] = ' ' * (end-start)
    for start, end in code_spans(text):
        raw = text[start:end]
        fence = re.match(r' {0,3}(`{3,}|~{3,})[^\n]*(?:\n|$)', raw)
        if fence:
            remove(start, start+fence.end())
            closing = re.search(r'(?m)^ {0,3}'+re.escape(fence[1][0])+'{'+str(len(fence[1]))+r',}[ \t]*\r?\n?\Z', raw)
            if closing and closing.start() >= fence.end():
                remove(start+closing.start(), end)
        else:
            size = len(raw)-len(raw.lstrip('`'))
            remove(start, start+size)
            remove(end-size, end)
        # Code contents are literal, never Markdown emphasis or links.
        masked[start:end] = '\0' * (end-start)
    for match in re.finditer(r'\\(["#&\'()*+\-./<=>?@\[\]^_`{|}~])', ''.join(masked)):
        preceding = len(text[:match.start()])-len(text[:match.start()].rstrip('\\'))
        if preceding % 2 == 0:
            remove(match.start(), match.start()+1)
            masked[match.start()+1] = '\0'
    patterns = [
        r'(?m)^ {0,3}(?:\#{1,6}[ \t]+|(?:>[ \t]*)+|(?:[-+*]|\d+[.)])[ \t]+)',
        r'(?m)[ \t]+\#+[ \t]*(?=\r?$)',
        r'(?m)^ {0,3}(?:={3,}|-{3,}|(?:\*[ \t]*){3,}|(?:_[ \t]*){3,})[ \t]*(?=\r?$)',
    ]
    for pattern in patterns:
        for match in re.finditer(pattern, ''.join(masked)):
            remove(*match.span())
    # Inline links/images retain their label/alt text, never the destination.
    for match in re.finditer(r'!?\[([^\]\n]*)\]\((?:[^()\n]|\([^()\n]*\))*\)', ''.join(masked)):
        remove(match.start(), match.start(1))
        remove(match.end(1), match.end())
    for marker in ('**', '__', '~~', '*', '_'):
        pattern = re.escape(marker)+r'(?=\S)(.+?)(?<=\S)'+re.escape(marker)
        for match in re.finditer(pattern, ''.join(masked)):
            if marker.startswith('_') and ((match.start() and text[match.start()-1].isalnum())
                    or (match.end() < len(text) and text[match.end()].isalnum())):
                continue
            remove(match.start(), match.start()+len(marker))
            remove(match.end()-len(marker), match.end())
    return sorted(edits, key=lambda row: row['start_char'])


def markdown_text(text: str) -> str:
    for item in reversed(markdown_replacements(text)):
        text = text[:item['start_char']]+item['spoken']+text[item['end_char']:]
    return text


def written_runs(text: str) -> list[dict]:
    """Subtitle/display runs: prose without markup and intact TeX atoms."""
    edits = markdown_replacements(text)
    def prose(start, end):
        value = text[start:end]
        for item in reversed(edits):
            a, b = item['start_char'], item['end_char']
            if start <= a < b <= end:
                value = value[:a-start]+item['spoken']+value[b-start:]
        return {'text': value}
    runs, cursor = [], 0
    for span in math_spans(text):
        if cursor < span['start_char']:
            runs.append(prose(cursor, span['start_char']))
        runs.append({key: span[key] for key in ('written', 'formula', 'display')})
        runs[-1]['text'] = runs[-1].pop('written')
        cursor = span['end_char']
    if cursor < len(text):
        runs.append(prose(cursor, len(text)))
    return runs


def paragraph_parts(text: str) -> list[str]:
    """Lossless paragraph cuts; no cut may fall inside math or code."""
    protected = code_spans(text) + [(s['start_char'], s['end_char']) for s in math_spans(text, strict=True)]
    cuts = [m.end() for m in re.finditer(r'\r?\n[ \t]*(?:\r?\n)+', text)
            if not any(a < m.end() < b for a, b in protected)]
    parts, start = [], 0
    for stop in [*cuts, len(text)]:
        part = text[start:stop]
        if part.strip():
            if parts and re.fullmatch(r'(?:[ \t]*\#{1,6}[^\n]*\r?\n|\s)+', parts[-1]):
                parts[-1] += part
            else:
                parts.append(part)
        elif parts:
            parts[-1] += part
        elif stop < len(text):
            continue
        start = stop
    return parts


def parser_fingerprint() -> str:
    """Bind reading/segmentation rules independently of the HTML viewer."""
    import hashlib
    from inspect import getsource
    return hashlib.sha256(''.join(getsource(func) for func in
        (code_spans, math_spans, markdown_replacements, paragraph_parts)).encode()).hexdigest()
