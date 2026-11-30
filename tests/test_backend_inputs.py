"""Managed input routes keep each project's files and manifest inside its directory."""

from urllib.parse import quote
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

pytest.importorskip('fastapi')
from fastapi import FastAPI
from fastapi.testclient import TestClient


@pytest.fixture
def client(tmp_path, monkeypatch):
    from backend.api import inputs

    monkeypatch.setattr(inputs, 'repo_root', lambda: tmp_path)
    app = FastAPI()
    app.include_router(inputs.router, prefix='/api/projects')
    with TestClient(app) as http:
        yield http


def test_upload_rejects_filename_outside_project_without_changing_sentinel(client, tmp_path):
    sentinel = tmp_path / 'runtime/inputs/outside.txt'
    sentinel.parent.mkdir(parents=True)
    sentinel.write_bytes(b'keep existing source')

    response = client.post('/api/projects/example/inputs/upload',
                           files={'file': ('../outside.txt', b'replacement', 'text/plain')})

    assert response.status_code == 400
    assert sentinel.read_bytes() == b'keep existing source'
    assert not (sentinel.parent / 'example/manifest.json').exists()


@pytest.mark.parametrize('filename', ['..\\outside.txt', 'manifest.json', 'MANIFEST.JSON.'])
def test_delete_rejects_unmanaged_filenames_without_changing_files(client, tmp_path, filename):
    folder = tmp_path / 'runtime/inputs/example'
    folder.mkdir(parents=True)
    sentinel = folder.parent / 'outside.txt'
    sentinel.write_bytes(b'keep existing source')
    manifest = folder / 'manifest.json'
    manifest.write_text('[{"path":"existing.txt"}]', encoding='utf-8')

    response = client.delete('/api/projects/example/inputs/' + quote(filename, safe=''))

    assert response.status_code == 400
    assert sentinel.read_bytes() == b'keep existing source'
    assert manifest.read_text(encoding='utf-8') == '[{"path":"existing.txt"}]'


def test_ordinary_chinese_filename_can_be_uploaded_replaced_and_deleted(client, tmp_path):
    for content in (b'first version', b'updated version'):
        response = client.post('/api/projects/example/inputs/upload',
                               files={'file': ('数学笔记.txt', content, 'text/plain')},
                               data={'role': 'reference', 'title': '数学笔记'})
        assert response.status_code == 200
        assert response.json()['document']['title'] == '数学笔记'
        assert (tmp_path / 'runtime/inputs/example/数学笔记.txt').read_bytes() == content
        assert len(client.get('/api/projects/example/inputs').json()['documents']) == 1

    assert client.delete('/api/projects/example/inputs/' + quote('数学笔记.txt')).status_code == 200
    assert not (tmp_path / 'runtime/inputs/example/数学笔记.txt').exists()
    assert client.get('/api/projects/example/inputs').json()['documents'] == []


def create_with_input(client, content=b'original source'):
    return client.post('/api/projects/create-with-inputs',
        data={'project': json.dumps({'project_id': 'example', 'title': 'Example',
            'creative_brief': {'central_question': 'What is continuity?',
                               'communication_goal': 'Understand continuity'},
            'documents': [{'role': 'raw_material', 'title': 'Source'}]})},
        files=[('files', ('notes.txt', content, 'text/plain'))])


def test_multipart_create_rejects_duplicate_id_without_overwriting_existing_sources(client, tmp_path):
    first = create_with_input(client)
    assert first.status_code == 200, first.text
    manifest_path = tmp_path / first.json()['manifest_path']
    manifest = manifest_path.read_bytes()
    assert first.json()['manifest']['source_bundle']['documents'][0]['title'] == 'Source'
    assert first.json()['manifest']['speech_policy'] == {'math_language': 'zh-CN'}

    second = create_with_input(client, b'mistaken replacement')
    assert second.status_code == 409
    assert manifest_path.read_bytes() == manifest
    assert (tmp_path / 'runtime/inputs/example/notes.txt').read_bytes() == b'original source'


@pytest.mark.parametrize('policy', [None, {'math_language': 'unknown'}])
def test_multipart_invalid_speech_policy_does_not_claim_project_or_publish_sources(client, tmp_path, policy):
    body = {'project_id': 'invalid-speech', 'title': 'Example', 'speech_policy': policy,
            'creative_brief': {'central_question': 'What is continuity?', 'communication_goal': 'Understand continuity'},
            'documents': [{'role': 'raw_material', 'title': 'Source'}]}
    response = client.post('/api/projects/create-with-inputs',
        data={'project': json.dumps(body)}, files=[('files', ('notes.txt', b'new source', 'text/plain'))])
    assert response.status_code == 400 and 'invalid_speech_policy' in response.text
    assert not (tmp_path/'configs/invalid-speech.json').exists()
    assert not (tmp_path/'runtime/projects/invalid-speech').exists()
    assert not (tmp_path/'runtime/inputs/invalid-speech').exists()


def test_multipart_create_keeps_preexisting_input_draft(client, tmp_path):
    draft = tmp_path / 'runtime/inputs/example/notes.txt'
    draft.parent.mkdir(parents=True)
    draft.write_bytes(b'unpublished user draft')
    response = create_with_input(client)
    assert response.status_code == 409
    assert 'inputs_already_exist' in response.text
    assert draft.read_bytes() == b'unpublished user draft'
    assert not (tmp_path / 'runtime/projects/example').exists()
    assert not (tmp_path / 'configs/example.json').exists()


def test_multipart_failure_rolls_back_only_owned_paths_and_can_retry(client, tmp_path, monkeypatch):
    from backend.api import inputs
    original = inputs.write_json
    def fail_config(path, payload):
        if path.parent.name == 'configs':
            raise OSError('fixture disk failure before config publication')
        return original(path, payload)
    monkeypatch.setattr(inputs, 'write_json', fail_config)
    with pytest.raises(OSError, match='fixture disk failure'):
        create_with_input(client)
    assert not (tmp_path / 'runtime/inputs/example').exists()
    assert not (tmp_path / 'runtime/projects/example').exists()
    assert not (tmp_path / 'configs/example.json').exists()
    monkeypatch.setattr(inputs, 'write_json', original)
    assert create_with_input(client).status_code == 200


def test_concurrent_creates_have_one_winner_and_publish_its_sources(client, tmp_path, monkeypatch):
    from backend.api import inputs
    writing, finish = Event(), Event()
    original = inputs.write_json
    def pause_config(path, payload):
        if path.parent.name == 'configs':
            writing.set()
            assert finish.wait(10)
        return original(path, payload)
    monkeypatch.setattr(inputs, 'write_json', pause_config)
    def first_request():
        with TestClient(client.app) as separate:
            return create_with_input(separate, b'winning source')
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(first_request)
        try:
            assert writing.wait(10)
            second = create_with_input(client, b'losing source')
            assert second.status_code == 409
            assert not (tmp_path / 'configs/example.json').exists()
        finally:
            finish.set()
        assert first.result(timeout=10).status_code == 200
    assert (tmp_path / 'runtime/inputs/example/notes.txt').read_bytes() == b'winning source'


def test_json_create_still_consumes_existing_uploaded_documents(client):
    upload = client.post('/api/projects/example/inputs/upload',
                         files={'file': ('notes.txt', b'legacy source', 'text/plain')})
    assert upload.status_code == 200
    result = client.post('/api/projects/create', json={'project_id': 'example',
        'creative_brief': {'central_question': 'Why?', 'communication_goal': 'Understand'}})
    assert result.status_code == 200
    assert len(result.json()['manifest']['source_bundle']['documents']) == 1


def test_interrupted_creation_blocks_reuse_and_edits_without_removing_partial_data(client, tmp_path):
    project = tmp_path / 'runtime/projects/example'
    project.mkdir(parents=True)
    source = tmp_path / 'runtime/inputs/example/notes.txt'
    source.parent.mkdir(parents=True)
    source.write_bytes(b'partial owned creation awaiting inspection')

    response = create_with_input(client)
    assert response.status_code == 409 and 'creation_incomplete' in response.text
    upload = client.post('/api/projects/example/inputs/upload',
                         files={'file': ('notes.txt', b'mistaken overwrite', 'text/plain')})
    assert upload.status_code == 409 and 'creation_incomplete' in upload.text
    assert client.delete('/api/projects/example/inputs/notes.txt').status_code == 409
    assert source.read_bytes() == b'partial owned creation awaiting inspection'
    assert not (tmp_path / 'configs/example.json').exists()
