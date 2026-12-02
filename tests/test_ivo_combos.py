"""Phase 1 tests: Brand Combos, affinity/thread persistence, failover, fusion, and quota (REQ-CMB-01..09)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from muse2api.app import create_app
from muse2api.config import Settings
from muse2api.core.models import resolve_any_model, resolve_model
from muse2api.drivers.mock import MockDriver
from muse2api.errors import InvalidRequest, UpstreamError


def _add_account(client: TestClient, admin: dict[str, str], label: str, *, enabled: bool = True) -> dict[str, Any]:
    r = client.post(
        "/admin/accounts",
        headers=admin,
        json={
            "label": label,
            "enabled": enabled,
            "cookies": {"hatch_sess": f"sess-{label}", "hatch_native_auth_device": f"dev-{label}"},
        },
    )
    assert r.status_code == 200
    return r.json()["account"]


def test_combo_crud_and_models_listing(client: TestClient, auth: dict[str, str], admin: dict[str, str]):
    a1 = _add_account(client, admin, "Admin DJ")
    a2 = _add_account(client, admin, "Bikin Jingle")

    created = client.post(
        "/admin/combos",
        headers=admin,
        json={"name": "admin-dj", "account_ids": [a1["id"]], "strategy": "affinity", "kind": "chat"},
    )
    assert created.status_code == 200
    combo = created.json()["combo"]
    assert combo["name"] == "admin-dj"
    assert combo["strategy"] == "affinity"
    assert combo["kind"] == "chat"
    assert combo["account_ids"] == [a1["id"]]

    # Duplicate name -> 409 (REQ-CMB-06)
    dup = client.post(
        "/admin/combos",
        headers=admin,
        json={"name": "admin-dj", "account_ids": [a1["id"]]},
    )
    assert dup.status_code == 409

    # GET /v1/models exposes combos alongside standard models & aliases (REQ-CMB-03)
    models = client.get("/v1/models", headers=auth).json()["data"]
    by_id = {m["id"]: m for m in models}
    assert "admin-dj" in by_id
    assert by_id["admin-dj"]["owned_by"] == "ivo-combo"
    assert by_id["admin-dj"]["strategy"] == "affinity"

    # PATCH combo
    patched = client.patch(
        f"/admin/combos/{combo['id']}",
        headers=admin,
        json={"account_ids": [a1["id"], a2["id"]], "strategy": "round_robin"},
    )
    assert patched.status_code == 200
    assert patched.json()["combo"]["strategy"] == "round_robin"
    assert patched.json()["combo"]["account_ids"] == [a1["id"], a2["id"]]

    # GET single combo
    single = client.get(f"/admin/combos/{combo['id']}", headers=admin)
    assert single.status_code == 200
    assert single.json()["combo"]["id"] == combo["id"]

    # DELETE combo
    deleted = client.delete(f"/admin/combos/{combo['id']}", headers=admin)
    assert deleted.status_code == 200
    assert client.get(f"/admin/combos/{combo['id']}", headers=admin).status_code == 404


def test_combo_validation_unknown_and_disabled_accounts(client: TestClient, admin: dict[str, str]):
    disabled = _add_account(client, admin, "DisabledAcc", enabled=False)

    # Unknown account_id -> 400 (REQ-CMB-06)
    r_unknown = client.post(
        "/admin/combos",
        headers=admin,
        json={"name": "bad-unknown", "account_ids": ["acc_does_not_exist"]},
    )
    assert r_unknown.status_code == 400

    # Empty account_ids -> 400
    r_empty = client.post(
        "/admin/combos",
        headers=admin,
        json={"name": "bad-empty", "account_ids": []},
    )
    assert r_empty.status_code == 400

    # Only disabled account -> 400 (must have >= 1 enabled account)
    r_disabled = client.post(
        "/admin/combos",
        headers=admin,
        json={"name": "bad-disabled", "account_ids": [disabled["id"]]},
    )
    assert r_disabled.status_code == 400


def test_combo_auto_removes_deleted_account(client: TestClient, admin: dict[str, str]):
    a1 = _add_account(client, admin, "Acc1")
    a2 = _add_account(client, admin, "Acc2")
    cmb = client.post(
        "/admin/combos",
        headers=admin,
        json={"name": "print-pose", "account_ids": [a1["id"], a2["id"]]},
    ).json()["combo"]

    # Deleting a1 automatically detaches it from print-pose (REQ-CMB-06)
    assert client.delete(f"/admin/accounts/{a1['id']}", headers=admin).status_code == 200
    updated = client.get(f"/admin/combos/{cmb['id']}", headers=admin).json()["combo"]
    assert updated["account_ids"] == [a2["id"]]


def test_resolve_model_order_and_kind_guard(client: TestClient, admin: dict[str, str]):
    a1 = _add_account(client, admin, "Indovoiceover")
    client.post(
        "/admin/combos",
        headers=admin,
        json={"name": "indovoiceover", "account_ids": [a1["id"]], "kind": "chat"},
    )
    svc = getattr(client.app, "state").services

    # 1. Exact combo match
    spec = resolve_model("indovoiceover", "chat", combos=svc.combos)
    assert spec.is_combo is True and spec.id == "indovoiceover"

    # Wrong kind raises InvalidRequest (400)
    with pytest.raises(InvalidRequest):
        resolve_model("indovoiceover", "video", combos=svc.combos)

    # 2. Alias match
    alias_spec = resolve_model("gpt-4o", "chat", combos=svc.combos)
    assert alias_spec.id == "muse-chat" and alias_spec.is_combo is False

    # 3. Fallback on OpenAI endpoint vs strict rejection on /v1/tasks
    fallback = resolve_model("unknown-custom-name", "chat", combos=svc.combos)
    assert fallback.id == "muse-spark-1.3"
    with pytest.raises(InvalidRequest):
        resolve_any_model("unknown-custom-name", combos=svc.combos)


def test_combo_affinity_three_consecutive_requests_same_account_and_thread(
    client: TestClient, auth: dict[str, str], admin: dict[str, str]
):
    a1 = _add_account(client, admin, "AdminDJ-Primary")
    a2 = _add_account(client, admin, "AdminDJ-Backup")
    client.post(
        "/admin/combos",
        headers=admin,
        json={"name": "admin-dj", "account_ids": [a1["id"], a2["id"]], "strategy": "affinity"},
    )

    thread_urls: list[str] = []
    for i in range(3):
        r = client.post(
            "/v1/chat/completions",
            headers=auth,
            json={
                "model": "admin-dj",
                "user": "claude-orchestrator",
                "messages": [{"role": "user", "content": f"halo pesan ke-{i + 1}"}],
            },
        )
        assert r.status_code == 200
        body = r.json()
        assert body["model"] == "admin-dj"
        assert body.get("thread_url"), body
        thread_urls.append(body["thread_url"])

    # All 3 calls hit the exact same sticky thread & account (REQ-CMB-04)
    assert len(set(thread_urls)) == 1
    rows = client.get("/admin/requests", headers=admin, params={"combo": "admin-dj"}).json()["data"]
    assert len(rows) == 3
    account_ids = {row["account_id"] for row in rows}
    assert len(account_ids) == 1
    assert next(iter(account_ids)) in {a1["id"], a2["id"]}


def test_combo_responses_endpoint_returns_thread_url(client: TestClient, auth: dict[str, str], admin: dict[str, str]):
    a1 = _add_account(client, admin, "BikinJingle")
    client.post(
        "/admin/combos",
        headers=admin,
        json={"name": "bikin-jingle", "account_ids": [a1["id"]], "strategy": "affinity"},
    )
    r = client.post(
        "/v1/responses",
        headers=auth,
        json={"model": "bikin-jingle", "user": "ceo", "input": "status jingle hari ini"},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["thread_url"].startswith("https://muse.ai/thread/")


def test_combo_failover_within_candidates_and_never_leaks_outside_combo(
    settings: Settings, auth: dict[str, str], admin: dict[str, str]
):
    class FlakyFirstAccountDriver(MockDriver):
        def __init__(self) -> None:
            super().__init__(delay=0)
            self.fail_ids: set[str] = set()
            self.called_ids: list[str] = []

        async def chat_stream(self, account, req):
            self.called_ids.append(account.id)
            if account.id in self.fail_ids:
                raise UpstreamError(f"upstream failed on {account.id}")
            async for delta in super().chat_stream(account, req):
                yield delta

    drv = FlakyFirstAccountDriver()
    app = create_app(settings, drv)
    with TestClient(app) as c:
        outside = _add_account(c, admin, "OutsideBrand")
        c1 = _add_account(c, admin, "ComboMember1")
        c2 = _add_account(c, admin, "ComboMember2")
        c.post(
            "/admin/combos",
            headers=admin,
            json={"name": "indovoiceover", "account_ids": [c1["id"], c2["id"]], "strategy": "round_robin"},
        )

        # Fail c1 -> seamlessly fails over to c2 (REQ-CMB-07)
        drv.fail_ids = {c1["id"]}
        ok = c.post(
            "/v1/chat/completions",
            headers=auth,
            json={"model": "indovoiceover", "messages": [{"role": "user", "content": "uji failover"}]},
        )
        assert ok.status_code == 200
        assert outside["id"] not in drv.called_ids

        # Fail BOTH c1 and c2 -> returns honest 502 error and NEVER touches `outside`!
        drv.called_ids.clear()
        drv.fail_ids = {c1["id"], c2["id"]}
        c.post(f"/admin/accounts/{c1['id']}/reset", headers=admin)
        c.post(f"/admin/accounts/{c2['id']}/reset", headers=admin)
        err = c.post(
            "/v1/chat/completions",
            headers=auth,
            json={"model": "indovoiceover", "messages": [{"role": "user", "content": "semua gagal"}]},
        )
        assert err.status_code in (502, 503)
        assert outside["id"] not in drv.called_ids


def test_combo_fusion_requires_explicit_opt_in_and_logs_all_raced_accounts(
    client: TestClient, auth: dict[str, str], admin: dict[str, str]
):
    a1 = _add_account(client, admin, "FusionA")
    a2 = _add_account(client, admin, "FusionB")

    # Without allow_fusion=True -> 400 (REQ-CMB-09)
    denied = client.post(
        "/admin/combos",
        headers=admin,
        json={"name": "race-combo", "account_ids": [a1["id"], a2["id"]], "strategy": "fusion"},
    )
    assert denied.status_code == 400
    assert denied.json()["error"]["code"] == "fusion_confirmation_required"

    # With allow_fusion=True -> created + includes explicit quota warning
    created = client.post(
        "/admin/combos",
        headers=admin,
        json={
            "name": "race-combo",
            "account_ids": [a1["id"], a2["id"]],
            "strategy": "fusion",
            "allow_fusion": True,
        },
    )
    assert created.status_code == 200
    combo = created.json()["combo"]
    assert "kuota SEMUA akun" in combo["warning"]

    # Calling fusion races both accounts and logs N=2 rows in requests.db (REQ-CMB-09)
    res = client.post(
        "/v1/chat/completions",
        headers=auth,
        json={"model": "race-combo", "messages": [{"role": "user", "content": "cepat jawab"}]},
    )
    assert res.status_code == 200
    rows = client.get("/admin/requests", headers=admin, params={"combo": "race-combo"}).json()["data"]
    assert len(rows) == 2
    assert {r["account_id"] for r in rows} == {a1["id"], a2["id"]}


def test_combo_quota_aggregation_and_24h_request_count(
    client: TestClient, auth: dict[str, str], admin: dict[str, str]
):
    a1 = _add_account(client, admin, "BrandQuota1")
    a2 = _add_account(client, admin, "BrandQuota2")
    # Refresh quota on both accounts (MockDriver returns weekly_used_pct=0)
    assert client.get(f"/admin/accounts/{a1['id']}/quota", headers=admin).status_code == 200
    assert client.get(f"/admin/accounts/{a2['id']}/quota", headers=admin).status_code == 200

    svc = getattr(client.app, "state").services
    svc.pool.get(a1["id"]).meta["quota"]["weekly_used_pct"] = 20.0
    svc.pool.get(a2["id"]).meta["quota"]["weekly_used_pct"] = 40.0

    cmb = client.post(
        "/admin/combos",
        headers=admin,
        json={"name": "print-pose", "account_ids": [a1["id"], a2["id"]]},
    ).json()["combo"]
    assert cmb["weekly_used_pct"] == 30.0
    assert cmb["requests_24h"] == 0

    assert client.post(
        "/v1/chat/completions",
        headers=auth,
        json={"model": "print-pose", "messages": [{"role": "user", "content": "cek kuota"}]},
    ).status_code == 200

    refreshed = client.get(f"/admin/combos/{cmb['id']}", headers=admin).json()["combo"]
    assert refreshed["requests_24h"] == 1
    assert len(refreshed["members"]) == 2


def test_seed_ivo_defaults_creates_four_brand_combos_and_six_keys(tmp_path: Path):
    s = Settings(
        _env_file=None,  # type: ignore[call-arg]
        data_dir=tmp_path / "ivo_data",
        api_key="boot-key",
        admin_key="adm-key",
        driver="mock",
        seed_ivo_defaults=True,
    )
    app = create_app(s, MockDriver(delay=0))
    headers = {"Authorization": "Bearer adm-key"}
    with TestClient(app) as c:
        combos = c.get("/admin/combos", headers=headers).json()["data"]
        names = [x["name"] for x in combos]
        assert names == ["admin-dj", "bikin-jingle", "indovoiceover", "print-pose"]
        assert all(x["strategy"] == "affinity" and x["kind"] == "chat" for x in combos)

        keys = c.get("/admin/keys", headers=headers).json()["data"]
        key_names = {k["name"] for k in keys}
        assert {
            "claude-orchestrator",
            "dashdimsum-dashboard",
            "om-bobi",
            "ceo",
            "coo",
            "cto",
        } <= key_names
        initial_file = (tmp_path / "ivo_data" / ".initial_ivo_keys.json")
        assert initial_file.is_file()
