from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from threading import Barrier, Event

import pytest

from app import create_app
from app.extensions import db
from app.models import FoodProduct, User, WeighIn
from app.services.exporters import user_data
from tests.conftest import login
from tests.test_nutrition_import_source_21 import app  # SQLite or disposable MariaDB 0046


@pytest.fixture
def snapshot_app(app, tmp_path):
    if db.engine.dialect.name != "sqlite":
        return app
    isolated = create_app(dict(
        app.config, SQLALCHEMY_DATABASE_URI=f"sqlite:///{tmp_path / 'export-snapshot-qa.sqlite3'}",
    ))
    with isolated.app_context(), db.engine.connect() as connection:
        assert connection.exec_driver_sql("PRAGMA journal_mode=WAL").scalar() == "wal"
        db.create_all()
    return isolated


def _fictional_user(name):
    user = User(username=name, role="user")
    user.set_password("qa-fictitious-snapshot-password")
    return user


def _download(app, username, *, query=""):
    with app.test_client() as client:
        assert login(client, username, "qa-fictitious-snapshot-password").status_code == 302
        with client.get("/account/export.json" + query) as response:
            assert response.status_code == 200
            return response.get_json()


def test_account_export_reads_one_snapshot_across_concurrent_commit(snapshot_app, monkeypatch):
    with snapshot_app.app_context():
        owner = _fictional_user("qa-snapshot-owner")
        db.session.add(owner)
        db.session.flush()
        owner_id = owner.id
        db.session.add_all([
            WeighIn(
                user_id=owner_id, weight_kg=60, source="manual",
                recorded_at=datetime(2031, 1, 1, tzinfo=timezone.utc),
            ),
            FoodProduct(user_id=owner_id, name="QA before commit", source="manual"),
        ])
        db.session.commit()

    first_query = Event()
    writer_finished = Event()
    get_records = user_data._records

    def pause_after_first_query(model, *args):
        rows = get_records(model, *args)
        if model is WeighIn and not first_query.is_set():
            first_query.set()
            assert writer_finished.wait(15)
        return rows

    def change_both_sections():
        try:
            assert first_query.wait(15)
            with snapshot_app.app_context():
                db.session.execute(db.update(WeighIn).where(WeighIn.user_id == owner_id).values(weight_kg=70))
                db.session.execute(db.update(FoodProduct).where(FoodProduct.user_id == owner_id).values(name="QA after commit"))
                db.session.commit()
        finally:
            writer_finished.set()

    monkeypatch.setattr(user_data, "_records", pause_after_first_query)
    with ThreadPoolExecutor(max_workers=1) as pool:
        writer = pool.submit(change_both_sections)
        before = _download(snapshot_app, "qa-snapshot-owner")["data"]
        writer.result(timeout=15)
    after = _download(snapshot_app, "qa-snapshot-owner")["data"]
    assert before["weigh_ins"][0]["data"]["weight_kg"] == 60
    assert before["food_products"][0]["name"] == "QA before commit"
    assert after["weigh_ins"][0]["data"]["weight_kg"] == 70
    assert after["food_products"][0]["name"] == "QA after commit"


def test_two_simultaneous_exports_use_only_the_authenticated_account(snapshot_app, monkeypatch):
    names = ("qa-export-first", "qa-export-second")
    with snapshot_app.app_context():
        owners = [_fictional_user(name) for name in names]
        db.session.add_all(owners)
        db.session.flush()
        ids = [owner.id for owner in owners]
        db.session.add_all([
            FoodProduct(user_id=owner_id, name=name, source="manual")
            for owner_id, name in zip(ids, names, strict=True)
        ])
        db.session.commit()

    overlap = Barrier(2)
    get_records = user_data._records

    def synchronize(model, *args):
        if model is FoodProduct:
            overlap.wait(timeout=15)
        return get_records(model, *args)

    monkeypatch.setattr(user_data, "_records", synchronize)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(_download, snapshot_app, names[0], query=f"?user_id={ids[1]}")
        second = pool.submit(_download, snapshot_app, names[1], query=f"?user_id={ids[0]}")
        documents = (first.result(timeout=30), second.result(timeout=30))
    for document, owner_id, name in zip(documents, ids, names, strict=True):
        assert document["user"]["id"] == owner_id
        assert [food["name"] for food in document["data"]["food_products"]] == [name]
