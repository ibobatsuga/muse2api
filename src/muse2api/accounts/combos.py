"""Brand combos: named account groups with their own routing strategy and model kind.

Ported from muse-gateway's combo concept onto muse2api's async AccountPool (Phase 1).
Persisted atomically to ``data/combos.json``.
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import time
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, Field

from ..core.models import ModelKind
from ..errors import Conflict, InvalidRequest, NotFound
from .model import Account

if TYPE_CHECKING:
    from .pool import AccountPool

ComboStrategy = Literal["affinity", "round_robin", "lru", "fusion"]
VALID_COMBO_STRATEGIES = ("affinity", "round_robin", "lru", "fusion")

# Six IVO brand combos seeded on vps-dimsum (REQ-CMB-02).
IVO_BRAND_SPECS: tuple[tuple[str, str, str], ...] = (
    ("admin-dj", "acc_admin_dj", "Admin DJ"),
    ("bikin-jingle", "acc_bikin_jingle", "Bikin Jingle"),
    ("indovoiceover", "acc_indovoiceover", "Indovoiceover"),
    ("print-pose", "acc_print_pose", "Print & Pose"),
    ("instadeck", "acc_instadeck", "Instadeck"),
    ("fluxy", "acc_fluxy", "Fluxy"),
)

FUSION_QUOTA_WARNING = (
    "Peringatan: strategi fusion menjalankan semua akun kandidat sekaligus (race) "
    "dan memakai kuota SEMUA akun kandidat pada setiap request."
)


class Combo(BaseModel):
    id: str = Field(default_factory=lambda: "cmb_" + uuid.uuid4().hex[:10])
    name: str
    account_ids: list[str] = Field(default_factory=list)
    strategy: ComboStrategy = "affinity"
    kind: ModelKind = "chat"
    created_at: float = Field(default_factory=time.time)

    def public(self) -> dict[str, Any]:
        data = self.model_dump(mode="json")
        if self.strategy == "fusion":
            data["warning"] = FUSION_QUOTA_WARNING
        return data


def _dedupe(ids: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in ids:
        clean = item.strip()
        if clean and clean not in seen:
            seen.add(clean)
            out.append(clean)
    return out


class ComboStore:
    """Persistent registry of named model combos stored in ``data/combos.json``."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._combos: dict[str, Combo] = {}
        self._lock = asyncio.Lock()

    async def load(self) -> None:
        if not self.path.is_file():
            return
        raw = await asyncio.to_thread(self.path.read_text, encoding="utf-8")
        if raw.strip():
            items = json.loads(raw)
            self._combos = {c.id: c for c in (Combo.model_validate(i) for i in items)}

    def all(self) -> list[Combo]:
        return sorted(self._combos.values(), key=lambda c: c.created_at)

    def get(self, combo_id: str) -> Combo | None:
        return self._combos.get(combo_id)

    def by_name(self, name: str | None) -> Combo | None:
        if not name:
            return None
        target = name.strip()
        for combo in self._combos.values():
            if combo.name == target:
                return combo
        return None

    def _validate(
        self,
        *,
        name: str,
        account_ids: list[str],
        strategy: ComboStrategy,
        pool: AccountPool,
        allow_fusion: bool,
        exclude_id: str | None = None,
    ) -> tuple[str, list[str]]:
        clean_name = name.strip()
        if not clean_name:
            raise InvalidRequest("combo name must not be empty")
        existing = self.by_name(clean_name)
        if existing is not None and existing.id != exclude_id:
            raise Conflict(f"combo '{clean_name}' already exists", code="duplicate_combo")

        if strategy == "fusion" and not allow_fusion:
            raise InvalidRequest(
                "fusion memakai kuota SEMUA akun kandidat per request; "
                "set allow_fusion=true explicitly to enable strategy='fusion'",
                code="fusion_confirmation_required",
            )

        deduped = _dedupe(account_ids)
        if not deduped:
            raise InvalidRequest("combo must include at least 1 account_id")

        enabled_count = 0
        for acc_id in deduped:
            acc = pool.get(acc_id)
            if acc is None:
                raise InvalidRequest(f"unknown account_id '{acc_id}'")
            if acc.enabled:
                enabled_count += 1
        if enabled_count < 1:
            raise InvalidRequest("combo must contain at least 1 enabled account")

        return clean_name, deduped

    async def create(
        self,
        *,
        name: str,
        account_ids: list[str],
        strategy: ComboStrategy = "affinity",
        kind: ModelKind = "chat",
        pool: AccountPool,
        allow_fusion: bool = False,
    ) -> Combo:
        clean_name, clean_ids = self._validate(
            name=name,
            account_ids=account_ids,
            strategy=strategy,
            pool=pool,
            allow_fusion=allow_fusion,
        )
        combo = Combo(name=clean_name, account_ids=clean_ids, strategy=strategy, kind=kind)
        self._combos[combo.id] = combo
        await self.save()
        return combo

    async def update(
        self,
        combo_id: str,
        *,
        name: str | None = None,
        account_ids: list[str] | None = None,
        strategy: ComboStrategy | None = None,
        kind: ModelKind | None = None,
        pool: AccountPool,
        allow_fusion: bool = False,
    ) -> Combo:
        combo = self.get(combo_id)
        if combo is None:
            raise NotFound(f"combo '{combo_id}' not found")

        next_name = name if name is not None else combo.name
        next_ids = account_ids if account_ids is not None else combo.account_ids
        next_strategy = strategy if strategy is not None else combo.strategy
        next_kind = kind if kind is not None else combo.kind

        # Keep allow_fusion implicit if combo was already explicitly created as fusion
        effective_allow_fusion = allow_fusion or (combo.strategy == "fusion" and strategy is None)
        clean_name, clean_ids = self._validate(
            name=next_name,
            account_ids=next_ids,
            strategy=next_strategy,
            pool=pool,
            allow_fusion=effective_allow_fusion,
            exclude_id=combo.id,
        )
        combo.name = clean_name
        combo.account_ids = clean_ids
        combo.strategy = next_strategy
        combo.kind = next_kind
        await self.save()
        return combo

    async def remove(self, combo_id: str) -> bool:
        if self._combos.pop(combo_id, None) is None:
            return False
        await self.save()
        return True

    async def remove_account(self, account_id: str) -> int:
        """Remove a deleted account from all combos (REQ-CMB-06)."""
        touched = 0
        for combo in self._combos.values():
            if account_id in combo.account_ids:
                combo.account_ids = [a for a in combo.account_ids if a != account_id]
                touched += 1
        if touched:
            await self.save()
        return touched

    async def seed_ivo_defaults(self, pool: AccountPool) -> list[Combo]:
        """Ensure the 4 IVO brand combos exist (REQ-CMB-02).

        Matches existing accounts by label/id first; creates placeholder brand
        account slots if not yet imported so combos resolve immediately and can
        later receive live muse.ai cookies via PATCH /admin/accounts/{id}.
        """
        created: list[Combo] = []
        existing_accounts = pool.all()
        for combo_name, default_acc_id, brand_label in IVO_BRAND_SPECS:
            if self.by_name(combo_name) is not None:
                continue
            matched = next(
                (
                    a
                    for a in existing_accounts
                    if a.id == default_acc_id
                    or a.label.strip().lower() in (brand_label.lower(), combo_name.lower())
                ),
                None,
            )
            if matched is None:
                matched = Account(
                    id=default_acc_id,
                    label=brand_label,
                    enabled=True,
                    cookies={},
                    meta={"brand": combo_name, "placeholder_cookies": True},
                )
                await pool.upsert(matched)
                existing_accounts.append(matched)
            elif not matched.enabled:
                matched.enabled = True
                await pool.upsert(matched)

            combo = Combo(
                name=combo_name,
                account_ids=[matched.id],
                strategy="affinity",
                kind="chat",
            )
            self._combos[combo.id] = combo
            created.append(combo)

        if created:
            await self.save()
        return created

    async def save(self) -> None:
        payload = json.dumps(
            [c.model_dump(mode="json") for c in self.all()],
            ensure_ascii=False,
            indent=2,
        )
        async with self._lock:
            await asyncio.to_thread(self._atomic_write, payload)

    def _atomic_write(self, payload: str) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".combos.", suffix=".tmp")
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
