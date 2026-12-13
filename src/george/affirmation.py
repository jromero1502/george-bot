"""¿El mensaje es solo un "sí"? — decide si un plan pendiente se confirma por
código, sin preguntarle al modelo (ver function_app._try_fast_confirm).

Motivo (2026-12): el modelo respondía "Listo, lo ejecuto." sin llamar
confirm_pending y el usuario daba por guardado algo que nunca se ejecutó.
Conservador a propósito: ante cualquier palabra fuera de la lista (un "no", un
ajuste, una pregunta) devuelve False y el turno lo atiende el modelo.
"""
from __future__ import annotations

import re
import unicodedata

_STRONG = frozenset(
    "si sii ok oka okay okey dale adelante confirmo confirmado confirmada ejecuta ejecutalo ejecutalos "
    "ejecutar hazlo hazlos guardalo guardalos guardarlo registralo registralos vamos claro listo va acuerdo "
    "hagale hagamoslo correcto".split()
)
_FILLER = frozenset("por favor pues bien de que lo los george gracias ya todo asi".split())
_MAX_WORDS = 6


def is_affirmation(text: str) -> bool:
    if not text or "?" in text or "¿" in text:
        return False
    if text.strip() in ("👍", "✅", "👌"):
        return True
    folded = "".join(
        c for c in unicodedata.normalize("NFKD", text.casefold()) if not unicodedata.combining(c)
    )
    words = re.findall(r"[a-z0-9]+", folded)
    if not words or len(words) > _MAX_WORDS:
        return False
    return all(w in _STRONG or w in _FILLER for w in words) and any(w in _STRONG for w in words)
