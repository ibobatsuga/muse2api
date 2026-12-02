"""Adaptive per-account lane (tab) concurrency tuner with RAM safety guards (Phase 3).

Ported from ``muse-gateway/src/lib/museDriver.ts::LaneTuner`` onto Python/Linux:
* Starts each account at 2 lanes (min 1, max ``MUSE2API_LANES_MAX`` default 4).
* Grows +1 after 2 consecutive clean runs when work queued in the last 5 minutes
  AND free RAM > 350 MiB (1 tab) + 300 MiB reserve (650 MiB).
* Shrinks -1 (min 1) on ``infra`` / ``quota`` / ``transient`` errors; ``auth``
  errors never alter the lane cap.
* Emergency RAM guard (REQ-LAN-07): when free RAM < 600 MiB, no new lanes may be
  created on any account (requests wait in queue rather than OOMing the 8 GB VM).
"""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from ..errors import (
    UpstreamAuthError,
    UpstreamError,
    UpstreamQuotaError,
    UpstreamRefused,
    UpstreamTimeout,
)

log = logging.getLogger(__name__)

LanesMode = Literal["auto", "manual"]


def read_free_ram_bytes() -> int:
    """Return available system memory in bytes on Linux (/proc/meminfo), with POSIX fallback."""
    meminfo = Path("/proc/meminfo")
    if meminfo.is_file():
        try:
            text = meminfo.read_text(encoding="utf-8")
            avail_kb: int | None = None
            free_kb = 0
            buffers_kb = 0
            cached_kb = 0
            for line in text.splitlines():
                parts = line.split()
                if len(parts) < 2:
                    continue
                key = parts[0].rstrip(":")
                val = int(parts[1])
                if key == "MemAvailable":
                    avail_kb = val
                    break
                if key == "MemFree":
                    free_kb = val
                elif key == "Buffers":
                    buffers_kb = val
                elif key == "Cached":
                    cached_kb = val
            if avail_kb is not None:
                return avail_kb * 1024
            if free_kb or cached_kb:
                return (free_kb + buffers_kb + cached_kb) * 1024
        except OSError:
            pass
    try:
        page_size = os.sysconf("SC_PAGE_SIZE")
        avail_pages = os.sysconf("SC_AVPHYS_PAGES")
        if page_size > 0 and avail_pages > 0:
            return int(page_size * avail_pages)
    except (AttributeError, ValueError, OSError):
        pass
    # Safe fallback on non-Linux dev hosts (e.g. macOS) without /proc/meminfo
    return 4 * 1024 * 1024 * 1024


class LaneTuner:
    START: int = 2
    MIN: int = 1
    MAX: int = 4
    GROW_AFTER: int = 2
    DEMAND_WINDOW_MS: int = 5 * 60 * 1000
    TAB_BYTES: int = 350 * 1024 * 1024
    RESERVE_BYTES: int = 300 * 1024 * 1024
    EMERGENCY_MIN_FREE_BYTES: int = 600 * 1024 * 1024

    def __init__(
        self,
        *,
        mode: LanesMode = "auto",
        manual_lanes: int = 2,
        max_lanes: int = 4,
        freemem_fn: Callable[[], int] = read_free_ram_bytes,
        clock_fn: Callable[[], float] = time.time,
    ) -> None:
        self.mode: LanesMode = mode
        self.manual_lanes: int = max(1, min(6, manual_lanes))
        self.max_lanes: int = max(self.MIN, min(6, max_lanes))
        self._freemem = freemem_fn
        self._clock = clock_fn
        self._caps: dict[str, int] = {}
        self._streaks: dict[str, int] = {}
        self._queued_at: dict[str, float] = {}

    def free_ram_bytes(self) -> int:
        return max(0, int(self._freemem()))

    def is_emergency_low_ram(self) -> bool:
        """True when free RAM < 600 MiB (REQ-LAN-07): block opening any new lanes."""
        return self.free_ram_bytes() < self.EMERGENCY_MIN_FREE_BYTES

    def has_room_for_new_tab(self) -> bool:
        """True when free RAM > 350 MiB + 300 MiB (REQ-LAN-02)."""
        return self.free_ram_bytes() > (self.TAB_BYTES + self.RESERVE_BYTES)

    def cap(self, account_id: str) -> int:
        if self.mode == "manual":
            return self.manual_lanes
        default_start = min(self.START, self.max_lanes)
        current = self._caps.get(account_id, default_start)
        return max(self.MIN, min(self.max_lanes, current))

    def note_queued(self, account_id: str) -> None:
        """Record that at least one request had to wait for a lane on ``account_id``."""
        self._queued_at[account_id] = self._clock()

    def had_recent_demand(self, account_id: str) -> bool:
        last_q = self._queued_at.get(account_id)
        if last_q is None:
            return False
        elapsed_ms = (self._clock() - last_q) * 1000.0
        return elapsed_ms < self.DEMAND_WINDOW_MS

    @staticmethod
    def classify_error(error: BaseException | None) -> str | None:
        """Map an exception to ``None`` (clean) or ``auth`` / ``quota`` / ``transient`` / ``infra``."""
        if error is None:
            return None
        if isinstance(error, UpstreamAuthError):
            return "auth"
        if isinstance(error, UpstreamQuotaError):
            return "quota"
        if isinstance(error, UpstreamTimeout):
            return "transient"
        if isinstance(error, UpstreamRefused):
            return None
        if isinstance(error, UpstreamError):
            return "infra"
        return "infra"

    def note_outcome(self, account_id: str, kind: str | None) -> int:
        """Update adaptive cap based on outcome ``kind`` (None = clean success)."""
        if self.mode == "manual":
            return self.manual_lanes

        current = self.cap(account_id)
        if kind is None:
            streak = self._streaks.get(account_id, 0) + 1
            if (
                streak >= self.GROW_AFTER
                and self.had_recent_demand(account_id)
                and current < self.max_lanes
                and self.has_room_for_new_tab()
            ):
                new_cap = current + 1
                self._caps[account_id] = new_cap
                self._streaks[account_id] = 0
                log.info(
                    "LaneTuner %s: %d -> %d lanes (clean run, work queueing)",
                    account_id,
                    current,
                    new_cap,
                )
                return new_cap
            self._streaks[account_id] = streak
            return current

        # Auth failure means expired cookies, not excessive parallelism (REQ-LAN-03).
        if kind == "auth":
            return current

        if kind in ("infra", "quota", "transient"):
            self._streaks[account_id] = 0
            if current > self.MIN:
                new_cap = current - 1
                self._caps[account_id] = new_cap
                if new_cap == 1:
                    log.info(
                        "LaneTuner %s: %d -> 1 lane (%s error; warm thread benefit reduced)",
                        account_id,
                        current,
                        kind,
                    )
                else:
                    log.info(
                        "LaneTuner %s: %d -> %d lanes (%s error)",
                        account_id,
                        current,
                        new_cap,
                        kind,
                    )
                return new_cap
        return current

    def snapshot(
        self,
        account_id: str,
        *,
        busy: int = 0,
        queued: int = 0,
        creating: int = 0,
        warm_threads: int = 0,
    ) -> dict[str, Any]:
        """Observability view exposed on /admin/accounts and Dashboard (REQ-LAN-06)."""
        current_cap = self.cap(account_id)
        free_mb = round(self.free_ram_bytes() / (1024 * 1024), 1)
        return {
            "cap": current_cap,
            "auto": self.mode == "auto",
            "mode": self.mode,
            "busy": busy,
            "queued": queued,
            "creating": creating,
            "warm_reduced": current_cap == 1 and warm_threads > 0,
            "emergency_low_ram": self.is_emergency_low_ram(),
            "free_ram_mb": free_mb,
        }
