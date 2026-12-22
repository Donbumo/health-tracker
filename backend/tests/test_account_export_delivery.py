import errno
import gc
import json
import logging
import os
import stat
from tempfile import TemporaryFile
from time import perf_counter

import pytest
from werkzeug.test import EnvironBuilder

from app.main import account_export, routes
from app.main.account_export import AccountExportBody, AccountExportPreparationTimeout, AccountExportResponse
from app.services.exporters import user_data
from app.services.exporters.user_data import UserDataJsonExporter
from tests.conftest import login


URL = "/account/export.json"


@pytest.fixture
def spool(tmp_path, monkeypatch):
    directory = tmp_path / "qa-export-spool"
    directory.mkdir()
    opened = []

    def open_file(**kwargs):
        file = TemporaryFile(dir=directory, **kwargs)
        opened.append(file)
        if os.name == "posix":
            assert stat.S_IMODE(os.fstat(file.fileno()).st_mode) == 0o600
        return file

    monkeypatch.setattr(routes, "TemporaryFile", open_file)
    yield opened
    assert all(file.closed for file in opened)
    assert list(directory.iterdir()) == []


def _write_fictional_export(monkeypatch):
    def write(self, owner, owner_id, file, **kwargs):
        assert owner.id == owner_id
        file.write(json.dumps({"qa_fictional": "x" * 750_000}).encode())

    monkeypatch.setattr(UserDataJsonExporter, "write", write)


def test_wsgi_complete_closes_temporary_file(client, user, spool, monkeypatch, caplog):
    _write_fictional_export(monkeypatch)
    login(client)
    caplog.set_level(logging.INFO)
    with client.get(URL, buffered=False) as response:
        assert response.status_code == 200
        assert not spool[-1].closed
        assert "account_export_ready" in caplog.text
        assert "account_export_delivery" not in caplog.text
        data = b"".join(response.iter_encoded())
        assert len(data) == response.content_length
        assert len(json.loads(data)["qa_fictional"]) == 750_000
        assert spool[-1].closed
    assert caplog.text.count("state=wsgi_complete") == 1
    assert response.headers["X-Request-ID"] in caplog.text


def test_wsgi_close_after_partial_iteration_closes_temporary_file(client, user, spool, monkeypatch, caplog):
    _write_fictional_export(monkeypatch)
    login(client)
    caplog.set_level(logging.INFO)
    with client.get(URL, buffered=False) as response:
        first = next(response.iter_encoded())
        assert 0 < len(first) < response.content_length
        assert not spool[-1].closed
    assert spool[-1].closed
    assert caplog.text.count("state=interrupted") == 1
    assert "state=wsgi_complete" not in caplog.text


def test_head_closes_temporary_file_without_claiming_delivery(client, user, spool, caplog):
    login(client)
    caplog.set_level(logging.INFO)
    with client.head(URL) as response:
        assert response.status_code == 200
        assert response.content_length > 0
        assert response.data == b""
    assert spool[-1].closed
    assert "account_export_delivery" not in caplog.text


@pytest.mark.parametrize("range_header", ["bytes=10-20", "bytes=99999999-", "bytes=0-1,5-6"])
def test_range_gets_one_whole_fresh_document(client, user, spool, monkeypatch, range_header):
    def write(self, owner, owner_id, file, **kwargs):
        file.write(json.dumps({"qa_fictional_generation": len(spool)}).encode())

    monkeypatch.setattr(UserDataJsonExporter, "write", write)
    login(client)
    with client.get(URL) as first:
        assert first.get_json() == {"qa_fictional_generation": 1}
    with client.get(URL, headers={"Range": range_header, "If-Range": '"qa-old"'}) as next_response:
        assert next_response.status_code == 200
        assert next_response.headers["Accept-Ranges"] == "none"
        assert "Content-Range" not in next_response.headers
        assert next_response.get_json() == {"qa_fictional_generation": 2}
        assert len(next_response.data) == next_response.content_length


def test_temporary_storage_full_during_write_is_controlled(client, user, spool, monkeypatch, caplog):
    def write(self, owner, owner_id, file, **kwargs):
        file.write(b'{"qa_fictional": ')
        raise OSError(errno.ENOSPC, "QA private storage details")

    monkeypatch.setattr(UserDataJsonExporter, "write", write)
    login(client)
    with client.get(URL) as response:
        assert response.status_code == 503
        assert "Content-Disposition" not in response.headers
        assert response.headers["X-Request-ID"] in response.get_data(as_text=True)
        assert b"qa_fictional" not in response.data
    assert spool[-1].closed
    assert "QA private storage details" not in caplog.text


def test_temporary_creation_failure_is_controlled(client, user, monkeypatch, caplog):
    def fail(**kwargs):
        raise PermissionError(errno.EACCES, "QA private spool path")

    monkeypatch.setattr(routes, "TemporaryFile", fail)
    login(client)
    assert client.get(URL).status_code == 503
    assert "QA private spool path" not in caplog.text


def test_unexpected_eof_terminates_delivery_and_closes(client, user, spool, monkeypatch, caplog):
    _write_fictional_export(monkeypatch)
    login(client)
    caplog.set_level(logging.INFO)
    with client.get(URL, buffered=False) as response:
        body = response.iter_encoded()
        assert next(body)
        spool[-1].truncate(spool[-1].tell())
        with pytest.raises(OSError, match="Account export response could not be read"):
            list(body)
        assert spool[-1].closed
    assert "state=read_failed" in caplog.text
    assert "state=wsgi_complete" not in caplog.text


def test_wsgi_start_response_failure_closes_temporary_file(spool):
    file = routes.TemporaryFile(mode="w+b")
    response = AccountExportResponse(AccountExportBody(
        file, 0, logger=logging.getLogger(__name__), request_id="qa",
        started=perf_counter(), send_body=True,
    ))

    def reject_headers(*args):
        raise BrokenPipeError("QA disconnected during headers")

    with pytest.raises(BrokenPipeError, match="QA disconnected"):
        response(EnvironBuilder(path=URL).get_environ(), reject_headers)
    assert file.closed


def test_abandoned_response_releases_private_temporary_file(spool):
    file = routes.TemporaryFile(mode="w+b")
    response = AccountExportResponse(AccountExportBody(
        file, 0, logger=logging.getLogger(__name__), request_id="qa",
        started=perf_counter(), send_body=True,
    ))
    del response
    gc.collect()
    assert file.closed


def test_export_preparation_deadline_never_publishes_the_partial_file(client, user, spool, monkeypatch, caplog):
    def expired():
        raise AccountExportPreparationTimeout()

    def write(self, owner, owner_id, file, *, checkpoint):
        file.write(b'{"qa_fictional": ')
        checkpoint()

    monkeypatch.setattr(routes, "preparation_checkpoint", lambda *args: expired)
    monkeypatch.setattr(UserDataJsonExporter, "write", write)
    login(client)
    with client.get(URL) as response:
        assert response.status_code == 503
        assert "Content-Disposition" not in response.headers
        assert b"qa_fictional" not in response.data
        assert "tiempo de preparación" in response.get_data(as_text=True)
        assert response.headers["X-Request-ID"] in caplog.text
    assert spool[-1].closed


def test_preparation_checkpoint_follows_the_gunicorn_timeout(monkeypatch):
    monkeypatch.setenv("GUNICORN_TIMEOUT", "10")
    check = account_export.preparation_checkpoint("gunicorn/qa", 100)
    monkeypatch.setattr(account_export, "perf_counter", lambda: 108.9)
    check()
    monkeypatch.setattr(account_export, "perf_counter", lambda: 109.0)
    with pytest.raises(AccountExportPreparationTimeout):
        check()
    assert account_export.preparation_checkpoint("Werkzeug", 100) is None
    monkeypatch.setenv("GUNICORN_TIMEOUT", "0")
    assert account_export.preparation_checkpoint("gunicorn/qa", 100) is None


def test_encoder_error_after_writing_prefix_releases_temp_file(client, user, spool, monkeypatch, caplog):
    read = user_data._read_account_snapshot

    def invalid(owner_id):
        data = read(owner_id)
        data["data"]["qa_fictional_extension"] = {"value": float("nan")}
        return data

    monkeypatch.setattr(user_data, "_read_account_snapshot", invalid)
    login(client)
    with client.get(URL) as response:
        assert response.status_code == 500
        assert "Content-Disposition" not in response.headers
        assert b"qa_fictional_extension" not in response.data
    assert spool[-1].closed
    assert "error_type=ValueError" in caplog.text
