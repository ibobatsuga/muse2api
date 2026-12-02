from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request

from ...core.media import load_image_ref
from ...core.models import resolve_model
from ...drivers.base import InputImage, ProgressCallback, VideoRequest
from ...errors import NotFound
from ...services.container import Services
from ...services.gateway import last_call_meta
from ...services.tasks import Task, fingerprint_request
from ..deps import enforce_model_access, get_services, public_base, require_api_key
from ..schemas import VideoCreateRequest

router = APIRouter(tags=["videos"], dependencies=[Depends(require_api_key)])


def _task_view(task: Task) -> dict[str, Any]:
    return {
        "id": task.id,
        "object": "video",
        "status": task.status.value,
        "progress": task.progress,
        "created_at": int(task.created_at),
        "model": task.model or task.request.get("model"),
        "result": task.result,
        "error": task.error,
        "webhook_status": task.webhook_status,
    }


@router.post("/v1/videos")
async def create_video(body: VideoCreateRequest, request: Request,
                       svc: Annotated[Services, Depends(get_services)]) -> dict[str, Any]:
    request.state.model = body.model  # logged even if it does not resolve
    spec = resolve_model(body.model, "video", combos=svc.combos)
    enforce_model_access(request, body.model, spec.id, is_combo=spec.is_combo)

    owner_key_id = str(getattr(request.state, "key_id", "anon"))
    frame_ref = body.image or body.input_reference
    fp = fingerprint_request({
        "endpoint": "/v1/videos",
        "model": spec.id,
        "prompt": body.prompt,
        "size": body.size,
        "duration": body.duration or body.seconds,
        "image": frame_ref,
        "webhook_url": body.webhook_url,
    })
    existing = svc.tasks.check_idempotency(
        owner_key_id=owner_key_id,
        idempotency_key=body.idempotency_key,
        fingerprint=fp,
    )
    if existing is not None:
        request.state.task_id = existing.id
        return _task_view(existing)

    first_frame = InputImage(*(await load_image_ref(frame_ref))) if frame_ref else None
    base = public_base(request)

    async def runner(progress: ProgressCallback) -> dict[str, Any]:
        req = VideoRequest(
            prompt=body.prompt,
            model=spec.id,
            size=body.size,
            duration=body.duration or body.seconds,
            first_frame=first_frame,
            timeout=svc.settings.video_timeout,
            on_progress=progress,
        )
        result = await svc.gateway.generate_video(req)
        meta = last_call_meta.get() or {}
        name = svc.media.save(result.data, result.mime, prefix="vid")
        url = f"{base}/v1/media/{name}"
        return {
            "url": url,
            "mime": result.mime,
            "width": result.width,
            "height": result.height,
            "account_id": meta.get("account_id"),
            "thread_url": meta.get("thread_url"),
            "media": [{"url": url, "mime": result.mime, "kind": "video"}],
        }

    request_meta: dict[str, Any] = {
        "model": spec.id,
        "prompt": body.prompt,
        "size": body.size,
        "duration": body.duration or body.seconds,
        "has_first_frame": bool(first_frame),
    }
    task = svc.tasks.submit(
        "video",
        request_meta,
        runner,
        model=body.model or spec.id,
        webhook_url=body.webhook_url,
        webhook_secret=body.webhook_secret,
        idempotency_key=body.idempotency_key,
        owner_key_id=owner_key_id,
        request_fingerprint=fp,
    )
    request.state.task_id = task.id
    return _task_view(task)


@router.get("/v1/videos/{task_id}")
async def get_video(task_id: str, request: Request,
                    svc: Annotated[Services, Depends(get_services)]) -> dict[str, Any]:
    task = svc.tasks.get(task_id)
    if task is None or task.kind != "video":
        message = f"video task '{task_id}' not found"
        raise NotFound(message)
    request.state.model = task.model or task.request.get("model")
    return _task_view(task)
