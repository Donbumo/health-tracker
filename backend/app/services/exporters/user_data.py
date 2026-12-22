from datetime import datetime, timezone
from typing import Any, BinaryIO, Callable

from flask import current_app

from app.extensions import db
from app.models import (
    Activity,
    DailyEnergy,
    DailyNutrition,
    ExportRecord,
    FoodProduct,
    MedicalLabReport,
    Recipe,
    Route,
    TrainingPlan,
    TrainingSession,
    UploadedFile,
    User,
    WeighIn,
)
from app.services.exporters.base import (
    BaseExporter,
    ExportArtifact,
    ExportError,
    iter_json_bytes,
    serialize_json,
)
from app.services.exporters.medical_lab import build_medical_lab_document
from app.services.exporters.recipe import build_recipe_export_document
from app.services.exporters.training_session import build_completed_workout_document
from app.services.exporters.weigh_in import build_weigh_in_document
from app.services.exporters.wellness import (
    build_daily_energy_document,
    build_daily_nutrition_document,
)
from app.services.validation import validate_json_document


def _iso(value) -> str | None:
    return value.isoformat() if value is not None else None


def _number(value):
    return float(value) if value is not None else None


def _records(model, user_id: int, *order_by):
    statement = db.select(model).where(model.user_id == user_id)
    if order_by:
        statement = statement.order_by(*order_by)
    return db.session.execute(statement).scalars().all()


def _daily_balances(
    nutrition_records: list[DailyNutrition],
    energy_records: list[DailyEnergy],
) -> list[dict[str, Any]]:
    from app.services.nutrition_intelligence import comparison_value
    nutrition_by_date = {record.date: record for record in nutrition_records}
    energy_by_date = {record.date: record for record in energy_records}
    balances = []
    for target_date in sorted(nutrition_by_date.keys() | energy_by_date.keys()):
        nutrition = nutrition_by_date.get(target_date)
        energy = energy_by_date.get(target_date)
        consumed = comparison_value(nutrition, 'calories')
        expended = energy.total_calories if energy is not None else None
        balances.append(
            {
                "date": target_date.isoformat(),
                "calories_consumed": _number(consumed),
                "calories_expended": _number(expended),
                "balance": (
                    _number(consumed - expended)
                    if consumed is not None and expended is not None
                    else None
                ),
                "complete": consumed is not None and expended is not None,
            }
        )
    return balances


def _training_plan_document(plan: TrainingPlan, user_id: int) -> dict[str, Any]:
    if plan.user_id != user_id:
        raise ExportError("Training plan does not belong to this user")
    versions = []
    for version in plan.versions:
        if version.user_id != user_id:
            raise ExportError("Training plan version does not belong to this user")
        versions.append(
            {
                "id": version.id,
                "version_number": version.version_number,
                "active": version.version_number == plan.active_version_number,
                "schema_version": version.schema_version,
                "sha256": version.sha256,
                "source_file_id": version.source_file_id,
                "created_by_user_id": version.created_by_user_id,
                "change_reason": version.change_reason,
                "created_at": _iso(version.created_at),
                "document": version.content,
            }
        )
    return {
        "id": plan.id,
        "name": plan.name,
        "description": plan.description,
        "active_version_number": plan.active_version_number,
        "gym_active": plan.gym_active,
        "deleted_at": _iso(plan.deleted_at),
        "created_at": _iso(plan.created_at),
        "updated_at": _iso(plan.updated_at),
        "versions": versions,
    }


def _upload_metadata(upload: UploadedFile, user_id: int) -> dict[str, Any]:
    if upload.user_id != user_id:
        raise ExportError("Uploaded file does not belong to this user")
    return {
        "id": upload.id,
        "original_filename": upload.original_filename,
        "source_type": upload.source_type,
        "detected_type": upload.detected_type,
        "import_status": upload.import_status,
        "sha256": upload.sha256,
        "size_bytes": upload.size_bytes,
        "mime_type": upload.mime_type,
        "created_at": _iso(upload.created_at),
    }


def _food_product_document(product: FoodProduct, user_id: int) -> dict[str, Any]:
    if product.user_id != user_id:
        raise ExportError("Food product does not belong to this user")
    data = {
        "id": product.id,
        "name": product.name,
        "source": product.source,
        "is_active": product.is_active,
    }
    for field in (
        "brand",
        "serving_label",
        "notes",
    ):
        value = getattr(product, field)
        if value is not None:
            data[field] = value
    for number_field in (
        "serving_size_g",
        "calories_per_100g",
        "protein_g_per_100g",
        "fat_g_per_100g",
        "carbs_g_per_100g",
        "net_carbs_g_per_100g",
        "fiber_g_per_100g",
        "sodium_mg_per_100g",
    ):
        value = getattr(product, number_field)
        if value is not None:
            data[number_field] = float(value)
    return data


def _activity_document(activity: Activity, user_id: int) -> dict[str, Any]:
    if activity.user_id != user_id:
        raise ExportError("Activity does not belong to this user")
    document = dict(activity.canonical_json)
    document["user_id"] = user_id
    if activity.source_file_id:
        document["source_file_id"] = activity.source_file_id
    validate_json_document(document, "activity")
    return document


def _route_document(route: Route, user_id: int) -> dict[str, Any]:
    if route.user_id != user_id:
        raise ExportError("Route does not belong to this user")
    document = dict(route.canonical_json)
    document["user_id"] = user_id
    if route.source_file_id:
        document["source_file_id"] = route.source_file_id
    validate_json_document(document, "route")
    return document


def _export_record_metadata(record: ExportRecord, user_id: int) -> dict[str, Any]:
    if record.user_id != user_id:
        raise ExportError("Export record does not belong to this user")
    return {
        "id": record.id,
        "domain": record.domain,
        "source_type": record.source_type,
        "source_id": record.source_id,
        "format": record.format,
        "exporter_version": record.exporter_version,
        "filename": record.filename,
        "media_type": record.media_type,
        "size_bytes": record.size_bytes,
        "sha256": record.sha256,
        "status": record.status,
        "warnings": record.warnings_json or [],
        "created_at": _iso(record.created_at),
        "expires_at": _iso(record.expires_at),
        "binary_included": False,
    }


def build_user_data_document(user: User, user_id: int, *, validate_bundle: bool = True) -> dict[str, Any]:
    if user.id != user_id:
        raise ExportError("User export does not belong to this user")

    weigh_ins = _records(WeighIn, user_id, WeighIn.recorded_at, WeighIn.id)
    nutrition = _records(DailyNutrition, user_id, DailyNutrition.date, DailyNutrition.id)
    energy = _records(DailyEnergy, user_id, DailyEnergy.date, DailyEnergy.id)
    from app.services.energy_days import views
    canonical_energy = views(user_id)
    food_products = _records(FoodProduct, user_id, FoodProduct.id)
    recipes = _records(Recipe, user_id, Recipe.id)
    plans = _records(TrainingPlan, user_id, TrainingPlan.created_at, TrainingPlan.id)
    sessions = _records(
        TrainingSession,
        user_id,
        TrainingSession.performed_at,
        TrainingSession.id,
    )
    medical_reports = _records(
        MedicalLabReport,
        user_id,
        MedicalLabReport.date,
        MedicalLabReport.id,
    )
    uploads = _records(UploadedFile, user_id, UploadedFile.created_at, UploadedFile.id)
    activities = _records(Activity, user_id, Activity.started_at, Activity.id)
    routes = _records(Route, user_id, Route.created_at, Route.id)
    export_records = _records(
        ExportRecord,
        user_id,
        ExportRecord.created_at,
        ExportRecord.id,
    )
    from app.models import ExerciseLoadProfile

    load_profiles = _records(ExerciseLoadProfile, user_id, ExerciseLoadProfile.id)

    document = {
        "schema_version": "1.0",
        "type": "user_data_export",
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "user": {
            "id": user.id,
            "email": user.email,
            "role": user.role,
            "display_name": user.display_name,
            "timezone": user.timezone,
            "preferred_load_unit": user.preferred_load_unit,
        },
        "data": {
            "food_products": [
                _food_product_document(product, user_id) for product in food_products
            ],
            "recipes": [build_recipe_export_document(recipe) | {"id": recipe.id} for recipe in recipes if recipe.nutrition_snapshot_json is None],
            "weigh_ins": [
                build_weigh_in_document(record, user_id) for record in weigh_ins
            ],
            "daily_nutrition": [
                build_daily_nutrition_document(record, user_id)
                for record in nutrition
            ],
            "daily_energy": [
                build_daily_energy_document(record, user_id) for record in energy
            ],
            "daily_balances": _daily_balances(nutrition, canonical_energy),
            "training_plans": [
                _training_plan_document(plan, user_id) for plan in plans
            ],
            "training_sessions": [
                build_completed_workout_document(session, user_id)
                for session in sessions
            ],
            "exercise_load_profiles": [
                {
                    "exercise_name": profile.exercise.canonical_name,
                    "load_mode": profile.load_mode,
                    "preferred_unit": profile.preferred_unit,
                    "configuration": profile.configuration_json or {},
                    "quick_increments": profile.quick_increments_json or [],
                }
                for profile in load_profiles
            ],
            "medical_lab_reports": [
                build_medical_lab_document(report, user_id)
                for report in medical_reports
            ],
            "activities": [
                _activity_document(activity, user_id) for activity in activities
            ],
            "routes": [
                _route_document(route, user_id) for route in routes
            ],
            "uploads": [_upload_metadata(upload, user_id) for upload in uploads],
            "export_records": [
                _export_record_metadata(record, user_id) for record in export_records
            ],
        },
    }

    from app.services.nutrition_portability import export_bundle
    bundle = export_bundle(user_id, validate=validate_bundle)
    if bundle is not None:
        document['data']['nutrition_intelligence'] = [bundle]
    return document


class UserDataJsonExporter(BaseExporter):
    format_name = "json"

    def export(self, resource: User, user_id: int) -> ExportArtifact:
        return ExportArtifact(
            content=serialize_json(validated_user_data_document(resource, user_id)),
            mimetype="application/json",
            extension="json",
        )

    def write(
        self, resource: User, user_id: int, output: BinaryIO, *, checkpoint: Callable[[], None] | None = None,
    ) -> None:
        if resource.id != user_id:
            raise ExportError("User export does not belong to this user")
        document = _read_account_snapshot(user_id)
        _validate_account_document(document, checkpoint=checkpoint)
        for chunk in iter_json_bytes(document):
            if checkpoint is not None:
                checkpoint()
            output.write(chunk)


def _read_account_snapshot(user_id: int) -> dict[str, Any]:
    # Login already queried the database. Scope a new session so all domain
    # reads, including lazy relationships, share a fresh consistent snapshot.
    with current_app.app_context():
        engine = db.engine
        if engine.dialect.name in {"mysql", "mariadb"}:
            db.session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        elif engine.dialect.name == "sqlite" and engine.url.database not in {None, "", ":memory:"}:
            # The sqlite driver in legacy mode does not begin on SELECT.
            db.session.connection().exec_driver_sql("BEGIN")
        owner = db.session.get(User, user_id)
        if owner is None:
            raise ExportError("User export owner is unavailable")
        return build_user_data_document(owner, user_id, validate_bundle=False)


def _validate_account_document(
    document: dict[str, Any], *, checkpoint: Callable[[], None] | None = None,
) -> None:
    from app.services.nutrition_portability import validate_bundle

    validate_json_document(document, "user_data_export", checkpoint=checkpoint, reuse_nutrition=True)
    # The account schema already validated the embedded bundle structurally.
    for bundle in document["data"].get("nutrition_intelligence", ()):
        validate_bundle(bundle, validate_schema=False, checkpoint=checkpoint)


def validated_user_data_document(
    user: User, user_id: int, *, checkpoint: Callable[[], None] | None = None,
) -> dict[str, Any]:
    document = build_user_data_document(user, user_id, validate_bundle=False)
    _validate_account_document(document, checkpoint=checkpoint)
    return document
