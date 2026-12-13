"""period_summary: resumen diario/semanal calculado por código sobre todos los
tipos de registro, sin el tope de filas de search_records. El modelo solo
redacta; los totales y el detalle salen de aquí."""
from __future__ import annotations

import json
from typing import Any

from george import dates
from george.repositories import records as records_repo
from george.tools.common import ToolContext, ToolError, ToolSpec, require_role, require_tenant

_ROLES = ("owner", "admin", "walker")
_MAX_ROWS_PER_TYPE = 5000
_MAX_DETAIL_ROWS = 300


def _day_of(record: dict[str, Any], date_field: str | None, tz: str | None) -> str | None:
    """Día local del registro: el de su propio campo de fecha, o el de registro."""
    raw = (record.get("values") or {}).get(date_field) if date_field else None
    try:
        return dates.local_day(raw or record.get("occurredAt"), tz)
    except (ValueError, TypeError):
        return None


def summarize(
    type_def: dict[str, Any],
    rows: list[dict[str, Any]],
    since: str,
    until: str,
    tz: str | None,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """(resumen del tipo, filas del rango ordenadas por día). Puro."""
    date_field = next((f["key"] for f in type_def["fields"] if f["type"] == "date"), None)
    numeric = [f["key"] for f in type_def["fields"] if f["type"] == "number"]
    selected = []
    for record in rows:
        day = _day_of(record, date_field, tz)
        if day and since <= day <= until:
            selected.append((day, record))
    if not selected:
        return None, []
    selected.sort(key=lambda pair: (pair[0], str((pair[1].get("values") or {}).get(date_field) or "")))

    by_day: dict[str, dict[str, Any]] = {}
    for day, record in selected:
        bucket = by_day.setdefault(day, {"count": 0, "sums": {}})
        bucket["count"] += 1
        for key in numeric:
            value = (record.get("values") or {}).get(key)
            if isinstance(value, (int, float)):
                bucket["sums"][key] = round(bucket["sums"].get(key, 0) + value, 2)
    measure = type_def.get("measureField")
    total = round(sum(float(r.get("amount") or 0) for _, r in selected), 2)
    summary = {
        "typeKey": type_def["typeKey"],
        "name": type_def.get("name"),
        "measureField": measure,
        "date_basis": date_field or "fecha de registro",
        "count": len(selected),
        "total": total,
        "days_with_data": len(by_day),
        "average_per_day": round(total / len(by_day), 2),
        "by_day": by_day,
    }
    detail = [{"day": day, **(record.get("values") or {}), "id": record["id"]} for day, record in selected]
    return summary, detail


def _period_summary(input_: dict[str, Any], ctx: ToolContext) -> str:
    require_role(ctx, _ROLES, "period_summary")
    tenant_id = require_tenant(ctx)
    tz = (ctx.tenant or {}).get("timezone")
    try:
        since = dates.local_day(str(input_["since"]), tz)
        until = dates.local_day(str(input_.get("until") or input_["since"]), tz)
    except (KeyError, ValueError):
        raise ToolError("'since' y 'until' deben ser fechas YYYY-MM-DD.") from None
    wanted = set(input_.get("type_keys") or [])
    types = records_repo.list_record_types(tenant_id)
    unknown = wanted - {t["typeKey"] for t in types}
    if unknown:
        raise ToolError(f"No existen estos tipos de registro: {', '.join(sorted(unknown))}.")
    # Un 'snapshot' (stock) no se suma en el tiempo: solo entra si lo piden por nombre.
    types = [t for t in types if (t["typeKey"] in wanted if wanted else t.get("mode") == "event")]

    out: dict[str, Any] = {"since": since, "until": until, "types": []}
    detail_left = _MAX_DETAIL_ROWS
    for type_def in types:
        rows, truncated = records_repo.read_all_records(tenant_id, type_def["typeKey"], _MAX_ROWS_PER_TYPE)
        summary, detail = summarize(type_def, rows, since, until, tz)
        if summary is None:
            continue
        if truncated:
            summary["warning"] = "PARCIAL: el tipo tiene más registros de los que se leyeron."
        if input_.get("detail"):
            summary["rows"] = detail[:detail_left]
            if len(detail) > detail_left:
                summary["rows_omitted"] = len(detail) - detail_left
            detail_left -= len(summary["rows"])
        out["types"].append(summary)
    return json.dumps(out, ensure_ascii=False)


TOOLS = [
    ToolSpec(
        name="period_summary",
        description=(
            "Resumen de un día o rango calculado por el sistema sobre TODOS los registros (sin tope de 25): por cada "
            "tipo, conteo, total, promedio por día y sumas de sus campos numéricos día a día. Con detail=true trae "
            "además cada registro. Es la herramienta para 'resumen de hoy/de la semana', 'cómo voy', 'dame todo lo "
            "de la semana'. Usa la fecha propia del registro si el tipo la tiene. Nunca sumes tú a mano: cita estos "
            "totales."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "since": {"type": "string", "description": "Primer día, YYYY-MM-DD"},
                "until": {"type": "string", "description": "Último día incluido; por defecto igual a since"},
                "type_keys": {"type": "array", "items": {"type": "string"}, "description": "Omitir = todos los de eventos"},
                "detail": {"type": "boolean", "description": "true para listar cada registro"},
            },
            "required": ["since"],
            "additionalProperties": False,
        },
        allowed_roles=_ROLES,
        handler=_period_summary,
    )
]
