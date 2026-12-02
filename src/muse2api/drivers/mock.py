"""Offline driver used for development, tests and front-end work.

It needs no accounts and returns deterministic output, so the whole API surface
can be exercised without touching muse.ai.
"""

from __future__ import annotations

import asyncio
import hashlib
import struct
import time
import zlib
from collections.abc import AsyncIterator
from typing import Any

from ..accounts.model import Account
from .base import (
    ChatRequest,
    DriverCapabilities,
    ImageRequest,
    MediaResult,
    MuseDriver,
    SessionInfo,
    VideoRequest,
)


def _solid_png(width: int, height: int, rgb: tuple[int, int, int]) -> bytes:
    def chunk(tag: bytes, data: bytes) -> bytes:
        body = tag + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    row = b"\x00" + bytes(rgb) * width
    raw = row * height
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


class MockDriver(MuseDriver):
    name = "mock"
    requires_account = False
    capabilities = DriverCapabilities(
        chat=True, chat_images=True, image=True, image_edit=True, video=True, renew_session=True,
        quota=True,
    )

    def __init__(self, delay: float = 0.01) -> None:
        self.delay = delay
        self._threads: dict[str, dict[str, Any]] = {}
        self._last_thread_by_key: dict[tuple[str, str], str] = {}

    def _record_thread(self, account: Account, req: ChatRequest, reply: str) -> str:
        hint_key = req.conversation_hint or f"ephemeral:{time.time_ns()}"
        digest = hashlib.sha256(f"{account.id}:{hint_key}".encode()).hexdigest()[:12]
        thread_id = f"th_{digest}"
        thread_url = f"https://muse.ai/thread/{thread_id}"
        entry = self._threads.setdefault(
            thread_id,
            {
                "session_id": thread_id,
                "thread_id": thread_id,
                "thread_url": thread_url,
                "account_id": account.id,
                "account_label": account.label or account.id,
                "title": req.prompt[:60],
                "status": "active",
                "updated_at": time.time(),
                "messages": [],
            },
        )
        entry["updated_at"] = time.time()
        entry["messages"].append({"role": "user", "content": req.prompt, "ts": time.time()})
        entry["messages"].append({"role": "assistant", "content": reply, "ts": time.time()})
        entry["messages"] = entry["messages"][-100:]
        self._last_thread_by_key[(account.id, req.conversation_hint or "")] = thread_url
        return thread_url

    def last_thread_url(self, account_id: str, hint: str | None = None) -> str | None:
        return self._last_thread_by_key.get((account_id, hint or ""))

    async def list_threads(self, accounts: list[Account]) -> list[dict[str, Any]]:  # noqa: ARG002
        return [
            {k: v for k, v in t.items() if k != "messages"}
            for t in sorted(self._threads.values(), key=lambda x: x["updated_at"], reverse=True)
        ]

    async def thread_history(self, thread_id: str, limit: int = 20) -> list[dict[str, Any]]:
        clean = thread_id.rstrip("/").split("/")[-1]
        t = self._threads.get(clean)
        if not t:
            return []
        return list(t.get("messages", []))[-max(1, limit) :]

    async def chat_stream(self, account: Account, req: ChatRequest) -> AsyncIterator[str]:
        reply = f"[mock:{req.model}] You said: {req.prompt[-200:]}"
        if req.images:
            reply += f" (with {len(req.images)} image(s))"
        self._record_thread(account, req, reply)
        for i in range(0, len(reply), 8):
            if req.cancel and req.cancel.is_set():
                return
            await asyncio.sleep(self.delay)
            yield reply[i : i + 8]

    async def generate_image(self, account: Account, req: ImageRequest) -> list[MediaResult]:  # noqa: ARG002
        results: list[MediaResult] = []
        for i in range(max(1, req.n)):
            if req.on_progress:
                req.on_progress(int((i + 1) / max(1, req.n) * 100))
            await asyncio.sleep(self.delay)
            color = (40 + 50 * i % 200, 120, 200)
            results.append(
                MediaResult(
                    data=_solid_png(64, 64, color),
                    mime="image/png",
                    kind="image",
                    width=64,
                    height=64,
                    revised_prompt=req.prompt,
                ),
            )
        return results

    async def generate_video(self, account: Account, req: VideoRequest) -> MediaResult:  # noqa: ARG002
        for p in (10, 40, 70, 100):
            await asyncio.sleep(self.delay)
            if req.on_progress:
                req.on_progress(p)
        return MediaResult(data=b"\x00\x00\x00\x18ftypmp42mock", mime="video/mp4", kind="video")

    async def renew_session(self, account: Account) -> SessionInfo:  # noqa: ARG002
        return SessionInfo(ok=True, meta={"driver": "mock", "vm_wake_ok": True, "vm_state_after": "RUNNING"})

    async def quota(self, account: Account) -> dict[str, Any]:  # noqa: ARG002
        """Deterministic fake quota snapshot for plumbing tests and front-end work."""
        return {
            "plan": "free",
            "weekly_used_pct": 0,
            "messages_used": 0,
            "messages_limit": 100,
            "messages_remaining": 100,
            "media_used": 0,
            "media_limit": 20,
            "media_remaining": 20,
            "resets_at": None,
            "found": True,
            "source": "mock",
        }
