"""Gateway: runs driver calls on pooled accounts with combo routing, fusion & failover."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
import time
import types
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from contextvars import ContextVar
from functools import wraps
from typing import TYPE_CHECKING, Any, TypeVar, cast

from ..accounts.model import Account
from ..accounts.pool import AccountPool, Lease
from ..core.models import DEFAULT_BY_KIND, MODELS
from ..drivers.base import ChatRequest, ImageRequest, MediaResult, MuseDriver, VideoRequest
from ..errors import NoAccountAvailable, UpstreamError
from .request_log import RequestLog, current_record, note_account, note_combo

if TYPE_CHECKING:
    from ..accounts.combos import Combo, ComboStore

log = logging.getLogger(__name__)
T = TypeVar("T")

_ANONYMOUS = Account(id="anonymous", label="driver without accounts")

# Populated after each Gateway call so routes/tasks can inspect account_id & thread_url.
last_call_meta: ContextVar[dict[str, Any] | None] = ContextVar("last_call_meta", default=None)

_T = TypeVar("_T")


class _AsyncContextManager(AbstractAsyncContextManager[_T]):
    """Compact async-context-manager decorator (stdlib-compatible semantics)."""

    def __init__(self, func: Callable[..., AsyncIterator[_T]], args: tuple[Any, ...],
                 kwargs: dict[str, Any]) -> None:
        self._func = func
        self._args = args
        self._kwargs = kwargs
        self._agen: AsyncGenerator[_T, Any] | None = None

    async def __aenter__(self) -> _T:
        agen = self._func(*self._args, **self._kwargs)
        self._agen = cast(AsyncGenerator[_T, Any], agen)
        return await self._agen.__anext__()

    async def __aexit__(self, typ: type[BaseException] | None,
                        value: BaseException | None,
                        traceback: types.TracebackType | None) -> bool:
        if self._agen is None:
            return False
        try:
            if typ is not None:
                await self._agen.athrow(cast(BaseException, value))
            else:
                await self._agen.__anext__()
        except StopAsyncIteration:
            return False
        except BaseException as exc:
            if typ is not None and issubclass(typ, type(exc)):
                return False
            raise
        return False


def _asynccontextmanager(
    func: Callable[..., AsyncIterator[_T]],
) -> Callable[..., _AsyncContextManager[_T]]:
    @wraps(func)
    def helper(*args: Any, **kwargs: Any) -> _AsyncContextManager[_T]:
        return _AsyncContextManager(func, args, kwargs)

    return helper


class Gateway:
    def __init__(
        self,
        pool: AccountPool,
        driver: MuseDriver,
        *,
        max_failover: int = 2,
        combos: ComboStore | None = None,
        request_log: RequestLog | None = None,
    ) -> None:
        self.pool = pool
        self.driver = driver
        self.max_failover = max_failover
        self.combos = combos
        self.request_log = request_log

    def _resolve_combo(self, model_name: str | None) -> Combo | None:
        if not model_name or self.combos is None:
            return None
        return self.combos.by_name(model_name)

    def _open_lanes(self, account_id: str) -> int:
        return self.driver.lane_metrics(account_id).get("open_tabs", 0)

    def _effective_hint(self, combo: Combo | None, hint: str | None) -> str | None:
        if combo is None:
            return hint
        # REQ-CMB-04: calls on the same combo + user stick to the same account & warm thread.
        return f"combo:{combo.name}:{hint or 'default'}"

    def _upstream_model_id(self, model_name: str, combo: Combo | None) -> str:
        if combo is None:
            return model_name
        return MODELS[DEFAULT_BY_KIND[combo.kind]].id

    def _record_meta(self, account: Account, hint: str | None) -> None:
        note_account(account.id)
        last_call_meta.set({
            "account_id": account.id,
            "thread_url": self.driver.last_thread_url(account.id, hint),
        })

    @_asynccontextmanager
    async def _lease(
        self,
        exclude: list[str],
        hint: str | None,
        kind: str | None = None,
        combo: Combo | None = None,
    ) -> AsyncIterator[Lease]:
        allowed_ids = set(combo.account_ids) if combo is not None else None
        if combo is not None:
            note_combo(combo.name)
            if not allowed_ids:
                raise NoAccountAvailable(f"combo '{combo.name}' has no active accounts")
            if self.driver.requires_account:
                has_real_cookie = any(
                    (a := self.pool.get(aid)) is not None
                    and a.enabled
                    and bool(a.cookies)
                    and not a.meta.get("placeholder_cookies")
                    for aid in allowed_ids
                )
                if not has_real_cookie:
                    raise NoAccountAvailable(
                        f"Akun Muse untuk '{combo.name}' belum dihubungkan login-nya. "
                        "Silakan buka tab 'Akun Login Muse' lalu klik 'Hubungkan Login' terlebih dahulu."
                    )
        elif not self.driver.requires_account and not self.pool.all():
            self._record_meta(_ANONYMOUS, hint)
            yield Lease(_ANONYMOUS)
            return

        effective_exclude = list(exclude)
        if self.driver.requires_account:
            placeholder_ids = [
                a.id for a in self.pool.all()
                if not a.cookies or a.meta.get("placeholder_cookies")
            ]
            effective_exclude.extend(placeholder_ids)
            if combo is None and not any(
                a.enabled and bool(a.cookies) and not a.meta.get("placeholder_cookies")
                for a in self.pool.all()
            ):
                raise NoAccountAvailable(
                    "Belum ada akun Muse yang dihubungkan login-nya. "
                    "Silakan buka tab 'Akun Login Muse' lalu klik 'Hubungkan Login' terlebih dahulu."
                )

        open_fn = self._open_lanes if self.driver.name == "browser" else None
        async with self.pool.lease(
            exclude=effective_exclude,
            hint=hint,
            kind=kind,
            allowed_ids=allowed_ids,
            combo_key=combo.name if combo else None,
            strategy_name=combo.strategy if (combo and combo.strategy != "fusion") else None,
            open_lanes_fn=open_fn,
        ) as lease:
            note_account(lease.account.id)
            yield lease
            self._record_meta(lease.account, hint)

    def _should_retry(
        self,
        exc: UpstreamError,
        attempt: int,
        tried: list[str],
        kind: str | None = None,
        combo: Combo | None = None,
    ) -> bool:
        allowed_ids = set(combo.account_ids) if combo is not None else None
        return (
            exc.retryable
            and attempt < self.max_failover
            and self.pool.has_alternative(tried, kind, allowed_ids)
        )

    async def _log_extra_fusion_leg(
        self,
        base_rec: dict[str, Any] | None,
        combo: Combo,
        account_id: str,
        started: float,
        error: BaseException | None = None,
    ) -> None:
        """REQ-CMB-09: 1 fusion request is logged as N requests (one per candidate account)."""
        if self.request_log is None or base_rec is None:
            return
        row = {
            "ts": time.time(),
            "method": base_rec.get("method", "POST"),
            "path": base_rec.get("path", "/v1/chat/completions"),
            "model": combo.name,
            "combo": combo.name,
            "key_id": base_rec.get("key_id"),
            "key_name": base_rec.get("key_name"),
            "account_id": account_id,
            "status_code": getattr(error, "status_code", 502) if error else 200,
            "latency_ms": int((time.perf_counter() - started) * 1000),
            "stream": base_rec.get("stream", 0),
            "poll": 0,
            "denied": 0,
            "error": str(error)[:300] if error else None,
            "client_ip": base_rec.get("client_ip"),
            "user_agent": base_rec.get("user_agent"),
            "task_id": base_rec.get("task_id"),
        }
        await self.request_log.add(row)

    async def _run_fusion(
        self,
        combo: Combo,
        fn: Callable[[Account], Awaitable[T]],
        hint: str | None,
        kind: str | None = None,
    ) -> T:
        """Race all available candidate accounts in ``combo``; fastest clean reply wins."""
        note_combo(combo.name)
        now = time.time()
        candidates = [
            acc
            for acc_id in combo.account_ids
            if (acc := self.pool.get(acc_id)) is not None and acc.is_available(now)
        ]
        if not candidates:
            raise NoAccountAvailable(f"no available accounts in fusion combo '{combo.name}'")

        base_rec = dict(current_record.get() or {}) if current_record.get() else None
        started = time.perf_counter()

        async def run_one(acc: Account) -> tuple[Account, T]:
            async with self.pool.lease(allowed_ids={acc.id}, hint=hint, kind=kind) as lease:
                res = await fn(lease.account)
                return lease.account, res

        tasks = {asyncio.create_task(run_one(acc)): acc for acc in candidates}
        winner_acc: Account | None = None
        winner_val: T | None = None
        last_err: BaseException | None = None
        outcomes: list[tuple[str, BaseException | None]] = []

        pending = set(tasks.keys())
        try:
            while pending:
                done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                for d in done:
                    acc = tasks[d]
                    try:
                        w_acc, val = d.result()
                        if winner_acc is None:
                            winner_acc = w_acc
                            winner_val = val
                            outcomes.append((acc.id, None))
                            # Cancel slower candidates, but still account for their raced leg in log
                            for p in pending:
                                outcomes.append((tasks[p].id, None))
                                p.cancel()
                            pending = set()
                            break
                    except BaseException as exc:
                        last_err = exc
                        outcomes.append((acc.id, exc))
        finally:
            for t in tasks:
                if not t.done():
                    t.cancel()
            if tasks:
                with contextlib.suppress(Exception):
                    await asyncio.gather(*tasks, return_exceptions=True)

        if winner_acc is not None:
            self._record_meta(winner_acc, hint)
            # Primary leg is logged by RequestLogMiddleware; log N-1 sibling legs so total = N!
            logged_primary = False
            for acc_id, err in outcomes:
                if not logged_primary and acc_id == winner_acc.id and err is None:
                    logged_primary = True
                    continue
                await self._log_extra_fusion_leg(base_rec, combo, acc_id, started, err)
            return cast(T, winner_val)

        # All failed: log N-1 extra legs (primary failed leg is logged by middleware)
        for acc_id, err in outcomes[1:]:
            await self._log_extra_fusion_leg(base_rec, combo, acc_id, started, err)
        if last_err is not None:
            raise last_err
        raise NoAccountAvailable(f"fusion combo '{combo.name}' failed")

    async def chat_stream(self, req: ChatRequest) -> AsyncIterator[str]:
        combo = self._resolve_combo(req.model)
        eff_hint = self._effective_hint(combo, req.conversation_hint)
        eff_req = dataclasses.replace(
            req,
            model=self._upstream_model_id(req.model, combo),
            conversation_hint=eff_hint,
        )
        if combo is not None and combo.strategy == "fusion":
            text = await self._run_fusion(
                combo, lambda acc: self.driver.chat_complete(acc, eff_req), eff_hint, "chat",
            )
            yield text
            return

        tried: list[str] = []
        for attempt in range(self.max_failover + 1):
            async with self._lease(tried, eff_hint, "chat", combo) as lease:
                emitted = False
                try:
                    async for delta in self.driver.chat_stream(lease.account, eff_req):
                        emitted = True
                        yield delta
                except UpstreamError as exc:
                    lease.fail(exc)
                    tried.append(lease.account.id)
                    if emitted or not self._should_retry(exc, attempt, tried, "chat", combo):
                        raise
                    log.warning("chat failed on %s (%s), failing over", lease.account.id, exc)
                    continue
                return

    async def chat_complete(self, req: ChatRequest) -> str:
        """Non-streaming chat: the driver's final reply text, with combo routing & failover."""
        combo = self._resolve_combo(req.model)
        eff_hint = self._effective_hint(combo, req.conversation_hint)
        eff_req = dataclasses.replace(
            req,
            model=self._upstream_model_id(req.model, combo),
            conversation_hint=eff_hint,
        )
        if combo is not None and combo.strategy == "fusion":
            return await self._run_fusion(
                combo, lambda acc: self.driver.chat_complete(acc, eff_req), eff_hint, "chat",
            )
        return await self._run(
            lambda acc: self.driver.chat_complete(acc, eff_req),
            hint=eff_hint,
            kind="chat",
            combo=combo,
        )

    async def _run(
        self,
        fn: Callable[[Account], Awaitable[T]],
        hint: str | None = None,
        kind: str | None = None,
        combo: Combo | None = None,
    ) -> T:
        tried: list[str] = []
        for attempt in range(self.max_failover + 1):
            async with self._lease(tried, hint, kind, combo) as lease:
                try:
                    return await fn(lease.account)
                except UpstreamError as exc:
                    lease.fail(exc)
                    tried.append(lease.account.id)
                    if not self._should_retry(exc, attempt, tried, kind, combo):
                        raise
                    log.warning("call failed on %s (%s), failing over", lease.account.id, exc)
        message = "unreachable"
        raise AssertionError(message)

    async def generate_image(self, req: ImageRequest) -> list[MediaResult]:
        combo = self._resolve_combo(req.model)
        eff_req = dataclasses.replace(req, model=self._upstream_model_id(req.model, combo))
        if combo is not None and combo.strategy == "fusion":
            return await self._run_fusion(
                combo, lambda acc: self.driver.generate_image(acc, eff_req), None, "image",
            )
        return await self._run(
            lambda acc: self.driver.generate_image(acc, eff_req), kind="image", combo=combo,
        )

    async def generate_video(self, req: VideoRequest) -> MediaResult:
        combo = self._resolve_combo(req.model)
        eff_req = dataclasses.replace(req, model=self._upstream_model_id(req.model, combo))
        if combo is not None and combo.strategy == "fusion":
            return await self._run_fusion(
                combo, lambda acc: self.driver.generate_video(acc, eff_req), None, "video",
            )
        return await self._run(
            lambda acc: self.driver.generate_video(acc, eff_req), kind="video", combo=combo,
        )
