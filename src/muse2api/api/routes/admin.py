"""Admin API: account pool, combos, LaneTuner status, tasks, per-key allow-list & request log."""

from __future__ import annotations

import io
import time
import zipfile
from pathlib import Path
from typing import Annotated, Any, Literal, cast

from fastapi import APIRouter, Depends
from fastapi.responses import Response
from pydantic import BaseModel, Field

from ... import __version__
from ...accounts.combos import Combo
from ...accounts.keepalive import renew_account
from ...accounts.model import Account, AccountStatus
from ...auth.keys import ApiKey, _normalize_allow
from ...errors import InvalidRequest, Muse2APIError, NotFound
from ...services.container import Services
from ...services.request_log import RequestQuery
from ...upstream.muse import missing_session_cookies
from ..deps import get_services, require_admin_key
from ..schemas import (
    AccountCreate,
    AccountsImportRequest,
    AccountUpdate,
    ComboCreate,
    ComboUpdate,
    KeyCreate,
    KeyUpdate,
)

router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(require_admin_key)])

EXTENSION_DIR = Path(__file__).resolve().parents[2] / "web" / "extension"


def _parse_cookie_header(value: str) -> dict[str, str]:
    cookies: dict[str, str] = {}
    for raw_part in value.split(";"):
        part = raw_part.strip()
        if not part or "=" not in part:
            continue
        name, _, val = part.partition("=")
        name = name.strip()
        if name:
            cookies[name] = val.strip()
    return cookies


def _parse_cookie_list(value: list[Any]) -> tuple[dict[str, str], dict[str, int]]:
    cookies: dict[str, str] = {}
    expires: dict[str, int] = {}
    for i, entry in enumerate(value):
        if not isinstance(entry, dict):
            message = f"cookies[{i}] must be an object with 'name' and 'value'"
            raise InvalidRequest(message)
        e = cast(dict[str, Any], entry)
        if not e.get("name"):
            message = f"cookies[{i}] must be an object with 'name' and 'value'"
            raise InvalidRequest(message)
        name = str(e["name"])
        cookies[name] = str(e.get("value", ""))
        exp = e.get("expirationDate")
        if exp is not None:
            try:
                expires[name] = int(float(exp))
            except (TypeError, ValueError):
                message = f"cookies[{i}].expirationDate is not a number"
                raise InvalidRequest(message) from None
    return cookies, expires


def parse_cookies(value: Any) -> tuple[dict[str, str], dict[str, int]]:
    if isinstance(value, dict):
        return dict(cast(dict[str, Any], value)), {}
    if isinstance(value, str):
        return _parse_cookie_header(value), {}
    if isinstance(value, list):
        return _parse_cookie_list(cast(list[Any], value))
    message = "cookies must be a dict, a raw 'Cookie' header string, or a cookie-export list"
    raise InvalidRequest(message)


def _build_account(item: AccountCreate) -> Account:
    cookies, expires = parse_cookies(item.cookies)
    cookies = {k: v for k, v in cookies.items() if v}
    expires = {k: v for k, v in expires.items() if k in cookies}
    if not cookies:
        message = "cookies must not be empty"
        raise InvalidRequest(message)
    return Account(
        label=item.label,
        cookies=cookies,
        cookie_expires={**expires, **item.cookie_expires},
        enabled=item.enabled,
    )


def _get(svc: Services, account_id: str) -> Account:
    acc = svc.pool.get(account_id)
    if acc is None:
        message = f"account '{account_id}' not found"
        raise NotFound(message)
    return acc


def _account_view(svc: Services, acc: Account) -> dict[str, Any]:
    """Enrich ``Account.public()`` with LaneTuner observability (REQ-LAN-06) & VM reachability."""
    data = acc.public()
    metrics = svc.driver.lane_metrics(acc.id)
    busy = svc.pool.inflight_of(acc.id) or metrics.get("busy", 0)
    queued = svc.pool.queued_of(acc.id)
    creating = metrics.get("creating", 0)
    lane_snap = svc.lanes.snapshot(
        acc.id,
        busy=busy,
        queued=queued,
        creating=creating,
        warm_threads=svc.settings.warm_threads,
    )
    data["lanes"] = lane_snap
    # Top-level convenience fields for REQ-LAN-06 observability
    data["cap"] = lane_snap["cap"]
    data["auto"] = lane_snap["auto"]
    data["busy"] = lane_snap["busy"]
    data["queued"] = lane_snap["queued"]
    data["creating"] = lane_snap["creating"]

    wake_blocked = acc.meta.get("wake_blocked_until", 0) or 0
    has_cookies = bool(acc.cookies) and not acc.meta.get("placeholder_cookies")
    data["has_cookies"] = has_cookies
    data["vm_reachable"] = bool(
        acc.enabled
        and acc.status != AccountStatus.INVALID
        and (wake_blocked <= time.time())
    )
    return data


def _combo_view(svc: Services, combo: Combo, counts_24h: dict[str, int]) -> dict[str, Any]:
    """Enrich ``Combo.public()`` with member statuses, aggregated weekly_used_pct & 24h requests."""
    data = combo.public()
    members: list[dict[str, Any]] = []
    pcts: list[float] = []
    for acc_id in combo.account_ids:
        acc = svc.pool.get(acc_id)
        if acc is None:
            continue
        q = acc.meta.get("quota") if isinstance(acc.meta, dict) else None
        pct: float | None = None
        if isinstance(q, dict) and q.get("weekly_used_pct") is not None:
            try:
                pct = float(q["weekly_used_pct"])
                pcts.append(pct)
            except (TypeError, ValueError):
                pct = None
        members.append({
            "id": acc.id,
            "label": acc.label or acc.id,
            "enabled": acc.enabled,
            "status": acc.status.value,
            "has_cookies": bool(acc.cookies) and not acc.meta.get("placeholder_cookies"),
            "weekly_used_pct": pct,
            "quota": q,
        })
    data["members"] = members
    data["weekly_used_pct"] = round(sum(pcts) / len(pcts), 1) if pcts else None
    data["requests_24h"] = counts_24h.get(combo.name, 0)
    return data


@router.get("/status")
async def status(svc: Annotated[Services, Depends(get_services)]) -> dict[str, Any]:
    return {
        "version": __version__,
        "driver": await svc.driver.health(),
        "capabilities": svc.driver.capabilities.__dict__,
        "accounts": svc.pool.stats(),
        "combos": len(svc.combos.all()),
        "lanes": {
            "mode": svc.lanes.mode,
            "max_lanes": svc.lanes.max_lanes,
            "free_ram_mb": round(svc.lanes.free_ram_bytes() / (1024 * 1024), 1),
            "emergency_low_ram": svc.lanes.is_emergency_low_ram(),
        },
    }


# ---- accounts ----
@router.get("/accounts")
async def list_accounts(svc: Annotated[Services, Depends(get_services)]) -> dict[str, Any]:
    return {"data": [_account_view(svc, a) for a in svc.pool.all()]}


@router.post("/accounts")
async def create_account(body: AccountCreate, svc: Annotated[Services, Depends(get_services)]) -> dict[str, Any]:
    acc = _build_account(body)
    await svc.pool.upsert(acc)
    return {
        "account": _account_view(svc, acc),
        "missing_cookies": missing_session_cookies(acc.cookies),
    }


@router.post("/accounts/import")
async def import_accounts(body: AccountsImportRequest,
                          svc: Annotated[Services, Depends(get_services)]) -> dict[str, Any]:
    results: list[dict[str, Any]] = []
    for i, item in enumerate(body.accounts):
        try:
            acc = _build_account(item)
        except Muse2APIError as e:
            results.append({"index": i, "ok": False, "error": e.message, "code": e.code})
            continue
        await svc.pool.upsert(acc)
        results.append({
            "index": i,
            "ok": True,
            "account": _account_view(svc, acc),
            "missing_cookies": missing_session_cookies(acc.cookies),
        })
    return {"data": results}


@router.patch("/accounts/{account_id}")
async def update_account(account_id: str, body: AccountUpdate,
                         svc: Annotated[Services, Depends(get_services)]) -> dict[str, Any]:
    acc = _get(svc, account_id)
    if body.label is not None:
        acc.label = body.label
    if body.enabled is not None:
        acc.enabled = body.enabled
    if body.cookies is not None:
        parsed, parsed_exp = parse_cookies(body.cookies)
        acc.cookies = {k: v for k, v in parsed.items() if v}
        acc.cookie_expires = parsed_exp
        acc.meta.pop("placeholder_cookies", None)
        acc.meta.pop("hot_page", None)
        acc.status = AccountStatus.ACTIVE
        acc.last_error = None
    if body.cookie_expires is not None:
        acc.cookie_expires = body.cookie_expires
    await svc.pool.upsert(acc)
    if body.cookies is not None:
        await svc.driver.invalidate_account(acc)
        if acc.enabled and acc.cookies:
            svc.driver.prewarm(acc)
    return {"account": _account_view(svc, acc)}


@router.delete("/accounts/{account_id}")
async def delete_account(account_id: str, svc: Annotated[Services, Depends(get_services)]) -> dict[str, Any]:
    if not await svc.pool.remove(account_id):
        message = f"account '{account_id}' not found"
        raise NotFound(message)
    # REQ-CMB-06: automatically detach deleted account from any combos
    await svc.combos.remove_account(account_id)
    return {"deleted": account_id}


@router.post("/accounts/{account_id}/reset")
async def reset_account(account_id: str, svc: Annotated[Services, Depends(get_services)]) -> dict[str, Any]:
    acc = _get(svc, account_id)
    acc.status, acc.cooldown_until, acc.last_error = AccountStatus.ACTIVE, 0.0, None
    acc.meta.pop("kind_blocked_until", None)
    acc.meta.pop("wake_blocked_until", None)
    await svc.pool.upsert(acc)
    return {"account": _account_view(svc, acc)}


@router.post("/accounts/{account_id}/renew")
async def renew(account_id: str, svc: Annotated[Services, Depends(get_services)]) -> dict[str, Any]:
    _get(svc, account_id)
    return await renew_account(svc.pool, svc.driver, account_id)


@router.get("/accounts/{account_id}/quota")
async def account_quota(account_id: str,
                        svc: Annotated[Services, Depends(get_services)],
                        *, refresh: bool = False) -> dict[str, Any]:
    acc = _get(svc, account_id)
    if refresh and (forget := getattr(svc.driver, "forget_quota", None)):
        forget(acc.id)
    snapshot = await svc.driver.quota(acc)
    acc.meta["quota"] = {"checked_at": time.time(), **snapshot}
    await svc.pool.upsert(acc)
    return {"account_id": acc.id, "quota": acc.meta["quota"]}


# ---- combos (Phase 1 — REQ-CMB-05 & REQ-CMB-08) ----
@router.get("/combos")
async def list_combos(svc: Annotated[Services, Depends(get_services)]) -> dict[str, Any]:
    counts_24h = await svc.requests.combo_counts_24h()
    return {"data": [_combo_view(svc, c, counts_24h) for c in svc.combos.all()]}


@router.post("/combos")
async def create_combo(body: ComboCreate, svc: Annotated[Services, Depends(get_services)]) -> dict[str, Any]:
    combo = await svc.combos.create(
        name=body.name,
        account_ids=body.account_ids,
        strategy=body.strategy,
        kind=body.kind,
        pool=svc.pool,
        allow_fusion=body.allow_fusion,
    )
    counts_24h = await svc.requests.combo_counts_24h()
    return {"combo": _combo_view(svc, combo, counts_24h)}


@router.get("/combos/{combo_id}")
async def get_combo(combo_id: str, svc: Annotated[Services, Depends(get_services)]) -> dict[str, Any]:
    combo = svc.combos.get(combo_id)
    if combo is None:
        raise NotFound(f"combo '{combo_id}' not found")
    counts_24h = await svc.requests.combo_counts_24h()
    return {"combo": _combo_view(svc, combo, counts_24h)}


@router.patch("/combos/{combo_id}")
async def update_combo(
    combo_id: str,
    body: ComboUpdate,
    svc: Annotated[Services, Depends(get_services)],
) -> dict[str, Any]:
    combo = await svc.combos.update(
        combo_id,
        name=body.name,
        account_ids=body.account_ids,
        strategy=body.strategy,
        kind=body.kind,
        pool=svc.pool,
        allow_fusion=body.allow_fusion,
    )
    counts_24h = await svc.requests.combo_counts_24h()
    return {"combo": _combo_view(svc, combo, counts_24h)}


@router.delete("/combos/{combo_id}")
async def delete_combo(combo_id: str, svc: Annotated[Services, Depends(get_services)]) -> dict[str, Any]:
    if not await svc.combos.remove(combo_id):
        raise NotFound(f"combo '{combo_id}' not found")
    return {"deleted": combo_id}


# ---- browser extension ----
@router.get("/extension.zip")
async def extension_zip() -> Response:
    root = EXTENSION_DIR
    files = sorted(
        f for f in root.rglob("*")
        if f.is_file() and not f.is_symlink()
        and not any(part.startswith(".") for part in f.relative_to(root).parts)
    ) if root.is_dir() else []
    if not files:
        message = "the browser extension is not bundled with this server"
        raise NotFound(message)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for f in files:
            zf.write(f, f"muse2api-extension/{f.relative_to(root).as_posix()}")
    return Response(buf.getvalue(), media_type="application/zip", headers={
        "Content-Disposition": 'attachment; filename="muse2api-extension.zip"'})


# ---- tasks ----
@router.get("/tasks")
async def list_tasks(svc: Annotated[Services, Depends(get_services)],
                     limit: int = 100) -> dict[str, Any]:
    return {"data": [t.public_view() for t in svc.tasks.list(limit)]}


@router.post("/tasks/{task_id}/cancel")
async def cancel_task(task_id: str, svc: Annotated[Services, Depends(get_services)]) -> dict[str, Any]:
    return {"cancelled": await svc.tasks.cancel(task_id)}


# ---- threads & history (Phase 5 — REQ-MCP-05) ----
@router.get("/threads")
async def list_threads(svc: Annotated[Services, Depends(get_services)]) -> dict[str, Any]:
    return {"data": await svc.driver.list_threads(svc.pool.all())}


@router.get("/threads/{thread_id}/history")
async def get_thread_history(
    thread_id: str,
    svc: Annotated[Services, Depends(get_services)],
    limit: int = 20,
) -> dict[str, Any]:
    return {
        "thread_id": thread_id,
        "data": await svc.driver.thread_history(thread_id, limit=max(1, min(200, limit))),
    }


# ---- client API keys (Phase 4 — REQ-KEY-03) ----
def _get_key(svc: Services, key_id: str) -> ApiKey:
    key = svc.keys.get(key_id)
    if key is None:
        message = f"key '{key_id}' not found"
        raise NotFound(message)
    return key


BUILTIN_KEYS = ("legacy", "admin")
_NO_USAGE = {"total": 0, "requests_24h": 0, "errors_24h": 0, "last_request_at": None}


def _usage(row: dict[str, Any] | None) -> dict[str, Any]:
    if row is None:
        return dict(_NO_USAGE)
    return {k: row.get(k, _NO_USAGE[k]) for k in _NO_USAGE}


@router.get("/keys")
async def list_keys(svc: Annotated[Services, Depends(get_services)]) -> dict[str, Any]:
    usage = {r["key_id"]: r for r in (await svc.requests.key_usage())["data"]}
    return {
        "data": [{**k.public(), "usage": _usage(usage.get(k.id))} for k in svc.keys.all()],
        "builtin": [{"id": b, "name": b, "allow": [], "usage": _usage(usage.get(b))} for b in BUILTIN_KEYS],
    }


@router.get("/keys/usage")
async def key_usage(svc: Annotated[Services, Depends(get_services)]) -> dict[str, Any]:
    return await svc.requests.key_usage()


@router.post("/keys")
async def create_key(body: KeyCreate, svc: Annotated[Services, Depends(get_services)]) -> dict[str, Any]:
    key, plaintext = await svc.keys.create(body.name.strip(), body.note, allow=body.allow)
    return {"key": key.public(), "api_key": plaintext}


@router.patch("/keys/{key_id}")
async def update_key(key_id: str, body: KeyUpdate, svc: Annotated[Services, Depends(get_services)]) -> dict[str, Any]:
    key = _get_key(svc, key_id)
    if body.name is not None:
        key.name = body.name.strip()
    if body.note is not None:
        key.note = body.note
    if body.revoked is not None:
        key.revoked = body.revoked
    if body.allow is not None:
        key.allow = _normalize_allow(body.allow)
    await svc.keys.save()
    return {"key": key.public()}


@router.delete("/keys/{key_id}")
async def delete_key(key_id: str, svc: Annotated[Services, Depends(get_services)]) -> dict[str, Any]:
    if not await svc.keys.remove(key_id):
        message = f"key '{key_id}' not found"
        raise NotFound(message)
    return {"deleted": key_id}


# ---- request log ----
class RequestFilter(BaseModel):
    key_id: str | None = None
    account_id: str | None = None
    combo: str | None = None
    denied: bool | None = None
    status: Literal["2xx", "3xx", "4xx", "5xx", "failed", "denied"] | None = None
    path: str | None = None
    since: float | None = Field(default=None, description="Unix seconds")
    hide_polls: bool = False
    limit: int = Field(default=100, ge=1, le=500)
    offset: int = Field(default=0, ge=0)


@router.get("/requests")
async def list_requests(
    svc: Annotated[Services, Depends(get_services)],
    filters: Annotated[RequestFilter, Depends()],
) -> dict[str, Any]:
    return await svc.requests.query(RequestQuery(
        key_id=filters.key_id,
        account_id=filters.account_id,
        combo=filters.combo,
        denied=filters.denied,
        status=filters.status,
        path=filters.path,
        since=filters.since,
        hide_polls=filters.hide_polls,
        limit=filters.limit,
        offset=filters.offset,
    ))


@router.get("/stats")
async def stats(svc: Annotated[Services, Depends(get_services)],
                window: Literal["1h", "24h", "7d"] = "24h") -> dict[str, Any]:
    return {"now": time.time(), **await svc.requests.stats(window)}
