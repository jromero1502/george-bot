"""set_business_profile: perfil y objetivos del negocio (george/profile.py).
Owner-only, igual que las reglas: entra en el prompt de todas las conversaciones."""
from __future__ import annotations

import json
from typing import Any

from george import profile
from george.repositories import tenants as tenants_repo
from george.tools.common import ToolContext, ToolError, ToolSpec, require_role, require_tenant

_ROLES = ("owner",)


def _set_profile(input_: dict[str, Any], ctx: ToolContext) -> str:
    require_role(ctx, _ROLES, "set_business_profile")
    tenant_id = require_tenant(ctx)
    try:
        saved = tenants_repo.update_profile(tenant_id, lambda cur: profile.apply_entries(cur, input_.get("entries")))
    except (ValueError, LookupError) as exc:
        raise ToolError(str(exc)) from None
    return json.dumps({"profile": saved}, ensure_ascii=False)


TOOLS = [
    ToolSpec(
        name="set_business_profile",
        description=(
            "Guarda o actualiza datos estables del negocio o de la persona que sigue (perfil y objetivos): ej. "
            "edad, estatura, peso, objetivo de calorías, meta mensual de ventas. Úsala en vez de una regla de "
            "negocio para DATOS; las reglas son para comportamiento. Una entrada por dato; value vacío lo borra."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "entries": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {"key": {"type": "string"}, "value": {"type": "string"}},
                        "required": ["key", "value"],
                        "additionalProperties": False,
                    },
                }
            },
            "required": ["entries"],
            "additionalProperties": False,
        },
        allowed_roles=_ROLES,
        handler=_set_profile,
    )
]
