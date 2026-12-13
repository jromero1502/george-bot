"""Fechas en la zona del negocio.

Cosmos guarda `occurredAt` como texto y las consultas comparan cadenas, así que
todo lo que se guarda o se usa en un rango tiene que estar en el MISMO formato:
UTC con sufijo Z. El usuario, en cambio, piensa en hora local ("hoy", "ayer").
Este módulo es la única frontera entre ambos. Incidente real (2026-12): un
`until` con offset -05:00 comparado contra fechas en Z dejaba fuera todo lo
registrado después de las 7 p. m., George creía que no se había guardado y lo
volvía a crear.
"""
from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

from george.config import settings

_DAYS = ("lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo")
_MONTHS = (
    "enero", "febrero", "marzo", "abril", "mayo", "junio",
    "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre",
)


def zone(tz_name: Optional[str] = None) -> ZoneInfo:
    return ZoneInfo(tz_name or settings.default_timezone)


def parse(value: str, tz_name: Optional[str] = None) -> datetime:
    """ISO-8601 -> datetime con zona. Sin offset se entiende hora local del negocio."""
    dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=zone(tz_name))


def to_utc_iso(value: str, tz_name: Optional[str] = None, end_of_day: bool = False) -> str:
    """Formato canónico de almacenamiento y de rangos: 'AAAA-MM-DDTHH:MM:SSZ'.
    Una fecha sola es el inicio (o el final, con end_of_day) de ese día local."""
    text = str(value).strip()
    if len(text) == 10:
        day = datetime.fromisoformat(text).date()
        dt = datetime.combine(day, time(23, 59, 59) if end_of_day else time(0, 0), zone(tz_name))
    else:
        dt = parse(text, tz_name)
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def to_local_iso(value: str, tz_name: Optional[str] = None) -> str:
    return parse(value, tz_name).astimezone(zone(tz_name)).isoformat(timespec="seconds")


def local_day(value: str, tz_name: Optional[str] = None) -> str:
    """'AAAA-MM-DD' local de una fecha o fecha-hora."""
    text = str(value)
    return text if len(text) == 10 else to_local_iso(text, tz_name)[:10]


def long_date(dt: datetime) -> str:
    return f"{_DAYS[dt.weekday()]} {dt.day} de {_MONTHS[dt.month - 1]} de {dt.year}"


def short_stamp(dt: datetime) -> str:
    return f"{_DAYS[dt.weekday()][:3]} {dt.day:02d}/{dt.month:02d} {dt.hour:02d}:{dt.minute:02d}"


def now_block(tz_name: Optional[str] = None, now: Optional[datetime] = None) -> str:
    """Fecha actual en español + los días anteriores ya calculados: el modelo
    se equivocaba de día de la semana calculándolos él."""
    current = (now or datetime.now(timezone.utc)).astimezone(zone(tz_name))
    recent = ", ".join(
        f"{_DAYS[d.weekday()]} {d.isoformat()}" for d in (current.date() - timedelta(days=n) for n in range(1, 8))
    )
    return (
        f"Hoy es {long_date(current)}, {current:%H:%M} (fecha ISO {current.date().isoformat()}). "
        f"Días anteriores: {recent}."
    )
