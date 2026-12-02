"""Service container wired once at startup and stored on ``app.state.services``."""

from __future__ import annotations

from dataclasses import dataclass

from ..accounts.combos import ComboStore
from ..accounts.lanes import LaneTuner
from ..accounts.pool import AccountPool
from ..accounts.store import JsonAccountStore
from ..auth.keys import KeyStore
from ..config import Settings
from ..core.matting import Matting
from ..core.media import MediaStore
from ..drivers.base import MuseDriver
from ..drivers.registry import create_driver
from .gateway import Gateway
from .request_log import RequestLog, current_record
from .tasks import Task, TaskManager


@dataclass
class Services:
    settings: Settings
    driver: MuseDriver
    pool: AccountPool
    combos: ComboStore
    lanes: LaneTuner
    gateway: Gateway
    tasks: TaskManager
    media: MediaStore
    matting: Matting
    keys: KeyStore
    requests: RequestLog

    @classmethod
    def build(cls, settings: Settings, driver: MuseDriver | None = None) -> Services:
        settings.ensure_dirs()
        driver = driver or create_driver(settings)
        lanes = LaneTuner(
            mode=settings.lanes_mode,
            manual_lanes=settings.lanes_per_account,
            max_lanes=settings.lanes_max,
        )
        if hasattr(driver, "lane_tuner"):
            driver.lane_tuner = lanes

        pool = AccountPool(
            JsonAccountStore(settings.accounts_file),
            strategy=settings.pool_strategy,
            max_concurrency=settings.account_max_concurrency,
            cooldown=settings.account_cooldown,
            acquire_timeout=settings.pool_acquire_timeout,
            lane_tuner=lanes,
        )
        combos = ComboStore(settings.combos_file)
        requests = RequestLog(settings.requests_db)

        async def record_outcome(task: Task) -> None:
            record = current_record.get()
            acc_id = task.account_id or (record.get("account_id") if record else None)
            await requests.finish_task(
                task.id,
                task.status.value,
                task.updated_at,
                (task.error or {}).get("message"),
                acc_id,
            )

        return cls(
            settings=settings,
            driver=driver,
            pool=pool,
            combos=combos,
            lanes=lanes,
            gateway=Gateway(
                pool,
                driver,
                max_failover=settings.max_failover,
                combos=combos,
                request_log=requests,
            ),
            tasks=TaskManager(
                settings.tasks_file,
                on_finish=record_outcome,
                webhook_allow_private=settings.webhook_allow_private,
            ),
            media=MediaStore(settings.media_dir),
            matting=Matting(settings.matting_model),
            keys=KeyStore(settings.keys_file),
            requests=requests,
        )
