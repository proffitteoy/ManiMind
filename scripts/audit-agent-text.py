"""Inventory Markdown claims and check the repository's executable boundaries."""
from __future__ import annotations

import argparse
import ast
import csv
import hashlib
import json
from pathlib import Path
import re
import subprocess

ROOT = Path(__file__).resolve().parents[1]


def text_paths(root: Path) -> list[Path]:
    tracked = subprocess.check_output(['git', 'ls-files', '--cached', '--others', '--exclude-standard', '-z'], cwd=root).decode().split('\0')
    return sorted(root / p for p in tracked if p and (root / p).is_file() and (
        Path(p).suffix.lower() in {'.md', '.markdown', '.mdc', '.rules', '.canvas', '.txt'}
        or Path(p).name in {'.cursorrules', 'AGENT', 'AGENTS'}))


def audience(path: str) -> str:
    if 'license' in path.lower() or '/fonts/OFL-' in path or path == 'THIRD_PARTY_NOTICES.md':
        return 'legal'
    if path.startswith('inputs/'):
        return 'user-input'
    if path.startswith('docs/verification/agent-text-audit/'):
        return 'audit-evidence'
    if path.startswith('resources/prompts/') or '/SKILL' in path or '/references/' in path:
        return 'runtime-instruction' if path.startswith('resources/') else 'developer-instruction'
    if path in {'AGENTS.md', 'AGENT.md', '.cursorrules'} or path.startswith(('.cursor/', '.agents/', '.codex/')):
        return 'developer-instruction'
    if path.startswith('docs/') and path not in {'docs/getting-started.md', 'docs/README.md', 'docs/第三方整合.md'}:
        return 'architecture-spec-history'
    return 'human-reference'


def claims(source: str):
    """A claim is a prose sentence, table row, heading, or fenced example.

    Keep line ranges so that mixed paragraphs are not silently classified as one rule.
    Code examples and headings are inventory units, not assertions of behavior.
    """
    fenced, block, start = False, [], 0
    for number, line in enumerate(source.splitlines(), 1):
        if line.strip().startswith(('```', '~~~')):
            if fenced:
                yield start, number, 'example', '\n'.join(block + [line])
                block, fenced = [], False
            else:
                fenced, start, block = True, number, [line]
            continue
        if fenced:
            block.append(line)
        elif line.strip():
            kind = 'heading' if line.lstrip().startswith('#') else 'claim'
            for sentence in re.split(r'(?<=[。！？])|(?<=[.!?])\s+(?=[A-Z])', line.strip()):
                if sentence.strip() and not re.fullmatch(r'[\s|:=-]+', sentence):
                    yield number, number, kind, sentence.strip()
    if block:
        yield start, number, 'example', '\n'.join(block)


# Classification is deliberately conservative: only concrete families have an
# executable owner. Unmatched meaning is judgment, never claimed to be enforced.
FAMILIES = [
    (r'writer_role|consumer_roles|invalidation_rule|生命周期|长期.*短期|long.term|short.term',
     'models.ContextRecord; tests/test_runtime_store.py'),
    (r'production-state|Graph|checkpoint|interrupt|批准|approval|人工.*停|状态查询',
     'production_graph; tests/test_production_graph.py'),
    (r'unknown|未决|发送前|重复发送|request_task|reconcile_request|响应缓存',
     'execution_control; tests/test_request_reconciliation.py; scripts/verify-request-admission.py'),
    (r'owned_outputs|写入权限|ownership|主写入|越权',
     'ownership.ensure_role_can_write_key; tests/test_runtime_store.py'),
    (r'validate_math_spec|math_spec|visual_elements|JSON.*(字段|字符串)|合法 JSON',
     'contract_store; tests/test_contract_store.py'),
    (r'SHA|哈希|指纹|缓存.*失效|冻结.*绑定',
     'production_control.work_list; tests/test_execution_control.py'),
    (r'编排.*src/manimind|不反向导入|反向.*import|模块.*边界',
     'scripts/audit-agent-text.py:check_boundaries'),
    (r'CI|pytest|git diff --check',
     '.github/workflows/ci.yml; tests/test_agent_text_policy.py'),
    (r'runtime/projects|runtime/sessions|outputs/<|bootstrap-report|doctor-report',
     'bootstrap.build_runtime_layout; tests/test_bootstrap.py'),
]


def classify(path: str, kind: str, text: str) -> tuple[str, str, str]:
    if audience(path) in {'legal', 'user-input', 'human-reference', 'audit-evidence'}:
        return 'judgment', 'outside active instruction policy', 'retain-reference'
    if kind in {'example', 'heading'} or text in {'---'} or text.startswith(('name:', 'description:')):
        return 'restates', 'example/metadata/index; not a behavioral assertion', 'delete-from-instructions'
    for pattern, owner in FAMILIES:
        if re.search(pattern, text, re.I):
            return 'mechanical', owner, 'enforce-before-delete'
    if re.search(r'由 `|位于|入口|已实现|已删除|已退役|已通过|本轮|2026-|\d+.*tests?|当前.*模块|字段.*包括', text):
        return 'restates', 'source snapshot, not an instruction', 'delete-from-instructions'
    return 'judgment', 'meaning/quality/intent requires human or empirical review', 'ablate-before-keep'


def inventory(root: Path, output: Path) -> None:
    output.mkdir(parents=True, exist_ok=True)
    files, rows = [], []
    for path in text_paths(root):
        relative = path.relative_to(root).as_posix()
        raw = path.read_bytes()
        files.append({'path': relative, 'bytes': len(raw), 'sha256': hashlib.sha256(raw).hexdigest(),
                      'audience': audience(relative)})
        for index, (start, end, kind, sentence) in enumerate(claims(raw.decode('utf-8-sig')), 1):
            classification, owner, action = classify(relative, kind, sentence)
            rows.append({'id': f'{relative}:{start}:{index}', 'path': relative, 'start_line': start,
                         'end_line': end, 'unit': kind, 'text': sentence, 'classification': classification,
                         'owner_or_basis': owner, 'action': action})
    (output / 'files.json').write_text(json.dumps(files, ensure_ascii=False, indent=2)+'\n', encoding='utf-8')
    with (output / 'claims.csv').open('w', encoding='utf-8', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    print(json.dumps({'files': len(files), 'bytes': sum(f['bytes'] for f in files),
                      'claims': len(rows), 'classification': {c: sum(r['classification']==c for r in rows)
                      for c in ('restates', 'mechanical', 'judgment')}}, ensure_ascii=False))


def check_boundaries(root: Path) -> list[str]:
    errors = []
    # Business stages receive the executor explicitly; they cannot reach back
    # into the CLI, controllers, or historical executor facade.
    for path in sorted((root / 'src/manimind/stages').glob('*.py')):
        if path.stem not in {'storyboard', 'dispatch'}:
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding='utf-8-sig'))):
            if isinstance(node, ast.ImportFrom) and node.module:
                module = node.module.removeprefix('manimind.')
                forbidden={'executor', 'production_control', 'production_graph', 'cli'}
                if module in forbidden or (node.module=='manimind' and any(a.name in forbidden for a in node.names)):
                    errors.append(f'{path.relative_to(root)}:{node.lineno}: stage imports {node.module}')
            elif isinstance(node, ast.ImportFrom) and node.level and not node.module:
                if any(a.name in {'executor', 'production_control', 'production_graph', 'cli'} for a in node.names):
                    errors.append(f'{path.relative_to(root)}:{node.lineno}: stage imports controller')
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name in {'manimind.executor', 'manimind.production_control', 'manimind.production_graph', 'manimind.cli'}:
                        errors.append(f'{path.relative_to(root)}:{node.lineno}: stage imports {alias.name}')
    return errors


def check(root: Path) -> list[str]:
    errors = check_boundaries(root)
    if (root/'frontend/manimind-console').exists():
        errors.append('frontend/manimind-console: retired Web console; remove the obsolete entry point')
    root_notes = root / 'AGENTS.md'
    if root_notes.stat().st_size > 1200:
        errors.append('AGENTS.md exceeds the 1200 UTF-8 byte budget')
    for path in text_paths(root):
        relative = path.relative_to(root).as_posix()
        if audience(relative) != 'legal' and (
            relative.startswith(('resources/skills/','resources/prompts/','.agents/skills/','.cursor/','.codex/','pdf/'))
            or path.name in {'.cursorrules','AGENT.md'}
            or (path.name=='AGENTS.md' and relative!='AGENTS.md')
        ):
            errors.append(f'{relative}: retired instruction file; use executable contracts and a preregistered evaluation')
        if audience(relative) in {'audit-evidence', 'user-input'}:
            continue
        text = path.read_text(encoding='utf-8-sig')
        for target in re.findall(r'(?<!!)\[[^\]\n]*\]\(([^)\s]+)(?:\s+"[^"]*")?\)', text):
            if re.match(r'[a-z][a-z0-9+.-]*:', target, re.I) or target.startswith('#'):
                continue
            from urllib.parse import unquote
            target = unquote(target.split('#')[0].split('?')[0])
            if target and not (path.parent / target).exists():
                errors.append(f'{relative}: missing local link {target}')
    return errors


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=ROOT)
    parser.add_argument('--inventory', type=Path)
    args = parser.parse_args()
    if args.inventory:
        inventory(args.root, args.inventory)
    else:
        errors = check(args.root)
        print('\n'.join(errors) if errors else 'Agent text policy: OK')
        raise SystemExit(bool(errors))


if __name__ == '__main__':
    main()
