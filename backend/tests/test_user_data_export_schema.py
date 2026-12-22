from copy import deepcopy
import json
from pathlib import Path

import pytest

from app.services.validation import JsonSchemaValidationError, validate_json_document


def _valid_export() -> dict:
    return {
        "schema_version": "1.0",
        "type": "user_data_export",
        "exported_at": "2026-07-04T12:00:00+00:00",
        "user": {"id": 1, "email": "fictional@example.test", "role": "user"},
        "data": {
            "uploads": [],
            "weigh_ins": [],
            "daily_nutrition": [],
            "daily_energy": [],
            "daily_balances": [],
            "training_plans": [],
            "training_sessions": [],
            "medical_lab_reports": [],
        },
    }


def test_user_data_export_schema_accepts_valid_empty_sections(app):
    with app.app_context():
        validate_json_document(_valid_export(), "user_data_export")


@pytest.mark.parametrize(
    ("mutation", "expected"),
    [
        (lambda document: document.pop("type"), "type"),
        (
            lambda document: document.__setitem__("type", "other_export"),
            "user_data_export",
        ),
        (
            lambda document: document["user"].__setitem__(
                "password_hash", "fictional-forbidden-value"
            ),
            "password_hash",
        ),
    ],
)
def test_user_data_export_schema_rejects_invalid_headers(app, mutation, expected):
    document = deepcopy(_valid_export())
    mutation(document)

    with app.app_context(), pytest.raises(JsonSchemaValidationError) as error:
        validate_json_document(document, "user_data_export")

    assert expected in str(error.value)


def test_user_data_export_schema_allows_future_sections(app):
    document = _valid_export()
    document["data"]["future_section"] = []

    with app.app_context():
        validate_json_document(document, "user_data_export")


def test_array_limit_error_reports_counts_without_reporting_items(app):
    document = _valid_export()
    bundle = {
        "schema_version": "2.0",
        "type": "nutrition_intelligence",
        "foods": [], "templates": [], "logs": [], "authorities": [],
    }
    document["data"]["nutrition_intelligence"] = [bundle, bundle]
    with app.app_context(), pytest.raises(JsonSchemaValidationError) as error:
        validate_json_document(document, "user_data_export")
    assert error.value.errors == [
        "data.nutrition_intelligence: array has 2 items, limit is 1",
    ]


def test_embedded_nutrition_schema_matches_standalone_after_resolving_local_references(app):
    root = Path(app.config["SCHEMA_ROOT"])
    nutrition = json.loads((root / "nutrition_intelligence_2.schema.json").read_text(encoding="utf-8"))
    account = json.loads((root / "user_data_export.schema.json").read_text(encoding="utf-8"))
    embedded = account["properties"]["data"]["properties"]["nutrition_intelligence"]["items"]
    contract = {key: value for key, value in nutrition.items() if key not in {"$id", "$schema", "title", "$defs"}}

    def resolve(schema, value):
        if isinstance(value, dict):
            if set(value) == {"$ref"}:
                assert value["$ref"].startswith("#/")
                target = schema
                for key in value["$ref"][2:].split("/"):
                    target = target[key]
                return resolve(schema, target)
            return {key: resolve(schema, item) for key, item in value.items()}
        if isinstance(value, list):
            return [resolve(schema, item) for item in value]
        return value

    assert resolve(nutrition, contract) == resolve(account, embedded)


def test_checked_schema_validation_can_abort_inside_an_array(app):
    document = _valid_export()
    document["data"]["weigh_ins"] = [{"qa_fictional": n} for n in range(8)]
    visited = 0

    def check():
        nonlocal visited
        visited += 1
        if visited == 4:
            raise TimeoutError("QA validation interrupted")

    with app.app_context():
        with pytest.raises(TimeoutError, match="QA validation interrupted"):
            validate_json_document(document, "user_data_export", checkpoint=check)
        validate_json_document(document, "user_data_export")
    assert visited == 4
