"""Check the Lean admission model against real ledger behavior and a broken copy."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
from itertools import product
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from threading import Event
from types import SimpleNamespace


ROOT = Path(__file__).resolve().parents[1]
TOOLCHAIN = 'leanprover/lean4:v4.36.0'
THEOREMS = [
    'exactCache_no_new_send', 'unresolved_request_no_new_send',
    'unresolved_event_preserves_ledger', 'unresolved_trace_cannot_resend',
    'execution_resolution_enables_one_send', 'admission_records_pending',
]


def check_behavior(directory: Path) -> dict:
    # Independent proof scenarios deliberately leave ten unknown operations.
    # Give this verifier a real, isolated application store with enough capacity
    # that the project-level gate, rather than a full global pool, is tested.
    directory.mkdir(parents=True,exist_ok=True)
    store = directory/'shared-request-admission.sqlite3'
    policy = store.with_suffix('.json')
    policy.write_text(json.dumps({'max_total_in_flight':16,'max_in_flight':16}),encoding='utf-8')
    values = {'MANIMIND_PROGRESS_LOG':'0','MANIMIND_REQUEST_ADMISSION_PATH':str(store),
              'MANIMIND_REQUEST_ADMISSION_POLICY':str(policy)}
    previous = {key:os.environ.get(key) for key in values}
    os.environ.update(values)
    try:
        return _check_behavior(directory)
    finally:
        for key,value in previous.items():
            if value is None:
                os.environ.pop(key,None)
            else:
                os.environ[key] = value


def _check_behavior(directory: Path) -> dict:
    sys.path.insert(0, str(ROOT / 'src'))
    from manimind import execution_control as control

    def plan(name):
        root = directory / name
        return SimpleNamespace(project_id=name, production_context=None,
            runtime_layout=SimpleNamespace(project_context_dir=str(root / 'projects' / name),
                                           session_context_root=str(root / 'sessions')))

    def rows(project):
        with closing(sqlite3.connect(Path(project.runtime_layout.project_context_dir) / 'request-ledger.sqlite3')) as db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute('SELECT * FROM attempts ORDER BY id')]

    calls = []

    def invoke(project, *, session='first', dependency='original', prompt='original', unknown=False, sender=None):
        def send():
            calls.append(project.project_id)
            recorded = rows(project)[-1]
            assert recorded['status'] == 'sent', 'transport started before sent was durable'
            if sender:
                sender()
            if unknown:
                raise TimeoutError('synthetic transport result unknown')
            return {'id': 'fixture-response', 'choices': [{'message': {'content': 'complete'}}]}

        with control.request_task(project, session, task_id='plan.storyboard', stage='plan', profile='script',
                                  dependencies=dependency, recipe='admission-verification'):
            return control.execute_request(payload={'model': 'fixture', 'prompt': prompt}, route='primary',
                endpoint='https://fixture.invalid/v1/chat/completions', send=send)

    def seed_unknown(project, status='unknown'):
        try:
            invoke(project, unknown=True)
        except TimeoutError:
            pass
        else:
            raise AssertionError('synthetic unknown result was unexpectedly accepted')
        with closing(sqlite3.connect(Path(project.runtime_layout.project_context_dir) / 'request-ledger.sqlite3')) as db:
            db.execute('UPDATE attempts SET status=?', (status,))
            db.commit()
        return rows(project)[0]

    def assert_blocked(project, **kwargs):
        before = len(calls)
        try:
            invoke(project, **kwargs)
        except control.RequestBlocked as exc:
            assert 'unknown' in str(exc), str(exc)
        else:
            raise AssertionError('unresolved attempt caused a new send')
        assert len(calls) == before, 'a blocked request reached transport'

    generated = 0
    for status, changed_input, changed_dependency in product(('sent', 'unknown'), (False, True), (False, True)):
        project = plan(f'pending-{status}-{int(changed_input)}-{int(changed_dependency)}')
        seed_unknown(project, status)
        for repeat in range(4):
            assert_blocked(project, session=f'reopened-{repeat}',
                prompt='changed' if changed_input else 'original',
                dependency='changed' if changed_dependency else 'original')
        assert len(rows(project)) == 1
        generated += 1

    for resolution in ('not_executed', 'retry_authorized'):
        project = plan('operator-' + resolution)
        original = seed_unknown(project)
        control.reconcile_request(project, 'operator',
            **{key: original[key] for key in ('operation_id', 'request_hash')},
            attempt_id=original['id'], resolution=resolution,
            evidence='Synthetic operator verified this fixture request.',
            accept_duplicate_cost=resolution == 'retry_authorized')
        assert len(rows(project)) == 1
        invoke(project, session='after-explicit-resolution')
        assert len(rows(project)) == 2

    project = plan('bill-only')
    original = seed_unknown(project)
    control.reconcile_request(project, 'billing',
        **{key: original[key] for key in ('operation_id', 'request_hash')},
        attempt_id=original['id'], resolution='settle_cost',
        evidence='Synthetic provider invoice for the unresolved fixture.',
        settlement={'cost': 1.0, 'currency': 'USD'})
    assert rows(project)[0]['status'] == 'unknown'
    assert_blocked(project, session='billing-does-not-authorize-retry')

    project = plan('exact-cache')
    invoke(project)
    before = len(calls)
    for repeat in range(4):
        cached = invoke(project, session=f'cache-reopened-{repeat}')
        assert cached['_control']['cache_hit'] is True and cached['_control']['new_sends'] == 0
    assert len(calls) == before and len(rows(project)) == 1

    project = plan('concurrent-admission')
    entered, release = Event(), Event()

    def hold_transport():
        entered.set()
        assert release.wait(10), 'concurrency fixture timed out'

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(invoke, project, sender=hold_transport)
        try:
            assert entered.wait(10), 'first admission never reached transport'
            assert_blocked(project, session='concurrent-second')
        finally:
            release.set()
        first.result(timeout=10)
    assert len(rows(project)) == 1
    return {'status': 'passed', 'generated_pending_combinations': generated,
            'blocked_reopened_requests': generated * 4, 'operator_resolution_cases': 2,
            'bill_only_case': 1, 'cache_reuses': 4, 'concurrent_admission_cases': 1,
            'transport_calls': len(calls), 'network_requests': 0,
            'source': str(Path(control.__file__).resolve())}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output-dir', type=Path,
                        default=ROOT / 'runtime/engineering/request-admission')
    parser.add_argument('--behavior-only', action='store_true', help=argparse.SUPPRESS)
    args = parser.parse_args()
    output = args.output_dir.resolve()
    output.mkdir(parents=True, exist_ok=True)
    if args.behavior_only:
        with tempfile.TemporaryDirectory(prefix='behavior-', dir=output) as scratch:
            print(json.dumps(check_behavior(Path(scratch)), ensure_ascii=False, indent=2))
        return 0

    model = ROOT / 'docs/verification/RequestAdmission.lean'
    audit_model = output / 'RequestAdmission.audit.lean'
    audit_model.write_text(model.read_text(encoding='utf-8') + '\n' + '\n'.join(
        '#print axioms ManiMind.RequestAdmission.' + name for name in THEOREMS) + '\n', encoding='utf-8')
    version = subprocess.run(['elan', 'run', TOOLCHAIN, 'lean', '--version'],
        text=True, encoding='utf-8', capture_output=True, check=True, timeout=30)
    lean = subprocess.run(['elan', 'run', TOOLCHAIN, 'lean', str(audit_model)],
        text=True, encoding='utf-8', capture_output=True, timeout=60)
    (output / 'lean.log').write_text(version.stdout + lean.stdout + lean.stderr, encoding='utf-8')
    assert lean.returncode == 0, 'Lean failed; see lean.log'
    axioms = re.findall(r"^'([^']+)' (?:depends on axioms: \[([^\]]*)\]|does not depend on any axioms)\s*$",
                        lean.stdout, flags=re.MULTILINE)
    allowed_axioms = {'propext', 'Classical.choice', 'Quot.sound'}
    for name in THEOREMS:
        declarations = [used for declaration, used in axioms
                        if declaration == 'ManiMind.RequestAdmission.' + name]
        assert len(declarations) == 1, 'Expected one axiom audit record for ' + name
        used = {axiom.strip() for axiom in declarations[0].split(',') if axiom.strip()}
        assert used <= allowed_axioms, 'Unexpected axioms for ' + name + ': ' + ', '.join(sorted(used))

    command = [sys.executable, str(Path(__file__).resolve()), '--behavior-only', '--output-dir', str(output)]
    baseline = subprocess.run(command, text=True, encoding='utf-8', capture_output=True, timeout=90)
    (output / 'behavior.log').write_text(baseline.stdout + baseline.stderr, encoding='utf-8')
    assert baseline.returncode == 0, 'Python behavior check failed; see behavior.log'

    implementation = ROOT / 'src/manimind/execution_control.py'
    source = implementation.read_bytes()
    with tempfile.TemporaryDirectory(prefix='mutation-', dir=output) as scratch:
        mutant = Path(scratch)
        shutil.copytree(ROOT / 'src/manimind', mutant / 'src/manimind',
                        ignore=shutil.ignore_patterns('__pycache__'))
        (mutant / 'scripts').mkdir()
        runner = mutant / 'scripts' / Path(__file__).name
        shutil.copyfile(__file__, runner)
        modified = source.decode('utf-8').replace('\r\n', '\n')
        for guard in ('request_result_unknown_or_in_flight', 'request_result_unknown_in_prior_scope'):
            original = f"raise RequestBlocked('{guard}')"
            assert modified.count(original) == 1, 'Mutation target drifted; review model/code mapping'
            modified = modified.replace(original, 'pass')
        (mutant / 'src/manimind/execution_control.py').write_text(modified, encoding='utf-8')
        mutation = subprocess.run([sys.executable, str(runner), '--behavior-only',
            '--output-dir', str(mutant / 'evidence')], text=True, encoding='utf-8',
            capture_output=True, timeout=90)
        (output / 'mutation.log').write_text(mutation.stdout + mutation.stderr, encoding='utf-8')
        assert mutation.returncode != 0 and 'unresolved attempt caused a new send' in mutation.stderr, \
            'Broken product copy escaped the behavior check; see mutation.log'
    assert implementation.read_bytes() == source, 'The source worktree changed during mutation'
    restored = subprocess.run(command, text=True, encoding='utf-8', capture_output=True, timeout=90)
    (output / 'restored.log').write_text(restored.stdout + restored.stderr, encoding='utf-8')
    assert restored.returncode == 0, 'Original behavior did not recover after mutation'
    report = {'status': 'passed', 'lean_toolchain': TOOLCHAIN, 'theorems': THEOREMS,
        'model_sha256': hashlib.sha256(model.read_bytes()).hexdigest(),
        'implementation_sha256': hashlib.sha256(source).hexdigest(),
        'baseline': json.loads(baseline.stdout), 'broken_variant_detected': True,
        'restored': json.loads(restored.stdout), 'remote_service_verified': False,
        'limits': 'Lean proves this abstract admission model; Python checks finite real SQLite scenarios. '
                  'Scope resolution, provider behavior, whole-process crash windows and all Python inputs are not proved.'}
    (output / 'report.json').write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
