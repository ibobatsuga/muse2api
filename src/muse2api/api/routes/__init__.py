from fastapi import APIRouter

from . import admin, chat, dashboard, health, images, media, models, responses, tasks, videos


def build_router() -> APIRouter:
    router = APIRouter()
    for module in (health, models, chat, responses, images, videos, tasks, media, admin, dashboard):
        router.include_router(module.router)
    return router
