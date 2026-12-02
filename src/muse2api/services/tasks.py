"""Background task manager with async HMAC webhooks and idempotency keys (Phase 2)."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import json
import logging
import os
import tempfile
import time
import uuid
from collections.abc import Awaitable, Callable
from enum import Enum
from pathlib import Path
from typing import Any, Literal

import httpx
from pydantic import BaseModel, Field

from ..core.ssrf import assert_dialable_url, validate_webhook_url
from ..errors import Conflict, InvalidRequest, Muse2APIError

log = logging.getLogger(__name__)

Runner = Callable[[Callable[[int], None]], Awaitable[dict[str, Any]]]

WEBHOOK_TIMEOUT_SECONDS = 10.0
DEFAULT_RETRY_DELAYS = (0.0, 1.0, 3.0)
MAX_IDEMPOTENCY_KEY_LEN = 128


def sign_webhook(body_bytes: bytes, secret: str) -> str:
    """Compute ``X-Muse-Signature: sha256=<hex>`` over raw webhook JSON bytes (REQ-WHK-03)."""
    digest = hmac.new(secret.encode("utf-8"), body_bytes, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def fingerprint_request(payload: dict[str, Any]) -> str:
    """Canonical SHA-256 fingerprint of a task creation payload (excluding idempotency_key)."""
    filtered = {
        k: v
        for k, v in payload.items()
        if k not in ("idempotency_key", "webhook_secret") and v is not None
    }
    canonical = json.dumps(filtered, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class TaskStatus(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


WebhookStatus = Literal["pending", "delivered", "failed"]


class Task(BaseModel):
    id: str = Field(default_factory=lambda: "task_" + uuid.uuid4().hex[:16])
    kind: str
    model: str | None = None
    status: TaskStatus = TaskStatus.QUEUED
    progress: int = 0
    created_at: float = Field(default_factory=time.time)
    updated_at: float = Field(default_factory=time.time)
    request: dict[str, Any] = Field(default_factory=dict)
    result: dict[str, Any] | None = None
    error: dict[str, Any] | None = None

    # Phase 2 additions (additive migration — old tasks.json loads with defaults)
    partial: bool = False
    duration_sec: float | None = None
    text: str | None = None
    thread_url: str | None = None
    account_id: str | None = None
    media: list[dict[str, Any]] = Field(default_factory=list)

    idempotency_key: str | None = None
    owner_key_id: str = ""
    request_fingerprint: str = ""

    webhook_url: str | None = None
    webhook_secret: str | None = None
    webhook_status: WebhookStatus | None = None
    webhook_attempts: int = 0
    webhook_dispatched: bool = False

    @property
    def finished(self) -> bool:
        return self.status in (TaskStatus.SUCCEEDED, TaskStatus.FAILED, TaskStatus.CANCELLED)

    def public_view(self, *, obj_name: str = "task") -> dict[str, Any]:
        """Public representation — ``webhook_secret`` and owner internals NEVER leave here (SEC-03)."""
        res = self.result or {}
        primary_url = res.get("url")
        if not primary_url and self.media:
            primary_url = self.media[-1].get("url")
        return {
            "id": self.id,
            "object": obj_name,
            "status": self.status.value,
            "progress": self.progress,
            "created_at": int(self.created_at),
            "updated_at": int(self.updated_at),
            "model": self.model or self.request.get("model"),
            "kind": self.kind,
            "requested_duration_sec": self.request.get("duration"),
            "url": primary_url,
            "duration_sec": self.duration_sec if self.duration_sec is not None else res.get("duration_sec"),
            "media": self.media,
            "partial": self.partial,
            "text": self.text if self.text is not None else res.get("text"),
            "thread_url": self.thread_url or res.get("thread_url"),
            "account_id": self.account_id or res.get("account_id"),
            "result": self.result,
            "error": self.error,
            "webhook_url": self.webhook_url,
            "webhook_status": self.webhook_status,
        }


class TaskManager:
    def __init__(
        self,
        path: Path,
        *,
        max_kept: int = 500,
        on_finish: Callable[[Task], Awaitable[None]] | None = None,
        webhook_allow_private: bool = False,
        retry_delays: tuple[float, ...] = DEFAULT_RETRY_DELAYS,
        http_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.path = path
        self.max_kept = max_kept
        self.on_finish = on_finish
        self.webhook_allow_private = webhook_allow_private
        self.retry_delays = retry_delays
        self.http_transport = http_transport
        self._tasks: dict[str, Task] = {}
        self._running: dict[str, asyncio.Task[None]] = {}
        self._webhook_jobs: set[asyncio.Task[None]] = set()

    async def load(self) -> None:
        if not self.path.is_file():
            return
        try:
            items = json.loads(self.path.read_text(encoding="utf-8") or "[]")
        except json.JSONDecodeError:
            log.warning("tasks file corrupted, starting empty")
            return
        interrupted_with_webhook: list[Task] = []
        for item in items:
            task = Task.model_validate(item)
            if not task.finished:
                task.status = TaskStatus.FAILED
                task.error = {"message": "interrupted by server restart", "code": "interrupted"}
                task.updated_at = time.time()
                if task.webhook_url and not task.webhook_dispatched:
                    task.webhook_status = "pending"
                    interrupted_with_webhook.append(task)
            self._tasks[task.id] = task
        if interrupted_with_webhook:
            self._persist()
            for task in interrupted_with_webhook:
                self._schedule_webhook(task)

    def _persist(self) -> None:
        tasks = sorted(self._tasks.values(), key=lambda t: t.created_at)[-self.max_kept :]
        self._tasks = {t.id: t for t in tasks}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps([t.model_dump(mode="json") for t in tasks], ensure_ascii=False)
        fd, tmp_name = tempfile.mkstemp(dir=self.path.parent, prefix=".tasks.", suffix=".tmp")
        tmp = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(payload)
            tmp.chmod(0o600)
            tmp.replace(self.path)
        except BaseException:
            if tmp.exists():
                tmp.unlink()
            raise

    def get(self, task_id: str) -> Task | None:
        return self._tasks.get(task_id)

    def list(self, limit: int = 100) -> list[Task]:
        return sorted(self._tasks.values(), key=lambda t: t.created_at, reverse=True)[:limit]

    def check_idempotency(
        self,
        *,
        owner_key_id: str,
        idempotency_key: str | None,
        fingerprint: str,
    ) -> Task | None:
        """Return an existing task for ``(owner_key_id, idempotency_key)`` or raise 409 on conflict."""
        if not idempotency_key:
            return None
        key = idempotency_key.strip()
        if not key:
            return None
        if len(key) > MAX_IDEMPOTENCY_KEY_LEN:
            raise InvalidRequest(
                f"idempotency_key must be at most {MAX_IDEMPOTENCY_KEY_LEN} characters",
            )
        for existing in self._tasks.values():
            if existing.owner_key_id == owner_key_id and existing.idempotency_key == key:
                if existing.request_fingerprint and existing.request_fingerprint != fingerprint:
                    raise Conflict(
                        f"idempotency_key '{key}' was already used with different request parameters",
                        code="idempotency_conflict",
                    )
                return existing
        return None

    def submit(
        self,
        kind: str,
        request: dict[str, Any],
        runner: Runner,
        *,
        model: str | None = None,
        webhook_url: str | None = None,
        webhook_secret: str | None = None,
        idempotency_key: str | None = None,
        owner_key_id: str = "",
        request_fingerprint: str = "",
    ) -> Task:
        clean_webhook: str | None = None
        if webhook_url and webhook_url.strip():
            clean_webhook = validate_webhook_url(
                webhook_url, allow_private=self.webhook_allow_private,
            )

        clean_idem = idempotency_key.strip() if idempotency_key and idempotency_key.strip() else None
        if clean_idem:
            existing = self.check_idempotency(
                owner_key_id=owner_key_id,
                idempotency_key=clean_idem,
                fingerprint=request_fingerprint,
            )
            if existing is not None:
                return existing

        task = Task(
            kind=kind,
            model=model or request.get("model"),
            request=request,
            webhook_url=clean_webhook,
            webhook_secret=webhook_secret if (clean_webhook and webhook_secret) else None,
            webhook_status="pending" if clean_webhook else None,
            idempotency_key=clean_idem,
            owner_key_id=owner_key_id,
            request_fingerprint=request_fingerprint,
        )
        self._tasks[task.id] = task
        self._persist()
        self._running[task.id] = asyncio.create_task(self._run(task, runner))
        return task

    async def _run(self, task: Task, runner: Runner) -> None:
        started_wall = time.perf_counter()

        def progress(p: int) -> None:
            task.progress = max(task.progress, min(99, p))
            task.updated_at = time.time()

        task.status = TaskStatus.RUNNING
        try:
            res = await runner(progress)
            task.result = res
            task.status = TaskStatus.SUCCEEDED
            task.progress = 100
            if isinstance(res, dict):
                if res.get("text") is not None:
                    task.text = str(res["text"])
                if res.get("thread_url"):
                    task.thread_url = str(res["thread_url"])
                if res.get("account_id"):
                    task.account_id = str(res["account_id"])
                if isinstance(res.get("media"), list):
                    task.media = res["media"]
                elif res.get("url"):
                    task.media = [{"url": res["url"], "mime": res.get("mime"), "kind": task.kind}]
                if res.get("partial") is not None:
                    task.partial = bool(res["partial"])
                if res.get("duration_sec") is not None:
                    task.duration_sec = float(res["duration_sec"])
            if task.duration_sec is None:
                task.duration_sec = round(time.perf_counter() - started_wall, 2)
        except asyncio.CancelledError:
            task.status = TaskStatus.CANCELLED
        except Muse2APIError as exc:
            task.status = TaskStatus.FAILED
            task.error = {"message": exc.message, "code": exc.code}
        except Exception as exc:
            log.exception("task %s crashed", task.id)
            task.status = TaskStatus.FAILED
            task.error = {"message": str(exc), "code": "internal_error"}
        finally:
            task.updated_at = time.time()
            self._running.pop(task.id, None)
            self._persist()
            if self.on_finish:
                try:
                    await self.on_finish(task)
                except Exception:
                    log.exception("on_finish hook failed for task %s", task.id)
            if task.webhook_url and not task.webhook_dispatched:
                self._schedule_webhook(task)

    def _schedule_webhook(self, task: Task) -> None:
        task.webhook_dispatched = True
        self._persist()
        job = asyncio.create_task(self._deliver_webhook(task))
        self._webhook_jobs.add(job)
        job.add_done_callback(self._webhook_jobs.discard)

    async def _deliver_webhook(self, task: Task) -> None:
        """Non-blocking webhook delivery with HMAC-SHA256, SSRF check & 2 retries (REQ-WHK-01..07)."""
        if not task.webhook_url:
            return
        event_name = f"task.{task.status.value}"
        # Build body with current webhook_status="pending" (secret is never included — SEC-03)
        body_dict = {
            "event": event_name,
            "task": task.public_view(),
        }
        raw_body = json.dumps(body_dict, ensure_ascii=False).encode("utf-8")
        headers: dict[str, str] = {
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": "ivo-gateway/0.5.0",
            "X-Muse-Event": event_name,
            "X-Muse-Task-Id": task.id,
        }
        if task.webhook_secret:
            headers["X-Muse-Signature"] = sign_webhook(raw_body, task.webhook_secret)

        for attempt, delay in enumerate(self.retry_delays, start=1):
            if delay > 0:
                await asyncio.sleep(delay)
            task.webhook_attempts = attempt
            try:
                if self.http_transport is None:
                    await assert_dialable_url(
                        task.webhook_url, allow_private=self.webhook_allow_private,
                    )
                async with httpx.AsyncClient(
                    timeout=WEBHOOK_TIMEOUT_SECONDS,
                    follow_redirects=False,
                    transport=self.http_transport,
                ) as client:
                    resp = await client.post(task.webhook_url, content=raw_body, headers=headers)
                if 200 <= resp.status_code < 300:
                    task.webhook_status = "delivered"
                    self._persist()
                    return
                log.warning(
                    "webhook for %s attempt %d/%d returned HTTP %d",
                    task.id, attempt, len(self.retry_delays), resp.status_code,
                )
            except Exception as exc:
                log.warning(
                    "webhook for %s attempt %d/%d failed: %s",
                    task.id, attempt, len(self.retry_delays), exc,
                )

        # REQ-WHK-07: webhook failure NEVER alters task.status
        task.webhook_status = "failed"
        self._persist()

    async def cancel(self, task_id: str) -> bool:
        running = self._running.get(task_id)
        if running is None:
            task = self._tasks.get(task_id)
            if task is not None and not task.finished:
                task.status = TaskStatus.CANCELLED
                task.updated_at = time.time()
                self._persist()
                if task.webhook_url and not task.webhook_dispatched:
                    self._schedule_webhook(task)
                return True
            return False
        running.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await running
        return True

    async def flush_webhooks(self) -> None:
        """Await any in-flight webhook deliveries (useful in tests and clean shutdown)."""
        while True:
            pending = [j for j in self._webhook_jobs if not j.done()]
            if not pending:
                await asyncio.sleep(0)
                if not any(not j.done() for j in self._webhook_jobs):
                    break
                continue
            await asyncio.gather(*pending, return_exceptions=True)

    async def wait_all(self) -> None:
        """Await all running tasks and resulting webhook deliveries without cancelling them."""
        while True:
            pending = [t for t in self._running.values() if not t.done()]
            if not pending:
                await asyncio.sleep(0)
                if not any(not t.done() for t in self._running.values()):
                    break
                continue
            await asyncio.gather(*pending, return_exceptions=True)
        await self.flush_webhooks()

    async def shutdown(self) -> None:
        for t in list(self._running.values()):
            t.cancel()
        if self._running:
            await asyncio.gather(*self._running.values(), return_exceptions=True)
        for w in list(self._webhook_jobs):
            w.cancel()
        if self._webhook_jobs:
            await asyncio.gather(*self._webhook_jobs, return_exceptions=True)
