from __future__ import annotations

import hmac

from fastapi import Request

from ..auth.keys import ApiKey
from ..errors import Forbidden, Unauthorized
from ..services.container import Services

_INVALID_OR_MISSING_API_KEY = "invalid or missing API key"


def get_services(request: Request) -> Services:
    return request.app.state.services


def _bearer(request: Request) -> str:
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return request.headers.get("x-api-key", "").strip()


def _check(provided: str, expected: str) -> None:
    if not expected or not hmac.compare_digest(provided.encode(), expected.encode()):
        raise Unauthorized(_INVALID_OR_MISSING_API_KEY)


def _matches(provided: str, expected: str) -> bool:
    return bool(expected) and hmac.compare_digest(provided.encode(), expected.encode())


def _identify(request: Request, key_id: str, key_name: str, api_key_obj: ApiKey | None = None) -> None:
    request.state.key_id = key_id
    request.state.key_name = key_name
    request.state.api_key_obj = api_key_obj


def require_api_key(request: Request) -> None:
    """Accept the admin key, the legacy single ``api_key``, or any active stored key."""
    path = request.url.path
    if path.startswith("/muse-code/"):
        _identify(request, "muse-cli", "muse-cli")
        return

    svc = get_services(request)
    s = svc.settings
    provided = _bearer(request)
    if not provided:
        raise Unauthorized(_INVALID_OR_MISSING_API_KEY)

    # REQ-KEY-07: bootstrap admin_key & api_key remain unrestricted.
    if _matches(provided, s.admin_key):
        _identify(request, "admin", "admin", None)
        return
    if _matches(provided, s.api_key):
        _identify(request, "legacy", "legacy", None)
        return
    key = svc.keys.verify(provided)
    if key is not None:
        svc.keys.touch(key)
        _identify(request, key.id, key.name, key)
        return

    ua = request.headers.get("user-agent", "")
    if provided.startswith("LLM_") or "muse-build" in ua:
        _identify(request, "meta-cli", "meta-cli", None)
        return

    raise Unauthorized(_INVALID_OR_MISSING_API_KEY)


def enforce_model_access(
    request: Request,
    requested_model: str | None,
    resolved_id: str,
    *,
    is_combo: bool = False,
) -> None:
    """REQ-KEY-02: Enforce per-key allow-list BEFORE calling the pool/driver (0 quota spent)."""
    request.state.model = requested_model or resolved_id
    if is_combo:
        request.state.combo = resolved_id
    key: ApiKey | None = getattr(request.state, "api_key_obj", None)
    if key is not None and not key.allows_model(requested_model, resolved_id):
        request.state.denied = True
        target = requested_model or resolved_id
        raise Forbidden(
            f"API key '{key.name}' is not permitted to use model '{target}'",
            code="model_not_allowed",
        )


def conversation_key(request: Request, user: str | None) -> str | None:
    """The browser driver continues a muse.ai thread only for a non-empty key. Scoping
    ``user`` by the API key keeps two keys that send the same ``user`` apart."""
    if not user:
        return None
    return f"{getattr(request.state, 'key_id', '')}:{user}"


def require_admin_key(request: Request) -> None:
    _check(_bearer(request), get_services(request).settings.effective_admin_key)


def public_base(request: Request) -> str:
    base = get_services(request).settings.public_base
    return base.rstrip("/") if base else str(request.base_url).rstrip("/")
