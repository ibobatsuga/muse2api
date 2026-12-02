"""General background Task API (Phase 2 — Section 5.2.1 & 7.2).

Exposes ``POST /v1/tasks``, ``GET /v1/tasks/{task_id}``, ``GET /v1/tasks``,
and ``DELETE /v1/tasks/{task_id}`` with HMAC-signed webhooks and idempotency keys.
"""

from __future__ import annotations

import asyncio
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse

from ...core.media import load_image_ref
from ...core.models import resolve_any_model
from ...core.prompt import flatten_messages, message_turns
from ...drivers.base import ChatRequest, ImageRequest, InputImage, ProgressCallback, VideoRequest
from ...errors import InvalidRequest, NotFound
from ...services.container import Services
from ...services.gateway import last_call_meta
from ...services.tasks import fingerprint_request
from ..deps import (
    conversation_key,
    enforce_model_access,
    get_services,
    public_base,
    require_api_key,
)
from ..schemas import TaskCreateRequest

router = APIRouter(tags=["tasks"], dependencies=[Depends(require_api_key)])


def _collect_image_refs(body: TaskCreateRequest) -> list[str]:
    refs: list[str] = []
    if body.images:
        refs.extend(body.images)
    if isinstance(body.image, list):
        refs.extend(body.image)
    elif isinstance(body.image, str) and body.image.strip():
        refs.append(body.image)
    return refs


@router.post("/v1/tasks", status_code=202, response_model=None)
async def create_task(
    body: TaskCreateRequest,
    request: Request,
    svc: Annotated[Services, Depends(get_services)],
) -> JSONResponse:
    request.state.model = body.model
    spec = resolve_any_model(body.model, combos=svc.combos)
    enforce_model_access(request, body.model, spec.id, is_combo=spec.is_combo)

    raw_refs = _collect_image_refs(body)
    if len(raw_refs) > 4:
        raise InvalidRequest("at most 4 reference images are supported")

    prompt_text = body.prompt.strip()
    turns: list[tuple[str, str]] = []
    if body.messages:
        dumped = [m.model_dump() for m in body.messages]
        flat = flatten_messages(dumped)
        prompt_text = flat.text or prompt_text
        raw_refs.extend(flat.images)
        turns = message_turns(dumped)

    if not prompt_text and not raw_refs:
        raise InvalidRequest("prompt or messages must not be empty")

    owner_key_id = str(getattr(request.state, "key_id", "anon"))
    eff_size = body.ratio or body.size
    eff_dur = body.duration or body.seconds

    fp = fingerprint_request({
        "endpoint": "/v1/tasks",
        "model": body.model or spec.id,
        "kind": spec.kind,
        "prompt": prompt_text,
        "size": eff_size,
        "duration": eff_dur,
        "n": body.n,
        "images": raw_refs,
        "new_chat": body.new_chat,
        "user": body.user,
        "webhook_url": body.webhook_url,
    })

    existing = svc.tasks.check_idempotency(
        owner_key_id=owner_key_id,
        idempotency_key=body.idempotency_key,
        fingerprint=fp,
    )
    if existing is not None:
        request.state.task_id = existing.id
        return JSONResponse(existing.public_view(), status_code=200)

    loaded_images = [InputImage(*(await load_image_ref(ref))) for ref in raw_refs]
    base = public_base(request)
    conv_hint = None if body.new_chat else conversation_key(request, body.user)
    effective_model_name = body.model or spec.id

    async def runner(progress: ProgressCallback) -> dict[str, Any]:
        if spec.kind == "chat":
            progress(15)
            chat_req = ChatRequest(
                prompt=prompt_text,
                model=effective_model_name,
                images=loaded_images,
                timeout=svc.settings.chat_timeout,
                first_token_timeout=svc.settings.first_token_timeout,
                conversation_hint=conv_hint,
                turns=turns or [("user", prompt_text)],
                cancel=asyncio.Event(),
            )
            reply = await svc.gateway.chat_complete(chat_req)
            meta = last_call_meta.get() or {}
            return {
                "text": reply,
                "account_id": meta.get("account_id"),
                "thread_url": meta.get("thread_url"),
                "media": [],
                "partial": False,
            }

        if spec.kind == "image":
            progress(15)
            img_req = ImageRequest(
                prompt=prompt_text,
                model=effective_model_name,
                size=eff_size,
                n=body.n,
                reference_images=loaded_images,
                timeout=svc.settings.image_timeout,
                on_progress=progress,
            )
            results = await svc.gateway.generate_image(img_req)
            meta = last_call_meta.get() or {}
            media_items: list[dict[str, Any]] = []
            for r in results:
                fname = svc.media.save(r.data, r.mime, prefix="img")
                media_items.append({
                    "url": f"{base}/v1/media/{fname}",
                    "mime": r.mime,
                    "kind": "image",
                    "width": r.width,
                    "height": r.height,
                })
            return {
                "url": media_items[-1]["url"] if media_items else None,
                "media": media_items,
                "account_id": meta.get("account_id"),
                "thread_url": meta.get("thread_url"),
                "partial": False,
            }

        # spec.kind == "video"
        vid_req = VideoRequest(
            prompt=prompt_text,
            model=effective_model_name,
            size=eff_size,
            duration=eff_dur,
            first_frame=loaded_images[0] if loaded_images else None,
            timeout=svc.settings.video_timeout,
            on_progress=progress,
        )
        res = await svc.gateway.generate_video(vid_req)
        meta = last_call_meta.get() or {}
        fname = svc.media.save(res.data, res.mime, prefix="vid")
        url = f"{base}/v1/media/{fname}"
        return {
            "url": url,
            "mime": res.mime,
            "width": res.width,
            "height": res.height,
            "media": [{"url": url, "mime": res.mime, "kind": "video"}],
            "account_id": meta.get("account_id"),
            "thread_url": meta.get("thread_url"),
            "partial": False,
        }

    req_meta: dict[str, Any] = {
        "model": effective_model_name,
        "prompt": prompt_text,
        "size": eff_size,
        "duration": eff_dur,
        "n": body.n,
        "new_chat": body.new_chat,
        "images": len(loaded_images),
    }
    task = svc.tasks.submit(
        spec.kind,
        req_meta,
        runner,
        model=effective_model_name,
        webhook_url=body.webhook_url,
        webhook_secret=body.webhook_secret,
        idempotency_key=body.idempotency_key,
        owner_key_id=owner_key_id,
        request_fingerprint=fp,
    )
    request.state.task_id = task.id
    return JSONResponse(task.public_view(), status_code=202)


@router.get("/v1/tasks")
async def list_public_tasks(
    svc: Annotated[Services, Depends(get_services)],
    limit: int = Query(default=20, ge=1, le=100),
) -> dict[str, Any]:
    return {
        "object": "list",
        "data": [t.public_view() for t in svc.tasks.list(limit=limit)],
    }


@router.get("/v1/tasks/{task_id}")
async def get_public_task(
    task_id: str,
    request: Request,
    svc: Annotated[Services, Depends(get_services)],
) -> dict[str, Any]:
    task = svc.tasks.get(task_id)
    if task is None:
        raise NotFound(f"task '{task_id}' not found")
    request.state.model = task.model or task.request.get("model")
    return task.public_view()


@router.delete("/v1/tasks/{task_id}")
async def cancel_public_task(
    task_id: str,
    request: Request,
    svc: Annotated[Services, Depends(get_services)],
) -> dict[str, Any]:
    task = svc.tasks.get(task_id)
    if task is None:
        raise NotFound(f"task '{task_id}' not found")
    request.state.model = task.model or task.request.get("model")
    await svc.tasks.cancel(task_id)
    return task.public_view()
