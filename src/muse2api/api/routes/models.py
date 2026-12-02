import time
from typing import Annotated, Any

from fastapi import APIRouter, Depends

from ...core.models import ALIASES, MODELS
from ...services.container import Services
from ..deps import get_services, require_api_key

router = APIRouter(tags=["models"], dependencies=[Depends(require_api_key)])

_CREATED = int(time.time())


@router.get("/v1/models")
async def list_models(svc: Annotated[Services, Depends(get_services)]) -> dict[str, Any]:
    data: list[dict[str, Any]] = [
        {
            "id": c.name,
            "object": "model",
            "created": int(c.created_at),
            "owned_by": "ivo-combo",
            "kind": c.kind,
            "strategy": c.strategy,
        }
        for c in svc.combos.all()
    ]
    data += [
        {"id": m.id, "object": "model", "created": _CREATED, "owned_by": m.owned_by, "kind": m.kind}
        for m in MODELS.values()
    ]
    data += [
        {"id": alias, "object": "model", "created": _CREATED, "owned_by": "muse",
         "kind": MODELS[target].kind, "alias_of": target}
        for alias, target in ALIASES.items()
    ]
    return {"object": "list", "data": data}
