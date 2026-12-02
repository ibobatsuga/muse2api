"""Client API keys with optional per-key model/combo allow-lists (Phase 4).

Persisted to ``data/keys.json``. Only a SHA-256 hash and a short display prefix
are stored; the plaintext key is returned once, when it is created.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import secrets
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

log = logging.getLogger(__name__)

KEY_PREFIX = "m2a-"
_DISPLAY_LEN = 8

# Six standard IVO keys created on initial deployment (REQ-KEY-04).
IVO_DEFAULT_KEYS: tuple[tuple[str, str], ...] = (
    ("claude-orchestrator", "Kunci Orchestrator Claude (MCP + HTTP)"),
    ("dashdimsum-dashboard", "Kunci Dashboard IVO (dashdimsum)"),
    ("om-bobi", "Kunci Pimpinan — Om Bobi"),
    ("ceo", "Kunci Pimpinan — CEO"),
    ("coo", "Kunci Pimpinan — COO"),
    ("cto", "Kunci Pimpinan — CTO"),
)


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def generate_key() -> str:
    return KEY_PREFIX + secrets.token_urlsafe(24)


def _normalize_allow(allow: list[str] | None) -> list[str]:
    if not allow:
        return []
    seen: set[str] = set()
    out: list[str] = []
    for item in allow:
        clean = item.strip()
        if clean and clean not in seen:
            seen.add(clean)
            out.append(clean)
    return out


class ApiKey(BaseModel):
    id: str = Field(default_factory=lambda: "key_" + uuid.uuid4().hex[:10])
    name: str
    prefix: str
    hash: str
    created_at: float = Field(default_factory=time.time)
    last_used_at: float = 0.0
    revoked: bool = False
    note: str = ""
    # REQ-KEY-01 & REQ-KEY-06: empty list = unrestricted (seamless additive migration).
    allow: list[str] = Field(default_factory=list)

    def allows_model(self, requested_model: str | None, resolved_id: str | None = None) -> bool:
        """True when this key may invoke ``requested_model`` / ``resolved_id``."""
        if not self.allow or "*" in self.allow:
            return True
        allowed = set(self.allow)
        if requested_model and requested_model in allowed:
            return True
        if resolved_id and resolved_id in allowed:
            return True
        return False

    def public(self) -> dict[str, Any]:
        """Serialisable view without the hash."""
        return self.model_dump(mode="json", exclude={"hash"})


class KeyStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._keys: dict[str, ApiKey] = {}
        self._lock = asyncio.Lock()
        self._dirty = False

    async def load(self) -> None:
        if not self.path.is_file():
            return
        raw = await asyncio.to_thread(self.path.read_text, encoding="utf-8")
        if raw.strip():
            self._keys = {k.id: k for k in (ApiKey.model_validate(i) for i in json.loads(raw))}

    def all(self) -> list[ApiKey]:
        return sorted(self._keys.values(), key=lambda k: k.created_at)

    def get(self, key_id: str) -> ApiKey | None:
        return self._keys.get(key_id)

    def by_name(self, name: str) -> ApiKey | None:
        target = name.strip().lower()
        for k in self._keys.values():
            if k.name.strip().lower() == target:
                return k
        return None

    def verify(self, provided: str) -> ApiKey | None:
        """Return the active key matching ``provided``, comparing hashes in constant time."""
        if not provided:
            return None
        digest = hash_key(provided)
        found = None
        for key in self._keys.values():
            if hmac.compare_digest(digest, key.hash) and not key.revoked:
                found = key
        return found

    def touch(self, key: ApiKey) -> None:
        now = time.time()
        if now - key.last_used_at >= 1:
            key.last_used_at = now
            self._dirty = True

    async def create(
        self,
        name: str,
        note: str = "",
        allow: list[str] | None = None,
    ) -> tuple[ApiKey, str]:
        plaintext = generate_key()
        key = ApiKey(
            name=name,
            note=note,
            prefix=plaintext[:_DISPLAY_LEN],
            hash=hash_key(plaintext),
            allow=_normalize_allow(allow),
        )
        self._keys[key.id] = key
        await self.save()
        return key, plaintext

    async def seed_ivo_keys(self, vault_file: Path | None = None) -> dict[str, str]:
        """Ensure the 6 IVO default keys exist on deployment (REQ-KEY-04).

        Newly created plaintext tokens are written once to ``vault_file`` (chmod 0600)
        inside the VM data directory and never logged or exported via API.
        """
        created_tokens: dict[str, str] = {}
        for key_name, note in IVO_DEFAULT_KEYS:
            if self.by_name(key_name) is not None:
                continue
            key, token = await self.create(name=key_name, note=note, allow=[])
            created_tokens[key.name] = token

        if created_tokens and vault_file is not None:
            await asyncio.to_thread(_write_vault_tokens, vault_file, created_tokens)
        return created_tokens

    async def remove(self, key_id: str) -> bool:
        if self._keys.pop(key_id, None) is None:
            return False
        await self.save()
        return True

    async def save(self) -> None:
        self._dirty = False
        payload = json.dumps(
            [k.model_dump(mode="json") for k in self.all()],
            ensure_ascii=False,
            indent=2,
        )
        async with self._lock:
            await asyncio.to_thread(self._atomic_write, payload)

    async def flush(self) -> None:
        if self._dirty:
            try:
                await self.save()
            except OSError:
                self._dirty = True
                log.exception("failed to write %s", self.path)

    def _atomic_write(self, payload: str) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".keys.", suffix=".tmp")
        tmp_path = Path(tmp)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(payload)
            tmp_path.chmod(0o600)
            tmp_path.replace(self.path)
        except BaseException:
            if tmp_path.exists():
                tmp_path.unlink()
            raise


def _write_vault_tokens(vault_file: Path, created_tokens: dict[str, str]) -> None:
    existing_vault: dict[str, str] = {}
    if vault_file.is_file():
        try:
            existing_vault = json.loads(vault_file.read_text(encoding="utf-8"))
        except Exception:
            existing_vault = {}
    existing_vault.update(created_tokens)
    vault_file.parent.mkdir(parents=True, exist_ok=True)
    vault_file.write_text(json.dumps(existing_vault, indent=2) + "\n", encoding="utf-8")
    vault_file.chmod(0o600)
