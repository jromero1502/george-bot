"""Revisa los registros propios (`records`): fechas en formato antiguo y
posibles duplicados.

    python scripts/audit_records.py --endpoint https://<cuenta>.documents.azure.com:443/
    python scripts/audit_records.py --endpoint ... --apply

Sin --apply solo informa. --apply reescribe `occurredAt` a UTC y recalcula
`period` en la zona de cada negocio (idempotente; no toca `values`). NUNCA
borra: los duplicados se listan para que su dueño decida (ej. pidiéndole a
George que los elimine). Usa tu `az login` (rol de datos de Cosmos, ver CLAUDE.md).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
# george.config reads these at import; this script uses none of them.
for _name in (
    "COSMOS_ENDPOINT", "TELEGRAM_BOT_TOKEN", "TELEGRAM_WEBHOOK_SECRET", "TELEGRAM_WEBHOOK_PATH",
    "ANTHROPIC_API_KEY", "GROQ_API_KEY", "DOCUMENT_INTELLIGENCE_ENDPOINT", "PLATFORM_ADMIN_CHAT_ID",
):
    os.environ.setdefault(_name, "unused")

from azure.core import MatchConditions  # noqa: E402
from azure.cosmos import CosmosClient  # noqa: E402
from azure.identity import DefaultAzureCredential  # noqa: E402

from george import dates, record_schema  # noqa: E402


def normalized(record: dict, tz_name: str | None) -> tuple[str, str] | None:
    """(occurredAt, period) as they should be stored, or None if already right."""
    occurred_at = dates.to_utc_iso(record["occurredAt"], tz_name)
    period = record_schema.derive_period(occurred_at, tz_name)
    if occurred_at == record.get("occurredAt") and period == record.get("period"):
        return None
    return occurred_at, period


def duplicate_groups(records: list[dict], types: dict, timezones: dict | None = None) -> list[list[dict]]:
    """Same type, same client, same local day and same values, ignoring free-text
    note fields (a double load rarely repeats the note word for word)."""
    groups: dict[tuple, list[dict]] = defaultdict(list)
    for r in records:
        type_def = types.get((r["tenantId"], r["typeKey"])) or {}
        date_key = next((f["key"] for f in type_def.get("fields", []) if f["type"] == "date"), None)
        values = r.get("values") or {}
        stamp = values.get(date_key) or r.get("occurredAt")
        day = dates.local_day(stamp, (timezones or {}).get(r["tenantId"]))
        core = {k: v for k, v in values.items() if not k.startswith("nota")}
        groups[(r["tenantId"], r["typeKey"], r.get("clientId"), day, json.dumps(core, sort_keys=True))].append(r)
    return [sorted(g, key=lambda x: x.get("createdAt", "")) for g in groups.values() if len(g) > 1]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--endpoint", required=True)
    parser.add_argument("--database", default="george")
    parser.add_argument("--apply", action="store_true", help="normaliza fechas (no borra nada)")
    args = parser.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")

    db = CosmosClient(args.endpoint, DefaultAzureCredential()).get_database_client(args.database)
    tenants = {
        t["id"]: t
        for t in db.get_container_client("tenants").query_items("SELECT * FROM c", enable_cross_partition_query=True)
    }
    container = db.get_container_client("records")
    docs = list(container.query_items("SELECT * FROM c", enable_cross_partition_query=True))
    types = {(d["tenantId"], d["typeKey"]): d for d in docs if d.get("docType") == "type_definition"}
    records = [d for d in docs if d.get("docType") == "record"]

    changes = []
    for r in records:
        fixed = normalized(r, (tenants.get(r["tenantId"]) or {}).get("timezone"))
        if fixed:
            changes.append((r, *fixed))
    moved = sum(1 for r, _, period in changes if period != r.get("period"))
    print(f"{len(records)} registros; {len(changes)} con fecha en formato antiguo ({moved} cambian de periodo).")

    if args.apply:
        for r, occurred_at, period in changes:
            container.replace_item(
                item=r["id"],
                body={**r, "occurredAt": occurred_at, "period": period},
                etag=r["_etag"],
                match_condition=MatchConditions.IfNotModified,
            )
        print(f"Normalizados {len(changes)} registros.")
    elif changes:
        print("Ejecuta con --apply para normalizarlos.")

    groups = duplicate_groups(records, types, {i: t.get("timezone") for i, t in tenants.items()})
    print(f"\n{len(groups)} grupos de posibles duplicados (revísalos; este script no borra):")
    for group in groups:
        first = group[0]
        name = (tenants.get(first["tenantId"]) or {}).get("name", first["tenantId"])
        print(f"\n- {name} / {first['typeKey']} ({len(group)} copias)")
        for r in group:
            values = json.dumps(r.get("values"), ensure_ascii=False)
            print(f"    {r['id']}  creado {r.get('createdAt')}  {values[:160]}")


if __name__ == "__main__":
    main()
