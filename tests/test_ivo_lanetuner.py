"""Phase 3 tests: Adaptive LaneTuner, RAM safety guards (< 600 MiB), and live observability (REQ-LAN-01..08)."""

from __future__ import annotations

import asyncio
import logging

import pytest
from fastapi.testclient import TestClient

from muse2api.accounts.lanes import LaneTuner
from muse2api.accounts.model import Account
from muse2api.accounts.pool import AccountPool
from muse2api.accounts.store import JsonAccountStore
from muse2api.app import create_app
from muse2api.config import Settings
from muse2api.drivers.mock import MockDriver
from muse2api.errors import (
    UpstreamAuthError,
    UpstreamError,
    UpstreamQuotaError,
    UpstreamRefused,
    UpstreamTimeout,
)

MB = 1024 * 1024


def test_lanetuner_starts_at_two_and_respects_max():
    tuner = LaneTuner(freemem_fn=lambda: 2048 * MB)
    assert tuner.cap("acc_1") == 2

    capped = LaneTuner(max_lanes=1, freemem_fn=lambda: 2048 * MB)
    assert capped.cap("acc_1") == 1


def test_lanetuner_grows_two_to_three_to_four_after_two_clean_runs_with_demand():
    now = 1000.0
    tuner = LaneTuner(max_lanes=4, freemem_fn=lambda: 2048 * MB, clock_fn=lambda: now)
    tuner.note_queued("acc_1")

    # 1st clean run: streak=1 -> stays at 2
    assert tuner.note_outcome("acc_1", None) == 2
    # 2nd clean run: streak=2 + recent demand + RAM ok -> grows to 3 (REQ-LAN-02)
    assert tuner.note_outcome("acc_1", None) == 3
    # Streak reset -> needs 2 more clean runs to reach 4
    assert tuner.note_outcome("acc_1", None) == 3
    assert tuner.note_outcome("acc_1", None) == 4
    # Never exceeds max_lanes=4
    assert tuner.note_outcome("acc_1", None) == 4
    assert tuner.note_outcome("acc_1", None) == 4


def test_lanetuner_does_not_grow_without_recent_demand():
    now = 1000.0
    tuner = LaneTuner(freemem_fn=lambda: 2048 * MB, clock_fn=lambda: now)
    # No note_queued -> never grows
    for _ in range(5):
        assert tuner.note_outcome("acc_1", None) == 2

    # Queued > 5 minutes ago -> expired demand window, does not grow
    tuner.note_queued("acc_1")
    now += 301.0  # > 300s (5m)
    assert tuner.note_outcome("acc_1", None) == 2
    assert tuner.note_outcome("acc_1", None) == 2


def test_lanetuner_does_not_grow_when_free_ram_below_650mb():
    # Needs > 350 MB + 300 MB = 650 MB to grow (REQ-LAN-02)
    tuner = LaneTuner(freemem_fn=lambda: 640 * MB)
    tuner.note_queued("acc_1")
    assert tuner.note_outcome("acc_1", None) == 2
    assert tuner.note_outcome("acc_1", None) == 2


def test_lanetuner_shrinks_on_quota_infra_transient_and_logs_warm_warning(caplog: pytest.LogCaptureFixture):
    tuner = LaneTuner(freemem_fn=lambda: 2048 * MB)
    tuner.note_queued("acc_1")
    tuner.note_outcome("acc_1", None)
    assert tuner.note_outcome("acc_1", None) == 3

    # Shrink 3 -> 2 on transient
    assert tuner.note_outcome("acc_1", "transient") == 2

    # Shrink 2 -> 1 on quota and verify warm-thread log message (REQ-LAN-03, REQ-LAN-05)
    with caplog.at_level(logging.INFO):
        assert tuner.note_outcome("acc_1", "quota") == 1
    assert any("warm thread benefit reduced" in rec.message for rec in caplog.records)

    # Never drops below MIN=1 on further infra errors
    assert tuner.note_outcome("acc_1", "infra") == 1


def test_lanetuner_auth_error_never_shrinks_cap():
    tuner = LaneTuner(freemem_fn=lambda: 2048 * MB)
    tuner.note_queued("acc_1")
    tuner.note_outcome("acc_1", None)
    assert tuner.note_outcome("acc_1", None) == 3

    # REQ-LAN-03: auth failure means expired cookies, NOT excessive parallelism
    assert tuner.note_outcome("acc_1", "auth") == 3
    snap = tuner.snapshot("acc_1", warm_threads=1)
    assert snap["cap"] == 3 and snap["warm_reduced"] is False


def test_lanetuner_classify_errors():
    assert LaneTuner.classify_error(None) is None
    assert LaneTuner.classify_error(UpstreamRefused("policy")) is None
    assert LaneTuner.classify_error(UpstreamAuthError("expired")) == "auth"
    assert LaneTuner.classify_error(UpstreamQuotaError("limit")) == "quota"
    assert LaneTuner.classify_error(UpstreamTimeout("slow")) == "transient"
    assert LaneTuner.classify_error(UpstreamError("502")) == "infra"


def test_lanetuner_manual_mode_pins_cap():
    tuner = LaneTuner(mode="manual", manual_lanes=3, freemem_fn=lambda: 200 * MB)
    assert tuner.cap("acc_1") == 3
    assert tuner.note_outcome("acc_1", "quota") == 3
    snap = tuner.snapshot("acc_1")
    assert snap["auto"] is False and snap["cap"] == 3


def test_lanetuner_emergency_ram_guard_flag():
    free = 580 * MB
    tuner = LaneTuner(freemem_fn=lambda: free)
    assert tuner.is_emergency_low_ram() is True
    free = 605 * MB
    assert tuner.is_emergency_low_ram() is False


async def test_pool_emergency_ram_guard_queues_second_lane_when_below_600mb(tmp_path):
    free_ram = 550 * MB  # < 600 MiB emergency threshold (REQ-LAN-07)
    tuner = LaneTuner(freemem_fn=lambda: free_ram)
    pool = AccountPool(
        JsonAccountStore(tmp_path / "accounts.json"),
        max_concurrency=4,
        acquire_timeout=5.0,
        lane_tuner=tuner,
    )
    acc = Account(id="acc_dj", label="Admin DJ", cookies={"hatch_sess": "s"})
    await pool.upsert(acc)

    # Case A: 0 open tabs + RAM < 600 MB -> refuses to open a new lane and queues until RAM recovers
    blocked_acq = asyncio.create_task(pool.acquire(open_lanes_fn=lambda _: 0))
    await asyncio.sleep(0.04)
    assert blocked_acq.done() is False
    assert pool.queued_of("acc_dj") == 1
    free_ram = 700 * MB  # RAM recovers -> unblocks!
    got0 = await asyncio.wait_for(blocked_acq, timeout=1.0)
    await pool.release(got0)

    # Case B: 1 existing open tab + RAM drops < 600 MB -> 1st reuses tab, 2nd queues instead of opening tab #2
    free_ram = 550 * MB
    first_acc = await pool.acquire(open_lanes_fn=lambda _: 1)
    assert pool.inflight_of("acc_dj") == 1

    second_started = asyncio.Event()
    second_acquired = asyncio.Event()

    async def second_worker():
        second_started.set()
        a2 = await pool.acquire(open_lanes_fn=lambda _: 1)
        second_acquired.set()
        await pool.release(a2)

    worker = asyncio.create_task(second_worker())
    await second_started.wait()
    await asyncio.sleep(0.03)
    assert second_acquired.is_set() is False
    assert pool.queued_of("acc_dj") == 1

    # Releasing first account lets the queued request reuse the existing tab cleanly
    await pool.release(first_acc)
    await asyncio.wait_for(worker, timeout=1.0)
    assert second_acquired.is_set() is True


async def test_three_parallel_requests_expose_busy_and_queued_metrics(tmp_path):
    s = Settings(
        _env_file=None,  # type: ignore[call-arg]
        data_dir=tmp_path / "par_data",
        api_key="test-key",
        admin_key="admin-key",
        driver="mock",
    )
    # MockDriver with 120ms delay so 3 parallel requests overlap against cap=2
    app = create_app(s, MockDriver(delay=0.12))
    auth = {"Authorization": "Bearer test-key"}
    admin = {"Authorization": "Bearer admin-key"}

    with TestClient(app) as c:
        acc = c.post(
            "/admin/accounts",
            headers=admin,
            json={"label": "Admin DJ", "cookies": {"hatch_sess": "s1", "hatch_native_auth_device": "d1"}},
        ).json()["account"]
        assert acc["cap"] == 2 and acc["auto"] is True

        # Fire 3 background tasks simultaneously on the single cap=2 account
        tids = [
            c.post("/v1/tasks", headers=auth, json={"model": "muse-chat", "prompt": f"p-{i}"}).json()["id"]
            for i in range(3)
        ]
        await asyncio.sleep(0.03)
        live_acc = c.get("/admin/accounts", headers=admin).json()["data"][0]
        # REQ-LAN-06: cap=2 so 2 are busy and 1 is queued!
        assert live_acc["cap"] == 2
        assert live_acc["busy"] >= 1
        assert live_acc["busy"] + live_acc["queued"] >= 2

        # Wait for all 3 to complete -> clean streak >= 2 + queued demand grows cap 2 -> 3!
        for _ in range(100):
            statuses = [c.get(f"/v1/tasks/{tid}", headers=auth).json()["status"] for tid in tids]
            if all(st == "succeeded" for st in statuses):
                break
            await asyncio.sleep(0.02)

        after_acc = c.get("/admin/accounts", headers=admin).json()["data"][0]
        assert after_acc["cap"] >= 3


def test_admin_status_exposes_lane_summary(client: TestClient, admin: dict[str, str]):
    st = client.get("/admin/status", headers=admin).json()
    assert st["lanes"]["mode"] == "auto"
    assert st["lanes"]["max_lanes"] == 4
    assert isinstance(st["lanes"]["free_ram_mb"], float)
    assert isinstance(st["lanes"]["emergency_low_ram"], bool)
