"""Offline tests own their application-wide request capacity database."""
import pytest


@pytest.fixture(autouse=True)
def isolated_request_admission(tmp_path, monkeypatch):
    monkeypatch.setenv('MANIMIND_REQUEST_ADMISSION_PATH',str(tmp_path/'app-request-admission.sqlite3'))
    monkeypatch.delenv('MANIMIND_REQUEST_ADMISSION_POLICY',raising=False)
