import json
from collections import OrderedDict
from contextvars import ContextVar
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable

from flask import current_app
from jsonschema import Draft202012Validator, FormatChecker, validators
from jsonschema.exceptions import SchemaError


class JsonSchemaValidationError(ValueError):
    def __init__(self, errors: list[str], *, schema_name: str | None = None):
        self.errors = errors
        self.schema_name = schema_name
        super().__init__("; ".join(errors))


_checkpoint: ContextVar[Callable[[], None] | None] = ContextVar("json_validation_checkpoint", default=None)
_nutrition_refs: ContextVar[OrderedDict | None] = ContextVar("json_validation_nutrition_refs", default=None)
_REPEATED_NUTRITION_REFS = frozenset({
    "#/$defs/ni_ingredient", "#/$defs/ni_summary", "#/$defs/ni_summary_value",
    "#/$defs/ni_vector", "#/$defs/ni_value",
})


def _checked_items(validator, items, instance, schema):
    checkpoint = _checkpoint.get()
    if checkpoint is None or items is False:
        yield from Draft202012Validator.VALIDATORS["items"](validator, items, instance, schema)
    elif validator.is_type(instance, "array"):
        # Keep Draft 2020-12's prefixItems semantics and the same error paths.
        for index in range(len(schema.get("prefixItems", ())), len(instance)):
            checkpoint()
            yield from validator.descend(instance[index], items, path=index)


def _checked_reference(validator, reference, instance, schema):
    validate_reference = Draft202012Validator.VALIDATORS["$ref"]
    cache = _nutrition_refs.get()
    if cache is None or reference not in _REPEATED_NUTRITION_REFS or not isinstance(instance, dict):
        yield from validate_reference(validator, reference, instance, schema)
        return
    try:
        value = json.dumps(instance, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError):
        yield from validate_reference(validator, reference, instance, schema)
        return
    if len(value) > 32 * 1024:
        yield from validate_reference(validator, reference, instance, schema)
        return
    key = (reference, value)
    # An exact hit is safe only for a node previously validated in this same
    # document against the same local definition. Never cache errors.
    if key in cache and cache[key] == instance:
        cache.move_to_end(key)
        return
    errors = list(validate_reference(validator, reference, instance, schema))
    if errors:
        yield from errors
    else:
        cache[key] = instance
        cache.move_to_end(key)
        if len(cache) > 256:
            cache.popitem(last=False)


_CheckedValidator = validators.extend(
    Draft202012Validator, {"items": _checked_items, "$ref": _checked_reference},
)


def _schema_filename(schema_name: str) -> str:
    if not schema_name or Path(schema_name).name != schema_name:
        raise ValueError("schema_name must not contain a path")
    return schema_name if schema_name.endswith(".schema.json") else f"{schema_name}.schema.json"


@lru_cache(maxsize=32)
def _load_validator(schema_root: str, schema_name: str, checked: bool = False) -> Draft202012Validator:
    schema_path = Path(schema_root) / _schema_filename(schema_name)
    if not schema_path.is_file():
        raise FileNotFoundError(f"JSON Schema not found: {schema_path}")

    with schema_path.open(encoding="utf-8") as schema_file:
        schema = json.load(schema_file)

    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError as error:
        raise RuntimeError(f"Invalid JSON Schema: {schema_path}") from error

    validator_class = _CheckedValidator if checked else Draft202012Validator
    return validator_class(schema, format_checker=FormatChecker())


def validate_json_document(
    document: dict[str, Any], schema_name: str, *, checkpoint: Callable[[], None] | None = None,
    reuse_nutrition: bool = False,
) -> None:
    reuse_nutrition = reuse_nutrition and schema_name == "user_data_export"
    validator = _load_validator(
        str(current_app.config["SCHEMA_ROOT"]), schema_name, checkpoint is not None or reuse_nutrition,
    )
    checkpoint_token = _checkpoint.set(checkpoint)
    cache_token = _nutrition_refs.set(OrderedDict() if reuse_nutrition else None)
    try:
        if checkpoint is not None:
            checkpoint()
        validation_errors = sorted(
            validator.iter_errors(document),
            key=lambda error: [str(part) for part in error.absolute_path],
        )
    finally:
        _nutrition_refs.reset(cache_token)
        _checkpoint.reset(checkpoint_token)
    if not validation_errors:
        return

    messages = []
    for error in validation_errors:
        location = ".".join(str(part) for part in error.absolute_path) or "$"
        if error.validator == "maxItems":
            messages.append(f"{location}: array has {len(error.instance)} items, limit is {error.validator_value}")
        else:
            messages.append(f"{location}: {error.message}")
    raise JsonSchemaValidationError(messages, schema_name=schema_name)
