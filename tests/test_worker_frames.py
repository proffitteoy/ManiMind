"""Actual frame bytes, controlled wire messages, and durable image-tool recovery."""
import base64
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import zlib

import pytest

from test_agent_harness import worker, plan, sha
from test_execution_control import config, Response
from manimind import agent_harness as harness
from manimind.execution_control import ledger_summary, request_task
from manimind.llm_client import LLMRuntimeConfig


PNG = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+ip1sAAAAASUVORK5CYII=')
PNG_SHA = hashlib.sha256(PNG).hexdigest()


def run(worker, *, wire='chat_completions', supports_images=True, validate=None, limit=None, visual_checkpoint=False, parent=None):
    route = replace(config().worker, wire_api=wire, supports_images=supports_images)
    cfg = LLMRuntimeConfig(route, route, route)
    with request_task(worker['plan'], 'origin', task_id='render.s2.manim', stage='dispatch', profile='manim',
                      target='s2', dependencies='frame-input', recipe='render'):
        if parent is not None:
            from manimind.execution_control import current_task
            path=Path(worker['plan'].runtime_layout.session_context_root)/'frame-parent.txt'
            path.parent.mkdir(parents=True,exist_ok=True)
            path.write_bytes(parent.encode('utf-8'))
            current_task()['parent_source']={'source_artifact':str(path),'parent_source_sha256':sha(parent)}
        if visual_checkpoint:
            from manimind.execution_control import current_task
            current_task()['work'] = {'work_id':'frame-inspection-fixture',
                'visual_checkpoint':{'enabled':True,'require_frame_reads':True}}
        return harness.run_worker_agent(cfg=cfg, role_id='manim_worker', instructions='frame rules', prompt='frame task',
            validate=validate or renderer(worker), validation=lambda: dict(worker['checked']),
            artifacts=worker['artifacts'], repairable=(ValueError,), max_repair_rounds=limit)


def renderer(worker, *, reject_bad=False, frame_bytes=PNG):
    def render(text):
        worker['renders'].append(text)
        worker['source'].write_text(text, encoding='utf-8')
        worker['media'].write_bytes(('video:' + text).encode())
        worker['frame'].write_bytes(frame_bytes)
        blocked = reject_bad and text == 'bad'
        quality = {'status': 'block' if blocked else 'pass', 'report_path': str(worker['report']),
                   'issues': [{'reason': 'fixture_layout'}] if blocked else [],
                   'samples': [{'path': str(worker['frame']), 'time_seconds': .25,
                                'frame_sha256': hashlib.sha256(frame_bytes).hexdigest()}],
                   'video_sha256': hashlib.sha256(worker['media'].read_bytes()).hexdigest()}
        worker['report'].write_text(json.dumps(quality), encoding='utf-8')
        if blocked:
            error = ValueError('fixture_visual_quality_failed')
            error.quality_diagnostic = {'stage': 'visual_quality', 'report_path': str(worker['report']),
                'report_sha256': hashlib.sha256(worker['report'].read_bytes()).hexdigest(),
                'video_path': str(worker['media']), 'video_sha256': quality['video_sha256'],
                'issues': [{'frame_path': str(worker['frame']), 'frame_sha256': PNG_SHA}]}
            raise error
        worker['checked'].update(attempts=len(worker['renders']), quality=quality)
    return render


def many_frame_renderer(worker, *, distinct_frames=True):
    original = renderer(worker)
    def render(text):
        original(text)
        quality = worker['checked']['quality']
        quality['samples'] = []
        for second in range(9):
            path = worker['frame'].with_name(f'frame-{second}.png')
            chunk = b'tEXt'+b'sample\0'+str(second).encode()
            data = (PNG[:-12]+(len(chunk)-4).to_bytes(4,'big')+chunk+zlib.crc32(chunk).to_bytes(4,'big')+PNG[-12:]
                    if distinct_frames else PNG)
            path.write_bytes(data)
            quality['samples'].append({'path':str(path), 'frame_sha256':hashlib.sha256(data).hexdigest(),
                                       'time_seconds':second})
        worker['report'].write_text(json.dumps(quality),encoding='utf-8')
    return render


def install_wire(monkeypatch, wire, calls, *, before_reply=None):
    captured = []

    def send(req, timeout):
        captured.append(json.loads(req.data))
        index = len(captured) - 1
        if before_reply:
            before_reply(index)
        assert index < len(calls), 'unexpected extra model send'
        batch = calls[index] if isinstance(calls[index], list) else [calls[index]]
        if wire == 'responses':
            return Response({'id': f'response-{index}', 'output': [{'type': 'function_call', 'id': f'fc-{index}-{part}',
                'call_id': f'call-{index}-{part}', 'name': name, 'arguments': json.dumps(args)}
                for part, (name, args) in enumerate(batch)]})
        return Response({'id': f'response-{index}', 'choices': [{'message': {'content': '', 'tool_calls': [
            {'id': f'call-{index}-{part}', 'type': 'function', 'function': {'name': name, 'arguments': json.dumps(args)}}
            for part, (name, args) in enumerate(batch)]}}]})

    monkeypatch.setattr('manimind.llm_client._open_model_http', send)
    return captured


def read_frame(worker, text='good', *, path=None, digest=PNG_SHA):
    return ('read_frame', {'source_sha256': sha(text), 'path': str(path or worker['frame']), 'expected_sha256': digest})


def initial(text='good'):
    return [('write_source', {'content': text}), ('render_candidate', {'source_sha256': sha(text)})]


def images_in(payload, wire):
    return [block for row in payload['input' if wire == 'responses' else 'messages'] if row.get('role') == 'user'
            and isinstance(row.get('content'), list) for block in row['content']
            if block.get('type') in {'image_url', 'input_image'}]


@pytest.mark.parametrize('wire', ['chat_completions', 'responses'])
def test_failed_qa_frame_reaches_model_before_local_repair(worker, monkeypatch, wire):
    calls = [*initial('bad'), ('inspect_candidate', {'source_sha256': sha('bad')}), read_frame(worker, 'bad'),
        ('patch_source', {'expected_sha256': sha('bad'), 'old': 'bad', 'new': 'good'}),
        ('render_candidate', {'source_sha256': sha('good')}), ('submit_candidate', {'source_sha256': sha('good')})]
    captured = install_wire(monkeypatch, wire, calls)
    text, meta = run(worker, wire=wire, validate=renderer(worker, reject_bad=True))
    assert text == 'good' and worker['renders'] == ['bad', 'good'] and meta['correction_rounds'] == 1
    image = images_in(captured[4], wire)[0]
    url = image['image_url'] if wire == 'responses' else image['image_url']['url']
    assert base64.b64decode(url.split(',', 1)[1]) == PNG
    assert ledger_summary(Path(worker['plan'].runtime_layout.project_context_dir))['sends'] == len(calls)
    history = json.dumps(captured[4], ensure_ascii=False)
    assert 'fixture_layout' in history and 'frame_sha256' in history
    assert (Path(meta['agent_work_dir']) / 'frame-evidence.json').is_file()


@pytest.mark.parametrize('supports_images', [False, True])
def test_frame_tool_is_only_exposed_to_image_routes(worker, monkeypatch, supports_images):
    captured = install_wire(monkeypatch, 'chat_completions', [*initial(),
        ('submit_candidate', {'source_sha256': sha('good')})])
    run(worker, supports_images=supports_images)
    names = {entry['function']['name'] for entry in captured[0]['tools']}
    assert ('read_frame' in names) is supports_images
    assert bool(images_in(captured[-1], 'chat_completions')) is supports_images
    assert len(captured)==3
    if supports_images:
        import sqlite3
        with sqlite3.connect(Path(worker['plan'].runtime_layout.project_context_dir)/'request-ledger.sqlite3') as db:
            metadata = json.loads(db.execute('SELECT metadata FROM attempts ORDER BY id DESC LIMIT 1').fetchone()[0])
        assert metadata['image_count']==1
        assert metadata['image_evidence'][0]['source_sha256']==sha('good')
        assert metadata['image_evidence'][0]['video_sha256']==hashlib.sha256(worker['media'].read_bytes()).hexdigest()
        assert metadata['image_evidence'][0]['frames'][0]['frame_sha256']==PNG_SHA


@pytest.mark.parametrize('wire', ['chat_completions', 'responses'])
def test_visual_inspection_requires_a_real_frame_read_in_an_earlier_model_turn(worker, monkeypatch, wire):
    calls = [*initial(), ('inspect_candidate', {'source_sha256':sha('good')}),
        ('submit_candidate', {'source_sha256':sha('good')}), read_frame(worker),
        ('inspect_candidate', {'source_sha256':sha('good')}), ('submit_candidate', {'source_sha256':sha('good')})]
    captured = install_wire(monkeypatch, wire, calls)
    text,meta = run(worker, wire=wire, visual_checkpoint=True)
    assert text == 'good' and len(captured) == len(calls)
    assert images_in(captured[5],wire)
    checkpoint = json.loads((Path(meta['agent_work_dir'])/'visual-checkpoint.json').read_text(encoding='utf-8'))
    assert checkpoint['inspection_mode'] == 'frame_reads'
    assert checkpoint['frame_reads'][0]['frame_sha256'] == PNG_SHA
    assert checkpoint['frame_reads'][0]['time_seconds'] == .25


def test_frame_index_resolves_registered_path_and_keeps_bad_reads_out_of_content_budget(worker, monkeypatch):
    calls=[*initial(),('inspect_candidate',{'source_sha256':sha('good')}),
        ('read_frame',{'source_sha256':sha('good'),'frame_index':99}),
        ('read_frame',{'source_sha256':sha('good'),'frame_index':0}),
        ('inspect_candidate',{'source_sha256':sha('good')}),('submit_candidate',{'source_sha256':sha('good')})]
    captured=install_wire(monkeypatch,'chat_completions',calls)
    text,meta=run(worker,visual_checkpoint=True,limit=0)
    assert text=='good' and meta['error_counts']['evidence_access']==1
    assert meta['correction_rounds']==0 and worker['renders']==['good']
    assert images_in(captured[5],'chat_completions')
    detail=next(json.loads(row['content']) for row in captured[5]['messages'] if row.get('name')=='read_frame'
                and json.loads(row['content']).get('frame_index')==0)
    assert detail['frame_index']==0 and detail['frame_sha256']==PNG_SHA
    assert Path(detail['path']).resolve()==worker['frame'].resolve()


def test_inspection_cannot_claim_a_frame_from_its_own_tool_batch(worker, monkeypatch):
    captured = install_wire(monkeypatch, 'chat_completions', [*initial(),
        [read_frame(worker), ('inspect_candidate', {'source_sha256':sha('good')})],
        ('inspect_candidate', {'source_sha256':sha('good')}), ('submit_candidate', {'source_sha256':sha('good')})])
    text,meta = run(worker, visual_checkpoint=True)
    assert text == 'good' and 'inspect_candidate_requires_its_own_tool_batch' in json.dumps(captured[3])
    assert json.loads((Path(meta['agent_work_dir'])/'visual-checkpoint.json').read_text())['frame_reads']


def test_text_only_route_does_not_claim_to_have_seen_images(worker, monkeypatch):
    install_wire(monkeypatch, 'chat_completions', [*initial(),
        ('inspect_candidate', {'source_sha256':sha('good')}), ('submit_candidate', {'source_sha256':sha('good')})])
    _,meta = run(worker, supports_images=False, visual_checkpoint=True)
    checkpoint = json.loads((Path(meta['agent_work_dir'])/'visual-checkpoint.json').read_text(encoding='utf-8'))
    assert checkpoint['inspection_mode'] == 'technical_evidence_only' and checkpoint['frame_reads'] == []


def test_explicit_zero_images_keeps_inspection_technical_only(worker, monkeypatch):
    from manimind.runtime_store import _write_json
    _write_json(Path(worker['plan'].runtime_layout.project_context_dir)/'execution-policy.json',
                {'profiles':{'manim':{'images':0}}})
    captured = install_wire(monkeypatch,'chat_completions', [*initial(),
        ('inspect_candidate',{'source_sha256':sha('good')}), ('submit_candidate',{'source_sha256':sha('good')})])
    _,meta = run(worker,visual_checkpoint=True)
    checkpoint = json.loads((Path(meta['agent_work_dir'])/'visual-checkpoint.json').read_text(encoding='utf-8'))
    assert checkpoint['inspection_mode'] == 'technical_evidence_only' and checkpoint['frame_reads'] == []
    assert not any(images_in(payload,'chat_completions') for payload in captured)


def test_render_receipt_exposes_late_qa_frames_instead_of_only_the_first_five(worker, monkeypatch):
    original = renderer(worker)
    def render(text):
        original(text)
        quality = worker['checked']['quality']
        quality['samples'] = []
        for second in range(9):
            path = worker['frame'].with_name(f'frame-{second}.png')
            path.write_bytes(PNG)
            quality['samples'].append({'path':str(path),'frame_sha256':PNG_SHA,'time_seconds':second})
        worker['report'].write_text(json.dumps(quality),encoding='utf-8')
    captured = install_wire(monkeypatch, 'chat_completions', [*initial(), ('submit_candidate', {'source_sha256':sha('good')})])
    run(worker, validate=render)
    result = json.loads([row['content'] for row in captured[2]['messages'] if row['role']=='tool'][-1])
    assert [row['time_seconds'] for row in result['frames']] == list(range(9))


@pytest.mark.parametrize('image_limit', [None, 1])
@pytest.mark.parametrize('tamper', [False, True])
def test_render_receipt_limits_attached_images_and_replays_the_bound_subset(worker, monkeypatch, image_limit, tamper):
    from manimind.execution_control import RequestBlocked
    from manimind.runtime_store import _write_json
    if image_limit is not None:
        _write_json(Path(worker['plan'].runtime_layout.project_context_dir)/'execution-policy.json',
                    {'profiles':{'manim':{'images':image_limit}}})
    render, write, crashed = many_frame_renderer(worker), harness._write_json, []

    def write_then_interrupt(path, value):
        write(path, value)
        if (not crashed and Path(path).parent.name=='tools' and value.get('status')=='completed'
                and value.get('call',{}).get('name')=='render_candidate'):
            crashed.append(path)
            raise RuntimeError('fixture exit after render receipt')

    monkeypatch.setattr(harness, '_write_json', write_then_interrupt)
    install_wire(monkeypatch, 'chat_completions', initial())
    with pytest.raises(RuntimeError, match='fixture exit after render receipt'):
        run(worker, validate=render)
    monkeypatch.setattr(harness, '_write_json', write)
    if tamper:
        value = json.loads(Path(crashed[0]).read_text(encoding='utf-8'))
        value['message']['content'][1]['image_url']['url'] = 'data:image/png;base64,unbound'
        write(crashed[0], value)
    captured = install_wire(monkeypatch, 'chat_completions', [('submit_candidate', {'source_sha256':sha('good')})])
    if tamper:
        with pytest.raises(RequestBlocked, match='tool_receipt_binding_changed'):
            run(worker, validate=render)
        assert captured == []
        return
    text, _ = run(worker, validate=render)
    assert text=='good' and worker['renders']==['good']
    result = json.loads([row['content'] for row in captured[0]['messages']
                         if row.get('role')=='tool' and row.get('name')=='render_candidate'][-1])
    assert [row['time_seconds'] for row in result['frames']] == list(range(9))
    assert 0 < result['attached_image_count'] <= (image_limit or 6)
    assert len(result['attached_frames']) == result['attached_image_count'] == len(images_in(captured[0],'chat_completions'))
    assert all(frame in result['frames'] for frame in result['attached_frames'])
    import sqlite3
    with sqlite3.connect(Path(worker['plan'].runtime_layout.project_context_dir)/'request-ledger.sqlite3') as db:
        metadata = json.loads(db.execute('SELECT metadata FROM attempts ORDER BY id DESC LIMIT 1').fetchone()[0])
    assert metadata['image_evidence'][0]['frames'] == result['attached_frames']


def test_one_image_budget_covers_the_required_inspection_frame(worker, monkeypatch):
    from manimind.runtime_store import _write_json
    _write_json(Path(worker['plan'].runtime_layout.project_context_dir)/'execution-policy.json',
                {'profiles':{'manim':{'images':1}}})
    render = many_frame_renderer(worker)
    def reply(req, timeout):
        payload = json.loads(req.data)
        captured.append(payload)
        step = len(captured)
        if step<=2:
            name, arguments = initial()[step-1]
        elif step==3:
            receipt = json.loads([row['content'] for row in payload['messages'] if row.get('role')=='tool'][-1])
            target = receipt['required_frame_reads'][0]
            assert target['time_seconds']==8
            name, arguments = 'read_frame', {'source_sha256':sha('good'), 'path':target['path'],
                                             'expected_sha256':target['frame_sha256']}
        elif step==4:
            name, arguments = 'inspect_candidate', {'source_sha256':sha('good')}
        else:
            assert step==5
            name, arguments = 'submit_candidate', {'source_sha256':sha('good')}
        return Response({'choices':[{'message':{'content':'', 'tool_calls':[{'id':f'call-{step}',
            'type':'function', 'function':{'name':name, 'arguments':json.dumps(arguments)}}]}}]})
    captured = []
    monkeypatch.setattr('manimind.llm_client._open_model_http', reply)
    text, meta = run(worker,validate=render,visual_checkpoint=True)
    assert text=='good' and len(captured)==5 and all(len(images_in(payload,'chat_completions'))<=1 for payload in captured)
    checkpoint = json.loads((Path(meta['agent_work_dir'])/'visual-checkpoint.json').read_text(encoding='utf-8'))
    assert checkpoint['inspection_mode']=='frame_reads' and checkpoint['frame_reads'][0]['time_seconds']==8


def test_inspection_reads_identical_frame_bytes_at_every_required_path(worker, monkeypatch):
    captured = install_wire(monkeypatch, 'chat_completions', [*initial(),
        read_frame(worker,path=worker['frame'].with_name('frame-8.png')),
        read_frame(worker,path=worker['frame'].with_name('frame-0.png')),
        read_frame(worker,path=worker['frame'].with_name('frame-4.png')),
        ('inspect_candidate', {'source_sha256':sha('good')}),
        ('submit_candidate', {'source_sha256':sha('good')})])
    text, meta = run(worker,validate=many_frame_renderer(worker,distinct_frames=False),visual_checkpoint=True,limit=0)
    assert text=='good' and len(captured)==7
    assert len(images_in(captured[5],'chat_completions'))==1
    checkpoint = json.loads((Path(meta['agent_work_dir'])/'visual-checkpoint.json').read_text(encoding='utf-8'))
    assert checkpoint['inspection_mode']=='frame_reads'
    assert {row['time_seconds'] for row in checkpoint['frame_reads']}=={0,4,8}
    assert {row['frame_sha256'] for row in checkpoint['frame_reads']}=={PNG_SHA}


@pytest.mark.parametrize('wire', ['chat_completions', 'responses'])
def test_frame_images_obey_explicit_request_image_policy(worker, monkeypatch, wire):
    from manimind.execution_control import RequestBlocked
    from manimind.runtime_store import _write_json

    _write_json(Path(worker['plan'].runtime_layout.project_context_dir) / 'execution-policy.json',
                {'profiles': {'manim': {'images': 0}}})
    captured = install_wire(monkeypatch, wire, [*initial(), read_frame(worker)])
    with pytest.raises(RequestBlocked, match='request_resource_limit'):
        run(worker, wire=wire)
    assert len(captured) == 3
    assert ledger_summary(Path(worker['plan'].runtime_layout.project_context_dir))['sends'] == 3


@pytest.mark.parametrize('case,expected', [
    ('outside', 'frame_path_not_allowed'), ('unregistered', 'frame_not_registered'),
    ('frame_changed', 'frame_content_changed'), ('report_changed', 'candidate_frame_evidence_changed:report'),
    ('video_changed', 'candidate_frame_evidence_changed:video'), ('not_png', 'frame_not_png'),
    ('corrupt_png', 'frame_not_png'),
])
def test_frame_tool_rejects_unbound_or_changed_evidence(worker, monkeypatch, tmp_path, case, expected):
    requested = worker['frame']
    if case in {'outside', 'unregistered'}:
        requested = (tmp_path if case == 'outside' else worker['frame'].parent) / 'unregistered.png'
        requested.write_bytes(PNG)
    data = b'not a PNG' if case == 'not_png' else PNG[:-15] + b'corrupt' + PNG[-8:] if case == 'corrupt_png' else PNG
    digest = hashlib.sha256(data).hexdigest()

    def mutate(index):
        if index == 2:
            for kind, path in [('frame_changed', worker['frame']), ('report_changed', worker['report']),
                               ('video_changed', worker['media'])]:
                if case == kind:
                    path.write_bytes(b'changed after QA')

    calls=[*initial(),read_frame(worker,path=requested,digest=digest)]
    if case=='unregistered':calls.append(('submit_candidate',{'source_sha256':sha('good')}))
    captured = install_wire(monkeypatch,'chat_completions',calls,before_reply=mutate)
    if case=='unregistered':
        _,meta=run(worker,validate=renderer(worker,frame_bytes=data),limit=0)
        feedback=json.loads(next(row['content'] for row in captured[3]['messages'] if row.get('name')=='read_frame'))
        assert feedback['message']==expected and feedback['category']=='evidence_access'
        assert meta['correction_rounds']==0 and len(captured)==4
        return
    with pytest.raises(harness.CandidateRejected, match=expected):
        run(worker, validate=renderer(worker, frame_bytes=data), limit=0)
    assert len(captured) == (2 if case in {'not_png','corrupt_png'} else 3)


def test_old_candidate_frame_cannot_be_read_after_patch(worker, monkeypatch):
    captured = install_wire(monkeypatch, 'chat_completions', [*initial(),
        ('patch_source', {'expected_sha256': sha('good'), 'old': 'good', 'new': 'changed'}),
        read_frame(worker, 'changed')])
    with pytest.raises(harness.CandidateRejected, match='candidate_frame_evidence_stale'):
        run(worker, limit=0, parent='good')
    assert len(captured) == 4


@pytest.mark.parametrize('wire', ['chat_completions', 'responses'])
def test_frame_read_can_share_a_read_only_batch(worker, monkeypatch, wire):
    captured = install_wire(monkeypatch, wire, [*initial(), [read_frame(worker), ('read_source', {})],
        ('submit_candidate', {'source_sha256': sha('good')})])
    run(worker, wire=wire)
    assert len(images_in(captured[3], wire)) == 1
    rows = captured[3]['input' if wire == 'responses' else 'messages']
    assert len([row for row in rows if row.get('type') == 'function_call_output' or row.get('role') == 'tool']) == 4


def test_historical_frame_receipt_survives_a_later_patch_in_the_same_batch(worker, monkeypatch):
    write = harness._write_json
    crashed = []

    def write_then_interrupt(path, value):
        write(path, value)
        if (not crashed and Path(path).parent.name == 'tools' and value.get('status') == 'completed'
                and value.get('call', {}).get('name') == 'patch_source'):
            crashed.append(path)
            raise RuntimeError('fixture exit after patch receipt')

    monkeypatch.setattr(harness, '_write_json', write_then_interrupt)
    install_wire(monkeypatch, 'chat_completions', [*initial(), [read_frame(worker),
        ('patch_source', {'expected_sha256': sha('good'), 'old': 'good', 'new': 'changed'})]])
    with pytest.raises(RuntimeError, match='fixture exit after patch receipt'):
        run(worker, parent='good')
    monkeypatch.setattr(harness, '_write_json', write)
    captured = install_wire(monkeypatch, 'chat_completions', [
        ('render_candidate', {'source_sha256': sha('changed')}),
        ('submit_candidate', {'source_sha256': sha('changed')})])
    text, meta = run(worker, parent='good')
    assert text == 'changed' and meta['correction_rounds'] == 0
    assert worker['renders'] == ['good', 'changed'] and len(captured) == 2
    assert base64.b64decode(images_in(captured[0], 'chat_completions')[0]['image_url']['url'].split(',', 1)[1]) == PNG
    outputs = {row.get('name'): row['content'] for row in captured[0]['messages'] if row.get('role') == 'tool'}
    assert json.loads(outputs['read_frame'])['source_sha256'] == sha('good')
    assert json.loads(outputs['patch_source'])['source_sha256'] == sha('changed')


def test_validation_recovery_reconstructs_frame_registry_without_rerender(worker, monkeypatch):
    write = harness._write_json
    crashed = []

    def write_then_interrupt(path, value):
        write(path, value)
        if not crashed and Path(path).name == 'validation.json':
            crashed.append(path)
            raise RuntimeError('fixture exit after validation')

    monkeypatch.setattr(harness, '_write_json', write_then_interrupt)
    install_wire(monkeypatch, 'chat_completions', initial())
    with pytest.raises(RuntimeError, match='fixture exit after validation'):
        run(worker)
    assert not (Path(crashed[0]).parent / 'frame-evidence.json').exists()
    monkeypatch.setattr(harness, '_write_json', write)
    captured = install_wire(monkeypatch, 'chat_completions', [read_frame(worker),
        ('submit_candidate', {'source_sha256': sha('good')})])
    text, _ = run(worker)
    assert text == 'good' and len(captured) == 2 and images_in(captured[1], 'chat_completions')
    assert worker['renders'] == ['good']


@pytest.mark.parametrize('indexed',[False,True])
@pytest.mark.parametrize('tamper', [None, 'frame', 'receipt'])
def test_completed_image_receipt_reuses_verified_historical_bytes_on_restart(worker, monkeypatch, tamper, indexed):
    write = harness._write_json
    crashed = []

    def write_then_interrupt(path, value):
        write(path, value)
        if (not crashed and Path(path).parent.name == 'tools' and value.get('status') == 'completed'
                and value.get('call', {}).get('name') == 'read_frame'):
            crashed.append(path)
            raise RuntimeError('fixture exit after image receipt')

    monkeypatch.setattr(harness, '_write_json', write_then_interrupt)
    reference=('read_frame',{'source_sha256':sha('good'),'frame_index':0}) if indexed else read_frame(worker)
    install_wire(monkeypatch, 'chat_completions', [*initial(), reference])
    with pytest.raises(RuntimeError, match='fixture exit after image receipt'):
        run(worker)
    monkeypatch.setattr(harness, '_write_json', write)
    if tamper == 'frame':
        worker['frame'].write_bytes(b'changed after image receipt')
    elif tamper == 'receipt':
        value = json.loads(Path(crashed[0]).read_text(encoding='utf-8'))
        value['message']['content'][1]['image_url']['url'] = 'data:image/png;base64,unbound'
        write(crashed[0], value)
    calls = ([('render_candidate', {'source_sha256': sha('good')})] if tamper == 'frame' else [])
    captured = install_wire(monkeypatch, 'chat_completions', [*calls, ('submit_candidate', {'source_sha256': sha('good')})])
    if tamper == 'receipt':
        from manimind.execution_control import RequestBlocked
        with pytest.raises(RequestBlocked, match='tool_receipt_binding_changed'):
            run(worker)
        assert captured == []
    else:
        text, _ = run(worker)
        assert text == 'good' and len(captured) == (2 if tamper == 'frame' else 1)
        assert images_in(captured[0], 'chat_completions')
        assert worker['renders'] == (['good', 'good'] if tamper == 'frame' else ['good'])
