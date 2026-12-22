import os
from datetime import date, timedelta
from uuid import UUID

import pytest

from app.extensions import db
from app.models import User
from app.services.exporters.user_data import build_user_data_document
from app.services.importers.nutrition_exchange.projection import project
from app.services.validation import validate_json_document
from tests.conftest import login
from tests.test_account_export_catalog_provenance import save_catalog_meal
from tests.test_nutrition_exchange_portability import FIXTURES, _enable, _upload


@pytest.mark.skipif(os.environ.get("QA_ACCOUNT_EXPORT_HISTORY") != "1", reason="opt-in history matrix")
@pytest.mark.parametrize("count", (999, 1000, 1001, 1421, 5000, 10000))
def test_both_account_schemas_validate_all_six_history_collections(app, client, user, count):
    snapshot = save_catalog_meal(app, user, version="2.0")
    _enable(app)
    login(client)
    pending = _upload(client, user, (FIXTURES / "valid-explicit.json").read_bytes())
    canonical_receipt = project(pending)
    validate_json_document(canonical_receipt, "nutrition_import_2_1")
    receipt_source = canonical_receipt["data"]["source_sha256"]

    document = build_user_data_document(db.session.get(User, user), user)
    bundle, = document["data"]["nutrition_intelligence"]
    log = bundle["logs"][0]
    bundle.update(schema_version="2.1", plans=[], receipts=[])
    bundle["logs"] = []
    bundle["authorities"] = []
    for index in range(1, count + 1):
        identity = str(UUID(int=index))
        day = (date(2031, 1, 1) + timedelta(days=index)).isoformat()
        historical_snapshot = dict(snapshot, local_date=day)
        name = f"QA historia ficticia {index}"
        event_key = f"{index:064x}"
        bundle["foods"].append({
            "source_id": index, "identity": identity, "revision": 1, "name": name, "brand": None,
            "nutrition": {"nutrients": {}, "servings": [], "density_g_ml": None},
        })
        bundle["templates"].append({
            "source_id": index, "identity": identity, "revision": 1, "name": name,
            "snapshot": historical_snapshot,
        })
        bundle["logs"].append(dict(
            log, identity=identity, client_event_id=str(UUID(int=count + index)),
            local_date=day, snapshot=historical_snapshot,
        ))
        bundle["authorities"].append({"date": day, "authority": "derived", "baseline": None})
        bundle["plans"].append({
            "identity": identity, "revision": 1, "name": name,
            "snapshot": {
                "schema_version": "2.1", "name": name, "provenance": {},
                "meals": [{"snapshot": historical_snapshot}],
            },
        })
        bundle["receipts"].append({
            "event_key": event_key, "source_sha256": receipt_source,
            "document": dict(canonical_receipt, data=dict(canonical_receipt["data"], event_key=event_key)),
            "result": {"applied": len(canonical_receipt["data"]["entries"])},
        })
    assert [len(bundle[k]) for k in ("foods", "templates", "logs", "authorities", "plans", "receipts")] == [count] * 6
    validate_json_document(bundle, "nutrition_intelligence_2")
    validate_json_document(document, "user_data_export")
