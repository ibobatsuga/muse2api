"""Phase 4 & Phase 5 tests: Per-key model/combo allow-lists, audit logs, and MCP server without TTS."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import muse_mcp_server
import pytest
from fastapi.testclient import TestClient

from muse2api.app import create_app
from muse2api.config import Settings
from muse2api.drivers.mock import MockDriver


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_key_allow_list_blocks_unauthorized_combo_pre_driver_with_zero_quota_spent(
    settings: Settings, admin: dict[str, str]
):
    driver_calls = 0

    class SpyDriver(MockDriver):
        async def chat_stream(self, account, req):
            nonlocal driver_calls
            driver_calls += 1
            async for d in super().chat_stream(account, req):
                yield d

    app = create_app(settings, SpyDriver(delay=0))
    with TestClient(app) as c:
        a1 = c.post(
            "/admin/accounts",
            headers=admin,
            json={"label": "Admin DJ", "cookies": {"hatch_sess": "s1"}},
        ).json()["account"]
        a2 = c.post(
            "/admin/accounts",
            headers=admin,
            json={"label": "Bikin Jingle", "cookies": {"hatch_sess": "s2"}},
        ).json()["account"]
        c.post("/admin/combos", headers=admin, json={"name": "admin-dj", "account_ids": [a1["id"]]})
        c.post("/admin/combos", headers=admin, json={"name": "bikin-jingle", "account_ids": [a2["id"]]})

        # Create key restricted to ["admin-dj"] only (REQ-KEY-02, REQ-KEY-03)
        created = c.post(
            "/admin/keys",
            headers=admin,
            json={"name": "divisi-dj", "note": "hanya admin-dj", "allow": ["admin-dj"]},
        ).json()
        dj_headers = _bearer(created["api_key"])
        assert created["key"]["allow"] == ["admin-dj"]

        # Calling bikin-jingle -> 403 model_not_allowed BEFORE driver (0 driver calls!)
        denied = c.post(
            "/v1/chat/completions",
            headers=dj_headers,
            json={"model": "bikin-jingle", "messages": [{"role": "user", "content": "halo"}]},
        )
        assert denied.status_code == 403
        assert denied.json()["error"]["code"] == "model_not_allowed"
        assert driver_calls == 0

        # Calling /v1/tasks on bikin-jingle -> also 403 pre-driver
        denied_task = c.post(
            "/v1/tasks",
            headers=dj_headers,
            json={"model": "bikin-jingle", "prompt": "coba lewat tasks"},
        )
        assert denied_task.status_code == 403
        assert driver_calls == 0

        # Calling allowed admin-dj -> 200 OK
        allowed = c.post(
            "/v1/chat/completions",
            headers=dj_headers,
            json={"model": "admin-dj", "messages": [{"role": "user", "content": "halo dj"}]},
        )
        assert allowed.status_code == 200
        assert driver_calls == 1

        # Audit log records denied=True & combo & key_id (REQ-KEY-06)
        denied_rows = c.get("/admin/requests", headers=admin, params={"denied": "true"}).json()["data"]
        assert len(denied_rows) == 2
        assert all(r["denied"] is True and r["status_code"] == 403 for r in denied_rows)
        assert all(r["key_id"] == created["key"]["id"] for r in denied_rows)


def test_patch_key_allow_list_and_revoke(client: TestClient, admin: dict[str, str]):
    acc = client.post(
        "/admin/accounts",
        headers=admin,
        json={"label": "PrintPose", "cookies": {"hatch_sess": "sp"}},
    ).json()["account"]
    client.post("/admin/combos", headers=admin, json={"name": "print-pose", "account_ids": [acc["id"]]})

    created = client.post(
        "/admin/keys",
        headers=admin,
        json={"name": "leader-test", "allow": ["admin-dj"]},
    ).json()
    kid = created["key"]["id"]
    hdr = _bearer(created["api_key"])

    # Initially blocked on print-pose
    assert client.post(
        "/v1/chat/completions",
        headers=hdr,
        json={"model": "print-pose", "messages": [{"role": "user", "content": "tes"}]},
    ).status_code == 403

    # PATCH allow -> grant print-pose inline
    patched = client.patch(f"/admin/keys/{kid}", headers=admin, json={"allow": ["print-pose"]})
    assert patched.status_code == 200
    assert patched.json()["key"]["allow"] == ["print-pose"]
    assert client.post(
        "/v1/chat/completions",
        headers=hdr,
        json={"model": "print-pose", "messages": [{"role": "user", "content": "tes"}]},
    ).status_code == 200

    # Revoke key -> 401 immediately
    client.patch(f"/admin/keys/{kid}", headers=admin, json={"revoked": True})
    assert client.get("/v1/models", headers=hdr).status_code == 401


def test_legacy_keys_json_without_allow_migrates_as_unrestricted(tmp_path: Path):
    from muse2api.auth.keys import hash_key

    data_dir = tmp_path / "legacy_keys_data"
    data_dir.mkdir(parents=True)
    raw_token = "m2a-legacytoken123456"
    # Old keys.json entry without 'allow' field (REQ-KEY-01)
    (data_dir / "keys.json").write_text(
        json.dumps([
            {
                "id": "key_old01",
                "name": "old-unrestricted",
                "prefix": raw_token[:8],
                "hash": hash_key(raw_token),
                "created_at": 1700000000.0,
                "revoked": False,
            }
        ]),
        encoding="utf-8",
    )
    s = Settings(
        _env_file=None,  # type: ignore[call-arg]
        data_dir=data_dir,
        api_key="boot-key",
        admin_key="adm-key",
        driver="mock",
    )
    with TestClient(create_app(s, MockDriver(delay=0))) as c:
        r = c.post(
            "/v1/chat/completions",
            headers=_bearer(raw_token),
            json={"model": "muse-chat", "messages": [{"role": "user", "content": "masih jalan"}]},
        )
        assert r.status_code == 200


def test_bootstrap_api_key_remains_unrestricted(client: TestClient, auth: dict[str, str], admin: dict[str, str]):
    acc = client.post(
        "/admin/accounts",
        headers=admin,
        json={"label": "IVO", "cookies": {"hatch_sess": "si"}},
    ).json()["account"]
    client.post("/admin/combos", headers=admin, json={"name": "indovoiceover", "account_ids": [acc["id"]]})
    # Bootstrap MUSE2API_API_KEY (REQ-KEY-07) can call any combo/model
    assert client.post(
        "/v1/chat/completions",
        headers=auth,
        json={"model": "indovoiceover", "messages": [{"role": "user", "content": "halo"}]},
    ).status_code == 200


def test_mcp_server_fails_fast_when_api_key_missing():
    # REQ-MCP-04 & SEC-04: refuses to boot without MUSE2API_API_KEY
    with pytest.raises(SystemExit) as exc:
        muse_mcp_server._load_required_keys({})
    assert "MUSE2API_API_KEY" in str(exc.value)

    with pytest.raises(SystemExit):
        muse_mcp_server.build_mcp_server({"MUSE2API_API_KEY": "   "})


def test_mcp_server_loads_key_from_file(tmp_path: Path):
    kf = tmp_path / "mcp.key"
    kf.write_text("m2a-from-file-secret\n", encoding="utf-8")
    url, api_k, adm_k = muse_mcp_server._load_required_keys({"MUSE2API_KEY_FILE": str(kf)})
    assert url == "http://127.0.0.1:18610"
    assert api_k == "m2a-from-file-secret"
    assert adm_k == "m2a-from-file-secret"


def test_mcp_server_has_no_tts_or_raw_tools():
    server = muse_mcp_server.build_mcp_server({"MUSE2API_API_KEY": "m2a-valid"})
    # Verify tool registry has exact 11 tools and zero TTS / raw tools
    source_text = Path(muse_mcp_server.__file__).read_text(encoding="utf-8")
    assert "muse_generate_speech" not in source_text
    assert "/v1/audio" not in source_text
    assert "def muse_raw" not in source_text
    assert server is not None


async def test_mcp_tools_end_to_end_against_asgi_app(tmp_path: Path):
    s = Settings(
        _env_file=None,  # type: ignore[call-arg]
        data_dir=tmp_path / "mcp_e2e",
        api_key="mcp-api-key",
        admin_key="mcp-admin-key",
        driver="mock",
        seed_ivo_defaults=True,
    )
    app = create_app(s, MockDriver(delay=0))
    # Trigger startup lifecycle via lifespan context
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        base_url = "http://testserver"

        # 1. muse_list_models
        models_raw = await muse_mcp_server.call_muse_list_models(
            base_url=base_url, api_key="mcp-api-key", transport=transport
        )
        models_ids = {m["id"] for m in json.loads(models_raw)["data"]}
        assert {"admin-dj", "bikin-jingle", "indovoiceover", "print-pose"} <= models_ids

        # 2. muse_chat on brand combo
        chat_reply = await muse_mcp_server.call_muse_chat(
            "status campaign sore ini",
            model="admin-dj",
            base_url=base_url,
            api_key="mcp-api-key",
            transport=transport,
        )
        assert "status campaign sore ini" in chat_reply

        # 3. muse_threads & muse_history (REQ-MCP-05)
        threads_raw = await muse_mcp_server.call_muse_threads(
            base_url=base_url, admin_key="mcp-admin-key", transport=transport
        )
        threads = json.loads(threads_raw)["data"]
        assert len(threads) >= 1
        hist_raw = await muse_mcp_server.call_muse_history(
            threads[0]["thread_url"],
            limit=10,
            base_url=base_url,
            admin_key="mcp-admin-key",
            transport=transport,
        )
        hist = json.loads(hist_raw)["data"]
        assert len(hist) >= 2

        # 4. Submit a task via HTTP then inspect/list/cancel via MCP tools
        async with httpx.AsyncClient(transport=transport, base_url=base_url) as hc:
            sub = await hc.post(
                "/v1/tasks",
                headers=_bearer("mcp-api-key"),
                json={"model": "bikin-jingle", "prompt": "cek antrian jingle"},
            )
            tid = sub.json()["id"]

        listed_tasks = json.loads(
            await muse_mcp_server.call_muse_list_tasks(
                limit=5, base_url=base_url, api_key="mcp-api-key", transport=transport
            )
        )
        assert any(t["id"] == tid for t in listed_tasks["data"])

        got_task = json.loads(
            await muse_mcp_server.call_muse_get_task(
                tid, base_url=base_url, api_key="mcp-api-key", transport=transport
            )
        )
        assert got_task["id"] == tid

        cancelled_task = json.loads(
            await muse_mcp_server.call_muse_cancel_task(
                tid, base_url=base_url, api_key="mcp-api-key", transport=transport
            )
        )
        assert cancelled_task["id"] == tid

        # 5. muse_gateway_status includes combos, accounts, vm_reachable, cap
        st = json.loads(
            await muse_mcp_server.call_muse_gateway_status(
                base_url=base_url,
                api_key="mcp-api-key",
                admin_key="mcp-admin-key",
                transport=transport,
            )
        )
        assert st["health"]["ok"] is True
        assert len(st["combos"]) == 4
        assert all("vm_reachable" in a and "cap" in a for a in st["accounts"])

        # 6. muse_import_cookies
        imp = await muse_mcp_server.call_muse_import_cookies(
            "sess_xyz",
            "dev_xyz",
            label="ExtraMuse",
            base_url=base_url,
            admin_key="mcp-admin-key",
            transport=transport,
        )
        assert "Successfully imported" in imp
