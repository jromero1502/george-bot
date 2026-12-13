"""`skipIfLogged`: no enviar un recordatorio si lo que pide ya está registrado
(ej. no preguntar por el desayuno si ya hay un desayuno de hoy)."""
from __future__ import annotations

from typing import Any, Optional

from george import dates, record_schema
from george.repositories import records as records_repo


def normalize(condition: Any, type_def: Optional[dict[str, Any]]) -> dict[str, Any]:
    """Valida la condición contra el tipo al crear el recordatorio. {} = sin condición."""
    if not condition:
        return {}
    if type_def is None:
        raise ValueError(f"No existe un tipo de registro con type_key={condition.get('type_key')!r}.")
    filters = condition.get("filters") or []
    record_schema.validate_query(type_def, None, filters)
    date_field = next((f["key"] for f in type_def["fields"] if f["type"] == "date"), None)
    return {"typeKey": type_def["typeKey"], "filters": filters, "dateField": date_field}


def already_logged(tenant_id: str, condition: dict[str, Any], tenant: Optional[dict[str, Any]], now_iso: str) -> bool:
    """¿Hay HOY (día local) un registro que cumpla la condición? Usa la fecha
    propia del tipo si la tiene, si no la de registro."""
    type_def = records_repo.get_record_type(tenant_id, condition["typeKey"])
    if type_def is None:
        return False
    tz = (tenant or {}).get("timezone")
    today = dates.local_day(now_iso, tz)
    filters = list(condition.get("filters") or [])
    bounds: dict[str, Optional[str]] = {"since": None, "until": None}
    date_field = condition.get("dateField")
    if date_field:
        filters += [{"field": date_field, "op": "gte", "value": today}, {"field": date_field, "op": "lte", "value": today}]
    else:
        bounds = {"since": dates.to_utc_iso(today, tz), "until": dates.to_utc_iso(today, tz, end_of_day=True)}
    _, _, value_filters = record_schema.validate_query(type_def, None, filters)
    return records_repo.count_records(tenant_id, type_key=type_def["typeKey"], value_filters=value_filters, **bounds) > 0
