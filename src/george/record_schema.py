"""Validation for owner-defined record types (custom inventories, attendance
logs, stock snapshots, whatever a tenant needs to track over time) and the
values logged against them. Pure — no Cosmos, no ToolContext — same role as
scheduling.py: tools/records.py calls this and turns a ValueError into a
ToolError.

A type definition has a fixed set of typed `fields`, plus two fields singled
out for reporting: `measureField` (a number field, summed/read in reports)
and `groupField` (any field, used to bucket reports — defaults to a single
implicit "total" bucket when omitted). Both are forced `required=True` on
normalization regardless of what the caller passed, because a record missing
either one can't be aggregated — see repositories/records.py, which stores
them denormalized as `amount`/`groupKey` so report queries stay static
(no dynamic property paths in Cosmos SQL).
"""
from __future__ import annotations

import re
import unicodedata
from datetime import datetime
from typing import Any, Optional

from george import dates
from george.util import utc_now_iso

FIELD_TYPES = ("text", "number", "date", "boolean", "choice")
CLIENT_LINK_MODES = ("none", "optional", "required")
RECORD_MODES = ("snapshot", "event")
MAX_FIELDS = 12
_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
_TOTAL_GROUP_KEY = "total"


def slugify_key(text: str) -> str:
    """Turns arbitrary text (usually a type/field name) into a valid key:
    lowercase, ASCII letters/digits/underscore only, starting with a letter,
    at most 40 chars."""
    slug = re.sub(r"[^a-z0-9]+", "_", text.strip().lower()).strip("_")
    if not slug:
        slug = "campo"
    if not slug[0].isalpha():
        slug = f"x_{slug}"
    return slug[:40]


def _validate_field(field_in: dict[str, Any]) -> dict[str, Any]:
    key = field_in.get("key")
    if not key or not isinstance(key, str):
        raise ValueError("Cada campo necesita una 'key'.")
    key = key.strip().lower()
    if not _KEY_RE.match(key):
        raise ValueError(
            f"Clave de campo invalida: {key!r}. Debe empezar con una letra minuscula y contener solo "
            "letras, numeros y guion bajo (maximo 40 caracteres)."
        )

    field_type = field_in.get("type")
    if field_type not in FIELD_TYPES:
        raise ValueError(f"Tipo de campo desconocido {field_type!r} en {key!r}. Usa uno de: {', '.join(FIELD_TYPES)}.")

    choices = field_in.get("choices")
    if field_type == "choice":
        if not choices or not isinstance(choices, list):
            raise ValueError(f"El campo {key!r} es de tipo 'choice' pero no tiene 'choices'.")
        choices = [str(c) for c in choices]
    else:
        choices = None

    return {
        "key": key,
        "label": field_in.get("label") or key,
        "type": field_type,
        "required": bool(field_in.get("required")),
        "choices": choices,
        "unit": field_in.get("unit") or None,
    }


def validate_type_definition(input_: dict[str, Any]) -> dict[str, Any]:
    """Normalizes and validates a type definition. Raises ValueError with a
    user-facing message on any problem. Returns the dict shape to persist
    (see repositories/records.py::upsert_record_type)."""
    name = (input_.get("name") or "").strip()
    if not name:
        raise ValueError("El tipo de registro necesita un 'name'.")

    type_key = (input_.get("type_key") or slugify_key(name)).strip().lower()
    if not _KEY_RE.match(type_key):
        raise ValueError(
            f"type_key invalido: {type_key!r}. Debe empezar con una letra minuscula y contener solo letras, "
            "numeros y guion bajo (maximo 40 caracteres)."
        )

    mode = input_.get("mode") or "event"
    if mode not in RECORD_MODES:
        raise ValueError(f"mode debe ser uno de: {', '.join(RECORD_MODES)} (recibido {mode!r}).")

    fields_in = input_.get("fields") or []
    if not fields_in:
        raise ValueError("Un tipo de registro necesita al menos un campo en 'fields'.")
    if len(fields_in) > MAX_FIELDS:
        raise ValueError(f"Maximo {MAX_FIELDS} campos por tipo de registro (recibidos {len(fields_in)}).")

    fields: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    for field_in in fields_in:
        field = _validate_field(field_in)
        if field["key"] in seen_keys:
            raise ValueError(f"Clave de campo repetida: {field['key']!r}.")
        seen_keys.add(field["key"])
        fields.append(field)

    fields_by_key = {f["key"]: f for f in fields}

    measure_field = input_.get("measure_field")
    if not measure_field:
        raise ValueError("measure_field es obligatorio: indica que campo numerico se agrega en los reportes.")
    measure_def = fields_by_key.get(measure_field)
    if measure_def is None:
        raise ValueError(f"measure_field {measure_field!r} no corresponde a ningun campo declarado en 'fields'.")
    if measure_def["type"] != "number":
        raise ValueError(f"measure_field debe ser un campo de tipo 'number' (el campo {measure_field!r} es {measure_def['type']!r}).")
    measure_def["required"] = True  # a record missing the measured field can't be aggregated

    group_field = input_.get("group_field") or None
    if group_field is not None:
        group_def = fields_by_key.get(group_field)
        if group_def is None:
            raise ValueError(f"group_field {group_field!r} no corresponde a ningun campo declarado en 'fields'.")
        group_def["required"] = True  # ungrouped records would collapse into a misleading bucket

    client_link = input_.get("client_link") or "none"
    if client_link not in CLIENT_LINK_MODES:
        raise ValueError(f"client_link debe ser uno de: {', '.join(CLIENT_LINK_MODES)} (recibido {client_link!r}).")

    return {
        "typeKey": type_key,
        "name": name,
        "mode": mode,
        "description": input_.get("description") or None,
        "fields": fields,
        "measureField": measure_field,
        "groupField": group_field,
        "clientLink": client_link,
    }


def derive_period(occurred_at: str, tz_name: Optional[str] = None) -> str:
    """YYYY-MM in the business's timezone, same convention as finance.period."""
    return dates.local_day(occurred_at, tz_name)[:7]


# What the model writes when it has no value for a field.
_BLANK = ("", "-", "—", "n/a")


def _is_blank(raw: Any) -> bool:
    return raw is None or (isinstance(raw, str) and raw.strip().lower() in _BLANK)


def _fold(text: str) -> str:
    """Case/accent-insensitive key, to match a choice as written by a person."""
    decomposed = unicodedata.normalize("NFKD", text.strip().casefold())
    return "".join(c for c in decomposed if not unicodedata.combining(c))


def match_choice(raw: Any, choices: list[str]) -> Optional[str]:
    if raw in choices:
        return raw
    if not isinstance(raw, str):
        return None
    return next((c for c in choices if _fold(c) == _fold(raw)), None)


PERIOD_GROUP = "period"
# Operator names the model sees -> Cosmos SQL. The repo re-checks against this
# map's values before interpolating, so nothing else can reach the query text.
FILTER_OPS = {"eq": "=", "ne": "!=", "gt": ">", "gte": ">=", "lt": "<", "lte": "<="}
_ORDERED_KINDS = ("number", "date")  # types that admit gt/gte/lt/lte
DATE_BUCKETS = {"day": 10, "month": 7, "year": 4}  # SUBSTRING length of an ISO date
MAX_FILTERS = 10


def _coerce_filter_value(key: str, ftype: str, raw: Any) -> Any:
    if ftype == "number":
        try:
            return float(raw)
        except (TypeError, ValueError):
            raise ValueError(f"El filtro {key!r} debe ser numerico (recibido {raw!r}).") from None
    if ftype == "boolean":
        if not isinstance(raw, bool):
            raise ValueError(f"El filtro {key!r} debe ser verdadero/falso (recibido {raw!r}).")
        return raw
    if ftype == "date":
        try:
            datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        except ValueError:
            raise ValueError(f"El filtro {key!r} debe ser una fecha ISO-8601, ej. 2026-10-31 (recibido {raw!r}).") from None
        return str(raw)
    return str(raw)


def validate_query(
    type_def: dict[str, Any],
    group_by: Optional[str],
    filters: Any,
    date_bucket: Optional[str] = None,
) -> tuple[Optional[str], Optional[int], list[dict[str, Any]]]:
    """Validates a dynamic group_by / filters / date_bucket against the type's
    declared fields. This is the injection boundary: repositories/records.py
    interpolates field keys and operators into the Cosmos query text (Cosmos
    can't parametrize a property path or an operator), so only keys that exist
    in `type_def['fields']` (which already match _KEY_RE) and operators from
    FILTER_OPS may get through. Values are coerced to the field's type and
    always travel as query parameters.

    `filters` is a list of {"field", "op" (default "eq"), "value"}; the older
    {field: value} dict (equality only) is still accepted. Ranges are several
    conditions on one field (gte + lte). gt/gte/lt/lte only on number/date
    fields. A date condition whose value is a bare date (YYYY-MM-DD) compares
    by calendar day, so lte 2026-10-31 includes records stored with a time.

    Returns (group_by, bucket_len, conditions). group_by is None (the type's
    groupField), 'period' (system date), or a field key; bucket_len is the
    SUBSTRING length when group_by is a date field (day/month/year, default
    month), else None. Each condition: {key, op (SQL), value, kind, day}."""
    fields_by_key = {f["key"]: f for f in type_def["fields"]}
    valid = ", ".join(fields_by_key)

    bucket_len: Optional[int] = None
    if group_by in (None, ""):
        group = None
    elif group_by == PERIOD_GROUP:
        group = group_by
    elif group_by in fields_by_key:
        group = group_by
        if fields_by_key[group_by]["type"] == "date":
            bucket = date_bucket or "month"
            if bucket not in DATE_BUCKETS:
                raise ValueError(f"date_bucket debe ser uno de: {', '.join(DATE_BUCKETS)} (recibido {bucket!r}).")
            bucket_len = DATE_BUCKETS[bucket]
    else:
        raise ValueError(f"group_by invalido: {group_by!r}. Usa 'period' o uno de: {valid}.")

    if filters in (None, "", [], {}):
        items: list[dict[str, Any]] = []
    elif isinstance(filters, dict):
        items = [{"field": k, "op": "eq", "value": v} for k, v in filters.items()]
    elif isinstance(filters, list) and all(isinstance(i, dict) for i in filters):
        items = filters
    else:
        raise ValueError("'filters' debe ser una lista de {field, op, value}.")
    if len(items) > MAX_FILTERS:
        raise ValueError(f"Maximo {MAX_FILTERS} filtros por consulta.")

    conditions: list[dict[str, Any]] = []
    for item in items:
        key = item.get("field")
        field = fields_by_key.get(key)
        if field is None:
            raise ValueError(f"No se puede filtrar por {key!r}: no es un campo del tipo. Campos validos: {valid}.")
        op = item.get("op") or "eq"
        if op not in FILTER_OPS:
            raise ValueError(f"op invalido: {op!r}. Usa uno de: {', '.join(FILTER_OPS)}.")
        if op in ("gt", "gte", "lt", "lte") and field["type"] not in _ORDERED_KINDS:
            raise ValueError(f"El operador {op!r} solo aplica a campos number o date (el campo {key!r} es {field['type']!r}).")
        if "value" not in item:
            raise ValueError(f"Falta 'value' en el filtro de {key!r}.")
        value = _coerce_filter_value(key, field["type"], item["value"])
        conditions.append(
            {
                "key": key,
                "op": FILTER_OPS[op],
                "value": value,
                "kind": field["type"],
                "day": field["type"] == "date" and len(str(value)) == 10,
            }
        )
    return group, bucket_len, conditions


def coerce_values(
    type_def: dict[str, Any],
    values_in: dict[str, Any],
    occurred_at_in: Optional[str] = None,
    tz_name: Optional[str] = None,
) -> tuple[dict[str, Any], float, str, str, str]:
    """Validates `values_in` against `type_def['fields']` and derives the
    denormalized (amount, groupKey) plus (occurredAt, period). Raises
    ValueError on any problem. Returns (values, amount, group_key,
    occurred_at, period)."""
    if not isinstance(values_in, dict):
        raise ValueError("'values' debe ser un objeto con los campos del tipo de registro.")

    fields_by_key = {f["key"]: f for f in type_def["fields"]}
    unknown = set(values_in) - set(fields_by_key)
    if unknown:
        raise ValueError(
            f"Campos desconocidos para el tipo {type_def['typeKey']!r}: {', '.join(sorted(unknown))}. "
            f"Campos validos: {', '.join(fields_by_key)}."
        )

    values: dict[str, Any] = {}
    for key, field in fields_by_key.items():
        if key not in values_in or _is_blank(values_in[key]):
            if field["required"]:
                raise ValueError(f"Falta el campo obligatorio {key!r} ({field['label']}).")
            continue
        raw = values_in[key]
        if field["type"] == "number":
            try:
                values[key] = float(raw)
            except (TypeError, ValueError):
                raise ValueError(f"El campo {key!r} debe ser numerico (recibido {raw!r}).") from None
        elif field["type"] == "boolean":
            if not isinstance(raw, bool):
                raise ValueError(f"El campo {key!r} debe ser verdadero/falso (recibido {raw!r}).")
            values[key] = raw
        elif field["type"] == "choice":
            choice = match_choice(raw, field["choices"] or [])
            if choice is None:
                raise ValueError(f"El campo {key!r} debe ser uno de: {', '.join(field['choices'] or [])} (recibido {raw!r}).")
            values[key] = choice
        elif field["type"] == "date":
            try:
                parsed = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
            except ValueError:
                raise ValueError(f"El campo {key!r} debe ser una fecha ISO-8601 (recibido {raw!r}).") from None
            # Owner dates are compared by calendar day (SUBSTRING), so a timestamp in
            # another zone is stored in the business's own.
            values[key] = dates.to_local_iso(str(raw), tz_name) if parsed.tzinfo else raw
        else:  # text
            values[key] = str(raw)

    if occurred_at_in:
        try:
            occurred_at = dates.to_utc_iso(occurred_at_in, tz_name)
        except ValueError:
            raise ValueError(f"occurred_at debe ser una fecha ISO-8601 (recibido {occurred_at_in!r}).") from None
    else:
        occurred_at = utc_now_iso()

    amount = float(values[type_def["measureField"]])
    group_key = str(values[type_def["groupField"]]) if type_def.get("groupField") else _TOTAL_GROUP_KEY
    period = derive_period(occurred_at, tz_name)

    return values, amount, group_key, occurred_at, period
