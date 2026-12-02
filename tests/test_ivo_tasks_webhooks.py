"""Phase 2 tests: General Tasks API (/v1/tasks), HMAC Webhooks, SSRF Guard & Idempotency (REQ-WHK-01..07, REQ-IDM-01..04)."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

import httpx
from fastapi.testclient import TestClient

from muse2api.app import create_app
from muse2api.config import Settings
from muse2api.drivers.mock import MockDriver
from muse2api.services.tasks import TaskManager, TaskStatus, sign_webhook


def _wait_public_task(client: TestClient, headers: dict[str, str], task_id: str) -> dict[str, Any]:
    for _ in range(150):
        r = client.get(f"/v1/tasks/{task_id}", headers=headers)
        assert r.status_code == 200
        body = r.json()
        if body["status"] in ("succeeded", "failed", "cancelled"):
            return body
        time.sleep(0.01)
    raise AssertionError(f"task {task_id} did not settle in time")


def test_public_tasks_chat_image_video_lifecycle(client: TestClient, auth: dict[str, str], admin: dict[str, str]):
    # Seed a brand combo
    acc = client.post(
        "/admin/accounts",
        headers=admin,
        json={"label": "Admin DJ", "cookies": {"hatch_sess": "s1", "hatch_native_auth_device": "d1"}},
    ).json()["account"]
    client.post("/admin/combos", headers=admin, json={"name": "admin-dj", "account_ids": [acc["id"]]})

    # 1. Chat combo task -> 202 Accepted (Section 5.2.1)
    sub_chat = client.post(
        "/v1/tasks",
        headers=auth,
        json={"model": "admin-dj", "prompt": "buat ringkasan laporan harian"},
    )
    assert sub_chat.status_code == 202
    chat_task = _wait_public_task(client, auth, sub_chat.json()["id"])
    assert chat_task["status"] == "succeeded"
    assert "buat ringkasan laporan harian" in chat_task["text"]
    assert chat_task["thread_url"].startswith("https://muse.ai/thread/")

    # 2. Image task -> 202 Accepted
    sub_img = client.post(
        "/v1/tasks",
        headers=auth,
        json={"model": "muse-image", "prompt": "poster promo jingle", "size": "1:1"},
    )
    assert sub_img.status_code == 202
    img_task = _wait_public_task(client, auth, sub_img.json()["id"])
    assert img_task["status"] == "succeeded"
    assert img_task["url"].endswith(".png")
    assert len(img_task["media"]) == 1

    # 3. Video task -> 202 Accepted
    sub_vid = client.post(
        "/v1/tasks",
        headers=auth,
        json={"model": "muse-video", "prompt": "animasi logo voiceover", "duration": 5},
    )
    assert sub_vid.status_code == 202
    vid_task = _wait_public_task(client, auth, sub_vid.json()["id"])
    assert vid_task["status"] == "succeeded"
    assert vid_task["url"].endswith(".mp4")

    # 4. List tasks with limit
    listed = client.get("/v1/tasks", headers=auth, params={"limit": 2}).json()
    assert listed["object"] == "list"
    assert len(listed["data"]) == 2


def test_public_task_rejects_unknown_model_and_not_found(client: TestClient, auth: dict[str, str]):
    bad = client.post("/v1/tasks", headers=auth, json={"model": "model-tidak-ada", "prompt": "tes"})
    assert bad.status_code == 400
    assert client.get("/v1/tasks/task_missing", headers=auth).status_code == 404
    assert client.delete("/v1/tasks/task_missing", headers=auth).status_code == 404


def test_public_task_cancel_endpoint(tmp_path: Path, auth: dict[str, str]):
    s = Settings(
        _env_file=None,  # type: ignore[call-arg]
        data_dir=tmp_path / "cancel_data",
        api_key="test-key",
        admin_key="admin-key",
        driver="mock",
    )
    # Slow mock driver so task is still running when DELETE arrives
    app = create_app(s, MockDriver(delay=0.4))
    with TestClient(app) as c:
        sub = c.post("/v1/tasks", headers=auth, json={"model": "muse-video", "prompt": "slow video"})
        assert sub.status_code == 202
        tid = sub.json()["id"]
        cancelled = c.delete(f"/v1/tasks/{tid}", headers=auth)
        assert cancelled.status_code == 200
        assert cancelled.json()["status"] == "cancelled"


def test_task_polls_flagged_in_request_log(client: TestClient, auth: dict[str, str], admin: dict[str, str]):
    sub = client.post("/v1/tasks", headers=auth, json={"model": "muse-chat", "prompt": "halo"}).json()
    _wait_public_task(client, auth, sub["id"])
    non_polls = client.get("/admin/requests", headers=admin, params={"hide_polls": "true"}).json()["data"]
    assert [r["path"] for r in non_polls] == ["/v1/tasks"]


def test_ssrf_guard_blocks_metadata_and_loopback_webhooks(client: TestClient, auth: dict[str, str]):
    for blocked in (
        "http://169.254.169.254/latest/meta-data/",
        "http://127.0.0.1:18610/admin/status",
        "http://localhost:3000/hook",
        "http://10.0.0.5/internal",
        "ftp://8.8.8.8/hook",
    ):
        r = client.post(
            "/v1/tasks",
            headers=auth,
            json={"model": "muse-chat", "prompt": "tes ssrf", "webhook_url": blocked},
        )
        assert r.status_code == 400, blocked
        assert r.json()["error"]["code"] == "ssrf_blocked"


def test_ssrf_allow_private_override_in_dev_mode(tmp_path: Path, auth: dict[str, str]):
    s = Settings(
        _env_file=None,  # type: ignore[call-arg]
        data_dir=tmp_path / "priv_wh",
        api_key="test-key",
        admin_key="admin-key",
        driver="mock",
        webhook_allow_private=True,
    )
    app = create_app(s, MockDriver(delay=0))
    with TestClient(app) as c:
        r = c.post(
            "/v1/tasks",
            headers=auth,
            json={
                "model": "muse-chat",
                "prompt": "dev hook",
                "webhook_url": "http://127.0.0.1:59999/dev-hook",
            },
        )
        assert r.status_code == 202


async def test_webhook_hmac_signature_and_secret_redaction(tmp_path: Path):
    received: list[tuple[bytes, dict[str, str]]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        received.append((request.content, dict(request.headers)))
        return httpx.Response(200, json={"ok": True})

    tm = TaskManager(
        tmp_path / "tasks.json",
        webhook_allow_private=True,
        retry_delays=(0.0, 0.01, 0.02),
        http_transport=httpx.MockTransport(handler),
    )

    async def runner(progress):
        progress(50)
        return {"text": "halo dari muse", "thread_url": "https://muse.ai/t/mock-1", "media": []}

    secret = "whsec_super_rahasia_123"
    task = tm.submit(
        "chat",
        {"model": "admin-dj", "prompt": "halo"},
        runner,
        model="admin-dj",
        webhook_url="https://hooks.example.org/ivo",
        webhook_secret=secret,
    )
    # SEC-03: webhook_secret NEVER exposed in public_view()
    view_initial = task.public_view()
    assert "webhook_secret" not in view_initial
    assert secret not in json.dumps(view_initial)

    await tm.wait_all()
    await tm.shutdown()
    assert task.status == TaskStatus.SUCCEEDED
    assert task.webhook_status == "delivered"
    assert len(received) == 1

    raw_body, headers = received[0]
    assert headers["x-muse-event"] == "task.succeeded"
    assert headers["x-muse-signature"] == sign_webhook(raw_body, secret)
    parsed = json.loads(raw_body.decode("utf-8"))
    assert parsed["event"] == "task.succeeded"
    assert parsed["task"]["id"] == task.id
    assert secret not in raw_body.decode("utf-8")


async def test_webhook_retries_twice_and_never_fails_completed_task(tmp_path: Path):
    attempts = 0

    async def failing_handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(503, text="service unavailable")

    tm = TaskManager(
        tmp_path / "tasks.json",
        webhook_allow_private=True,
        retry_delays=(0.0, 0.01, 0.01),
        http_transport=httpx.MockTransport(failing_handler),
    )

    async def runner(_progress):
        return {"text": "tetap sukses", "media": []}

    task = tm.submit(
        "chat",
        {"model": "admin-dj", "prompt": "uji retry"},
        runner,
        model="admin-dj",
        webhook_url="https://hooks.example.org/down",
    )
    await tm.wait_all()
    await tm.shutdown()

    # REQ-WHK-04 & REQ-WHK-07: 1 initial + 2 retries = 3 attempts; task stays SUCCEEDED!
    assert attempts == 3
    assert task.status == TaskStatus.SUCCEEDED
    assert task.webhook_status == "failed"
    assert task.webhook_attempts == 3


async def test_webhook_fires_on_cancel_and_restart_interrupted_task(tmp_path: Path):
    events: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        events.append(payload["event"])
        return httpx.Response(200, json={"ok": True})

    transport = httpx.MockTransport(handler)
    tasks_path = tmp_path / "tasks.json"
    tm = TaskManager(
        tasks_path,
        webhook_allow_private=True,
        retry_delays=(0.0,),
        http_transport=transport,
    )

    async def slow_runner(_progress):
        await asyncio.sleep(5.0)
        return {"text": "late"}

    t_cancel = tm.submit(
        "chat",
        {"model": "admin-dj", "prompt": "batalkan"},
        slow_runner,
        webhook_url="https://hooks.example.org/cancel",
    )
    await asyncio.sleep(0.02)
    await tm.cancel(t_cancel.id)
    await tm.flush_webhooks()
    await tm.shutdown()
    assert "task.cancelled" in events

    # Simulate an interrupted RUNNING task on disk before restart (NFR-REL-02)
    interrupted_raw = [
        {
            "id": "task_interrupted01",
            "kind": "video",
            "model": "muse-video",
            "status": "running",
            "progress": 40,
            "created_at": time.time() - 10,
            "updated_at": time.time() - 5,
            "request": {"prompt": "crash test"},
            "webhook_url": "https://hooks.example.org/restart",
            "webhook_dispatched": False,
        }
    ]
    tasks_path.write_text(json.dumps(interrupted_raw), encoding="utf-8")
    tm2 = TaskManager(
        tasks_path,
        webhook_allow_private=True,
        retry_delays=(0.0,),
        http_transport=transport,
    )
    await tm2.load()
    await tm2.flush_webhooks()
    await tm2.shutdown()
    loaded = tm2.get("task_interrupted01")
    assert loaded is not None and loaded.status == TaskStatus.FAILED
    assert "task.failed" in events


def test_idempotency_deduplicates_same_request_without_reexecuting_driver(
    settings: Settings, auth: dict[str, str]
):
    calls = 0

    class CountingDriver(MockDriver):
        async def chat_stream(self, account, req):
            nonlocal calls
            calls += 1
            async for d in super().chat_stream(account, req):
                yield d

    app = create_app(settings, CountingDriver(delay=0))
    with TestClient(app) as c:
        payload = {
            "model": "muse-chat",
            "prompt": "buat caption promo",
            "idempotency_key": "idem-promo-001",
        }
        first = c.post("/v1/tasks", headers=auth, json=payload)
        assert first.status_code == 202
        t1 = _wait_public_task(c, auth, first.json()["id"])

        # Exact same key + body -> returns existing task (200) and does NOT call driver again
        second = c.post("/v1/tasks", headers=auth, json=payload)
        assert second.status_code == 200
        assert second.json()["id"] == t1["id"]
        assert calls == 1


def test_idempotency_conflict_409_on_different_payload_and_scoped_per_api_key(
    client: TestClient, auth: dict[str, str], admin: dict[str, str]
):
    other_key = client.post("/admin/keys", headers=admin, json={"name": "coo-key"}).json()["api_key"]
    other_headers = {"Authorization": f"Bearer {other_key}"}

    r1 = client.post(
        "/v1/tasks",
        headers=auth,
        json={"model": "muse-chat", "prompt": "prompt A", "idempotency_key": "shared-idem-key"},
    )
    assert r1.status_code == 202

    # Same API key + same idempotency_key + DIFFERENT prompt -> 409 Conflict (REQ-IDM-02)
    conflict = client.post(
        "/v1/tasks",
        headers=auth,
        json={"model": "muse-chat", "prompt": "prompt BERBEDA", "idempotency_key": "shared-idem-key"},
    )
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "idempotency_conflict"

    # Different API key + same idempotency_key -> allowed & creates a separate task (REQ-IDM-03)
    r2 = client.post(
        "/v1/tasks",
        headers=other_headers,
        json={"model": "muse-chat", "prompt": "prompt BERBEDA", "idempotency_key": "shared-idem-key"},
    )
    assert r2.status_code == 202
    assert r2.json()["id"] != r1.json()["id"]


def test_idempotency_persists_across_gateway_restart(tmp_path: Path, auth: dict[str, str]):
    s = Settings(
        _env_file=None,  # type: ignore[call-arg]
        data_dir=tmp_path / "persist_idem",
        api_key="test-key",
        admin_key="admin-key",
        driver="mock",
    )
    payload = {"model": "muse-chat", "prompt": "tahan restart", "idempotency_key": "idem-restart-1"}

    with TestClient(create_app(s, MockDriver(delay=0))) as c1:
        r1 = c1.post("/v1/tasks", headers=auth, json=payload)
        assert r1.status_code == 202
        orig_id = r1.json()["id"]
        _wait_public_task(c1, auth, orig_id)

    # Restart with same data_dir -> idempotency map restored from tasks.json (REQ-IDM-03)
    with TestClient(create_app(s, MockDriver(delay=0))) as c2:
        r2 = c2.post("/v1/tasks", headers=auth, json=payload)
        assert r2.status_code == 200
        assert r2.json()["id"] == orig_id


def test_video_endpoint_also_accepts_webhook_and_idempotency(client: TestClient, auth: dict[str, str]):
    r1 = client.post(
        "/v1/videos",
        headers=auth,
        json={"prompt": "gelombang suara", "duration": 5, "idempotency_key": "vid-idem-1"},
    )
    assert r1.status_code == 200
    r2 = client.post(
        "/v1/videos",
        headers=auth,
        json={"prompt": "gelombang suara", "duration": 5, "idempotency_key": "vid-idem-1"},
    )
    assert r2.status_code == 200
    assert r2.json()["id"] == r1.json()["id"]
