"""Managed input routes keep each project's files and manifest inside its directory."""

from urllib.parse import quote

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
