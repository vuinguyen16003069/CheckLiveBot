from __future__ import annotations

import asyncio
import contextlib
import importlib
import logging
import sys
import time
from typing import Any

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.fsm.storage.base import DefaultKeyBuilder
from aiogram.fsm.storage.redis import RedisStorage
from aiogram.types import BotCommand

from src.core.checker import CurlCffiFacebookChecker
from src.core.config import Settings
from src.core.middleware import ThrottlingMiddleware
from src.core.redis import RedisLock, create_redis_client
from src.modules.bulk.handlers import create_bulk_router
from src.modules.bulk.service import BulkCheckService
from src.modules.watch.handlers import TelegramWatchNotifier, create_watch_router
from src.modules.watch.service import (
    RedisWatchRepository,
    WatcherScanService,
    WatchService,
    WatchTtlPolicy,
)

logger = logging.getLogger(__name__)


def install_uvloop_if_available() -> None:
    if sys.platform != "win32":
        with contextlib.suppress(ImportError):
            importlib.import_module("uvloop").install()


async def run_watcher_loop(
    scanner: WatcherScanService,
    interval_seconds: int,
    stop_event: asyncio.Event,
) -> None:
    """Dedicated low-latency watcher loop polling DIE watches."""
    delay = max(3, interval_seconds)
    logger.info("watcher_loop_started interval_seconds=%s", delay)
    while not stop_event.is_set():
        started = time.monotonic()
        try:
            await asyncio.wait_for(scanner.scan_once(), timeout=max(60.0, delay * 4))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("watcher_scan_error error=%s", exc)
        remaining = max(1.0, delay - (time.monotonic() - started))
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop_event.wait(), timeout=remaining)
    logger.info("watcher_loop_stopped")


async def run_bot(settings: Settings) -> None:
    if not settings.bot_token:
        raise RuntimeError("BOT_TOKEN is required. Copy .env.example to .env and set BOT_TOKEN.")

    redis = create_redis_client(settings.redis_url, ssl_verify=settings.redis_ssl_verify)
    try:
        await asyncio.wait_for(redis.ping(), timeout=10.0)
    except Exception:
        await redis.aclose()
        raise
    logger.info("redis_connected")

    checker = CurlCffiFacebookChecker(
        timeout_seconds=settings.http_timeout_seconds,
        max_retries=settings.max_retries,
        proxies=settings.proxy_urls,
        verify_delay_seconds=settings.verify_delay_seconds,
        max_clients=settings.concurrency,
    )
    lock = RedisLock(redis, prefix=settings.redis_key_prefix)
    ttl_policy = WatchTtlPolicy(
        die_days=settings.ttl_die_days,
        live_days=settings.ttl_live_days,
        done_days=settings.ttl_done_days,
        cancelled_days=settings.ttl_cancelled_days,
        pref_days=settings.ttl_pref_days,
        seq_days=settings.ttl_seq_days,
    )
    repo = RedisWatchRepository(
        redis,
        prefix=settings.redis_key_prefix,
        ttl_policy=ttl_policy,
    )
    bot = Bot(
        token=settings.bot_token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    watch_service = WatchService(
        repo=repo,
        checker=checker,
        lock=lock,
        max_active_per_chat=settings.max_active_watches_per_chat,
        concurrency=settings.concurrency,
        notify_lock_ttl_seconds=settings.notify_lock_ttl_seconds,
    )
    bulk_service = BulkCheckService(
        checker=checker,
        concurrency=settings.concurrency,
        max_bulk_uids=settings.max_bulk_uids,
        progress_interval_seconds=settings.progress_update_interval_seconds,
    )
    scanner = WatcherScanService(
        repo=repo,
        checker=checker,
        lock=lock,
        notifier=TelegramWatchNotifier(bot, checker=checker),
        concurrency=settings.concurrency,
        notify_lock_ttl_seconds=settings.notify_lock_ttl_seconds,
    )

    dp = Dispatcher(
        storage=RedisStorage(
            redis=redis,
            key_builder=DefaultKeyBuilder(prefix=f"{settings.redis_key_prefix}:fsm"),
            state_ttl=3600,
            data_ttl=3600,
        )
    )
    throttle = ThrottlingMiddleware(limit_per_minute=settings.user_rate_limit_per_minute)
    dp.message.middleware(throttle)
    dp.callback_query.middleware(throttle)
    dp.include_router(
        create_watch_router(watch_service, poll_interval_seconds=settings.poll_interval_seconds)
    )
    dp.include_router(create_bulk_router(bulk_service))

    with contextlib.suppress(Exception):
        await bot.set_my_commands(
            [
                BotCommand(command="start", description="Mở bảng điều khiển & bàn phím nhanh"),
                BotCommand(command="check", description="Kiểm tra nhanh 1 UID hoặc link FB"),
                BotCommand(command="add", description="Lên kèo theo dõi (DIE ↔ LIVE đến khi Done)"),
                BotCommand(command="list", description="Danh sách kèo (chạm UID xem chi tiết)"),
                BotCommand(command="stats", description="Thống kê số lượng kèo"),
                BotCommand(command="help", description="Hướng dẫn sử dụng"),
            ]
        )

    watcher_stop = asyncio.Event()
    watcher_task: asyncio.Task[Any] = asyncio.create_task(
        run_watcher_loop(
            scanner,
            settings.poll_interval_seconds,
            watcher_stop,
        ),
        name="watcher-loop",
    )

    try:
        await bot.delete_webhook(drop_pending_updates=False)
        logger.info("polling_started")
        await dp.start_polling(bot)
    finally:
        watcher_stop.set()
        try:
            await asyncio.wait_for(watcher_task, timeout=5.0)
        except (TimeoutError, asyncio.CancelledError):
            watcher_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await watcher_task
        await bulk_service.close()
        await checker.close()
        await bot.session.close()
        await redis.aclose()
        logger.info("bot_shutdown_complete")
