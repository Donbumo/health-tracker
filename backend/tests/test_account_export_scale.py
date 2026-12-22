"""Opt-in HTTP export benchmarks with disposable, fictional SQLite data."""

import hashlib
import json
import os
import sys
from datetime import datetime, timezone
from tempfile import TemporaryFile
from time import perf_counter, process_time

import pytest

from app import create_app
from app.extensions import db
from app.main import routes
from app.models import FoodProduct, User
from app.services.exporters import user_data
from tests.conftest import login


MIB = 1024 * 1024
QA_NOTES = ("Synthetic QA product notes. " * 1200)[: 32 * 1024]
QA_NAME = "Producto ficticio 🧪 QA"


class _FixedClock(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2031, 1, 2, tzinfo=timezone.utc).astimezone(tz)


def _seed(app, rows):
    with app.app_context():
        db.create_all()
        owner = User(username="qa-export-scale", role="user")
        owner.set_password("qa-fixture-password")
        other = User(username="qa-export-scale-foreign", role="user")
        other.set_password("qa-foreign-fixture-password")
        db.session.add_all([owner, other])
        db.session.flush()
        for start in range(0, rows, 128):
            db.session.execute(db.insert(FoodProduct), [
                {"user_id": owner.id, "name": f"{QA_NAME} {index:06d}",
                 "source": "qa_fictional", "notes": QA_NOTES}
                for index in range(start, min(start + 128, rows))
            ])
        db.session.add(FoodProduct(
            user_id=other.id, name="QA foreign product", source="qa_fictional",
        ))
        db.session.commit()


@pytest.mark.skipif(os.environ.get("QA_ACCOUNT_EXPORT_SCALE") != "1", reason="opt-in large HTTP exports")
@pytest.mark.parametrize("target_mib", [100, 250, 500])
def test_large_account_export_complete(target_mib, tmp_path, app, monkeypatch):
    config = dict(app.config, SQLALCHEMY_DATABASE_URI=f"sqlite:///{tmp_path / 'qa-scale.sqlite3'}")
    isolated = create_app(config)
    rows = target_mib * MIB // len(QA_NOTES)
    _seed(isolated, rows)
    monkeypatch.setattr(user_data, "datetime", _FixedClock)
    spools = []

    def open_spool(**kwargs):
        spool = TemporaryFile(dir=tmp_path, **kwargs)
        spools.append(spool)
        return spool

    monkeypatch.setattr(routes, "TemporaryFile", open_spool)
    client = isolated.test_client()
    login(client, username="qa-export-scale", password="qa-fixture-password")

    received = 0
    digest = hashlib.sha256()
    with (tmp_path / "qa-account-export.json").open("w+b") as download:
        start = perf_counter()
        cpu_start = process_time()
        with client.get("/account/export.json", buffered=False) as response:
            ready = perf_counter() - start
            assert response.status_code == 200
            assert response.mimetype == "application/json"
            spool_bytes = os.fstat(spools[0].fileno()).st_size
            assert spool_bytes == response.content_length
            for block in response.iter_encoded():
                received += len(block)
                digest.update(block)
                download.write(block)
            elapsed = perf_counter() - start
            cpu = process_time() - cpu_start
            assert response.content_length == received
        assert spools[0].closed
        assert target_mib * MIB <= received < (target_mib + 3) * MIB

        download.seek(0)
        names = 0
        notes = 0
        last_line = None
        for line in download:
            assert b"QA foreign product" not in line
            if line.startswith(b'        "name": '):
                assert json.loads(line.partition(b": ")[2].rstrip(b",\n")) == f"{QA_NAME} {names:06d}"
                names += 1
            if line.startswith(b'        "notes": '):
                assert json.loads(line.partition(b": ")[2].rstrip(b",\n")) == QA_NOTES
                notes += 1
            last_line = line
        assert names == notes == rows
        assert last_line == b"}\n"

    peak = ""
    if sys.platform == "linux":
        from resource import RUSAGE_SELF, getrusage

        peak = f" peak_rss_mib={getrusage(RUSAGE_SELF).ru_maxrss / 1024:.1f}"
    print(
        f"QA {target_mib=} {received=} {spool_bytes=} {rows=} {ready=:.2f}s "
        f"{elapsed=:.2f}s {cpu=:.2f}s{peak} sha256={digest.hexdigest()}"
    )
