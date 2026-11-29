from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import fakeredis.aioredis
import pytest
from aiogram.types import CallbackQuery, Message

from src.core.checker import (
    CurlCffiFacebookChecker,
    ProxyPool,
    parse_graph_picture_payload,
    parse_public_profile_html,
)
from src.core.config import Settings, setup_logging
from src.core.middleware import ThrottlingMiddleware
from src.core.ports import CheckOutcome
from src.core.redis import RedisLock, create_redis_client, normalize_redis_url
from src.core.runtime import run_watcher_loop


class _FakeSession:
    def __init__(self, responses: list[Any]) -> None:
        self._responses = list(responses)
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.closed = False

    async def get(self, url: str, **kwargs: Any) -> Any:
        self.calls.append((url, kwargs))
        nxt = self._responses.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt

    async def close(self) -> None:
        self.closed = True


def _resp(status_code: int, payload: Any) -> Any:
    if isinstance(payload, Exception):

        def _bad_json() -> Any:
            raise payload

        return SimpleNamespace(status_code=status_code, json=_bad_json)
    return SimpleNamespace(status_code=status_code, json=lambda: payload)


def test_settings_logging_and_redis_client_config() -> None:
    s = Settings(
        BOT_TOKEN="123:abc",
        REDIS_URL="redis://localhost:6379/0",
        PROXY_LIST="http://p1:8080, socks5://p2:1080 , ",
    )
    assert s.redis_url == "redis://localhost:6379/0"
    assert s.proxy_urls == ["http://p1:8080", "socks5://p2:1080"]
    assert Settings(BOT_TOKEN="1:x", PROXY_LIST="  ,  ").proxy_urls == []

    assert (
        normalize_redis_url("  redis://default:pwd@demo-123.upstash.io:6379  ")
        == "rediss://default:pwd@demo-123.upstash.io:6379"
    )
    assert (
        normalize_redis_url("rediss://default:pwd@demo-123.upstash.io:6379")
        == "rediss://default:pwd@demo-123.upstash.io:6379"
    )
    assert normalize_redis_url("redis://localhost:6379/0") == "redis://localhost:6379/0"

    plain_client = create_redis_client("redis://localhost:6379/0")
    tls_client = create_redis_client("redis://default:pwd@demo-123.upstash.io:6379")
    assert plain_client.connection_pool.connection_kwargs["socket_connect_timeout"] == 5
    assert plain_client.connection_pool.connection_kwargs["socket_timeout"] == 10
    assert tls_client.connection_pool.connection_kwargs["ssl_cert_reqs"] == "required"

    setup_logging("INFO", "console")
    setup_logging("WARNING", "json")


@pytest.mark.parametrize(
    ("payload", "status_code", "expected_outcome", "expected_detail"),
    [
        (
            {"data": {"height": 50, "width": 50, "url": "https://scontent.xx.fbcdn.net/a.jpg"}},
            200,
            CheckOutcome.LIVE,
            None,
        ),
        (
            {
                "data": {
                    "height": 50,
                    "width": 50,
                    "is_silhouette": True,
                    "url": "https://scontent.xx.fbcdn.net/real_avatar.jpg",
                }
            },
            200,
            CheckOutcome.LIVE,
            None,
        ),
        ({"error": {"code": 100}}, 200, CheckOutcome.DIE, "graph_error"),
        ({"error": {"code": 4}}, 400, CheckOutcome.ERROR, "graph_transient_4"),
        ({"error": {"code": 17}}, 400, CheckOutcome.ERROR, "graph_transient_17"),
        (
            {"error": {"code": 999, "is_transient": True}},
            400,
            CheckOutcome.ERROR,
            "graph_transient_999",
        ),
        ({"data": None}, 200, CheckOutcome.DIE, "no_data_http_200"),
        ({"data": {}}, 200, CheckOutcome.DIE, "missing_avatar_dimensions"),
        (
            {"data": {"height": True, "width": 50, "url": "https://scontent.xx.fbcdn.net/a.jpg"}},
            200,
            CheckOutcome.DIE,
            "missing_avatar_dimensions",
        ),
        (
            {"data": {"height": 0, "width": 50, "url": "https://scontent.xx.fbcdn.net/a.jpg"}},
            200,
            CheckOutcome.DIE,
            "missing_avatar_dimensions",
        ),
        (
            {"data": {"height": 50, "width": 50, "url": "   "}},
            200,
            CheckOutcome.DIE,
            "missing_avatar_dimensions",
        ),
        (
            {
                "data": {
                    "height": 50,
                    "width": 50,
                    "is_silhouette": True,
                    "url": "https://static.xx.fbcdn.net/rsrc.php/v3/yo/r/UlIqmHJn-SK.gif",
                }
            },
            200,
            CheckOutcome.DIE,
            "silhouette_placeholder",
        ),
        (
            {
                "data": {
                    "height": 50,
                    "width": 50,
                    "is_silhouette": True,
                    "url": "https://scontent.xx.fbcdn.net/v/t1.30497-1/C5yt7C_3z_G.jpg",
                }
            },
            200,
            CheckOutcome.DIE,
            "silhouette_placeholder",
        ),
        (["unexpected"], 200, CheckOutcome.ERROR, "unexpected_payload_http_200"),
        (None, 502, CheckOutcome.ERROR, "unexpected_payload_http_502"),
    ],
)
def test_parse_graph_picture_payload_matrix(
    payload: Any,
    status_code: int,
    expected_outcome: CheckOutcome,
    expected_detail: str | None,
) -> None:
    assert parse_graph_picture_payload(payload, status_code) == (expected_outcome, expected_detail)


async def test_checker_live_die_404_and_retry_with_proxy_rotation() -> None:
    pool = ProxyPool(["http://p1:8080", "http://p2:8080"])
    assert len(pool) == 2
    assert pool.next_proxy() == "http://p1:8080"
    assert pool.next_proxy() == "http://p2:8080"
    assert pool.next_proxy() == "http://p1:8080"
    assert ProxyPool([]).next_proxy() is None

    session = _FakeSession(
        [
            _resp(429, {"error": "rate limit"}),
            _resp(503, {"error": "upstream"}),
            _resp(200, {"data": {"height": 50, "width": 50, "url": "https://img/a.jpg"}}),
        ]
    )
    async with CurlCffiFacebookChecker(
        timeout_seconds=5,
        max_retries=3,
        proxies=["http://p1:8080", "http://p2:8080"],
        session=session,  # type: ignore[arg-type]
    ) as checker:
        res = await checker.check("100012345678901")
    assert res.outcome == CheckOutcome.LIVE
    assert len(session.calls) == 3
    assert session.calls[0][1]["proxy"] == "http://p1:8080"
    assert session.calls[1][1]["proxy"] == "http://p2:8080"
    assert "proxy" not in session.calls[2][1]
    assert session.closed is False

    session_404 = _FakeSession([_resp(404, ValueError("not json"))])
    checker_404 = CurlCffiFacebookChecker(
        timeout_seconds=2,
        max_retries=3,
        session=session_404,  # type: ignore[arg-type]
    )
    res_404 = await checker_404.check("1000999")
    assert res_404.outcome == CheckOutcome.DIE
    assert res_404.detail == "http_404"
    assert len(session_404.calls) == 1


async def test_checker_returns_error_on_exhausted_retries_and_invalid_json() -> None:
    session = _FakeSession([TimeoutError("boom"), _resp(200, ValueError("broken json"))])
    checker = CurlCffiFacebookChecker(
        timeout_seconds=1,
        max_retries=2,
        session=session,  # type: ignore[arg-type]
    )
    res = await checker.check("100012345678901")
    assert res.outcome == CheckOutcome.ERROR
    assert res.detail is not None
    assert "invalid_json_http_200" in res.detail


async def test_checker_verify_live_graph_only() -> None:
    graph_live = _resp(200, {"data": {"height": 50, "width": 50, "url": "https://img/a.jpg"}})
    session = _FakeSession([graph_live])
    checker = CurlCffiFacebookChecker(
        timeout_seconds=2,
        max_retries=1,
        verify_delay_seconds=0,
        max_clients=120,
        session=session,  # type: ignore[arg-type]
    )
    res = await checker.verify_live("100012345678901")
    assert res.outcome == CheckOutcome.LIVE
    assert len(session.calls) == 1


@pytest.mark.asyncio
async def test_redis_lock_and_throttling_middleware(monkeypatch: pytest.MonkeyPatch) -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    lock = RedisLock(redis, prefix="test")

    assert await lock.acquire_lock("notify:1", 60) is True
    assert await lock.acquire_lock("notify:1", 60) is False
    await lock.release_lock("notify:1")
    assert await lock.acquire_lock("notify:1", 60) is True

    await redis.set("test:lock:notify:1", "other-owner-token", ex=60)
    await lock.release_lock("notify:1")
    assert await redis.get("test:lock:notify:1") == "other-owner-token"

    unlimited = ThrottlingMiddleware(limit_per_minute=0)
    assert all(unlimited.check_rate_limit(1) for _ in range(50))

    now_ref = [1000.0]
    monkeypatch.setattr("src.core.middleware.time.monotonic", lambda: now_ref[0])
    throttle = ThrottlingMiddleware(limit_per_minute=2)
    assert throttle.check_rate_limit(99) is True
    assert throttle.check_rate_limit(99) is True
    assert throttle.check_rate_limit(99) is False
    assert 55 <= throttle.retry_after_seconds(99) <= 60
    now_ref[0] += 61.0
    assert throttle.check_rate_limit(99) is True
    assert throttle.retry_after_seconds(99) == 0

    handler = AsyncMock(return_value="ok")
    real_msg = AsyncMock(spec=Message)
    real_msg.from_user = SimpleNamespace(id=501)
    real_msg.answer = AsyncMock()
    real_cb = AsyncMock(spec=CallbackQuery)
    real_cb.from_user = SimpleNamespace(id=501)
    real_cb.answer = AsyncMock()

    mw = ThrottlingMiddleware(limit_per_minute=1)
    assert await mw(handler, real_msg, {}) == "ok"
    assert handler.await_count == 1
    assert await mw(handler, real_msg, {}) is None
    assert real_msg.answer.await_count == 1
    assert await mw(handler, real_cb, {}) is None
    assert real_cb.answer.await_count == 1

    await redis.aclose()


@pytest.mark.asyncio
async def test_run_watcher_loop_recovers_from_errors_and_stops() -> None:
    stop_event = asyncio.Event()
    calls = 0

    class _FlakyScanner:
        async def scan_once(self) -> int:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("transient network error")
            stop_event.set()
            return 1

    task = asyncio.create_task(run_watcher_loop(_FlakyScanner(), 3, stop_event))  # type: ignore[arg-type]
    await asyncio.wait_for(task, timeout=6.0)
    assert calls == 2


@pytest.mark.asyncio
async def test_proxy_pool_cooldown_and_singleflight_and_transient_retry() -> None:
    pool = ProxyPool(["http://p1:8080", "http://p2:8080"], base_cooldown_seconds=30.0)
    assert pool.next_proxy() == "http://p1:8080"
    pool.report_failure("http://p1:8080")
    assert pool.next_proxy() == "http://p2:8080"
    assert pool.next_proxy() == "http://p2:8080"
    pool.report_success("http://p1:8080")
    assert pool.next_proxy() == "http://p1:8080"

    transient_session = _FakeSession(
        [
            _resp(400, {"error": {"code": 4, "message": "Rate limit"}}),
            _resp(200, {"data": {"height": 50, "width": 50, "url": "https://img/a.jpg"}}),
        ]
    )
    checker_t = CurlCffiFacebookChecker(
        timeout_seconds=4.0,
        max_retries=2,
        proxies=["http://p1:8080", "http://p2:8080"],
        session=transient_session,  # type: ignore[arg-type]
    )
    res_t = await checker_t.check("100088")
    assert res_t.outcome == CheckOutcome.LIVE
    assert len(transient_session.calls) == 2
    assert transient_session.calls[0][1]["timeout"] == (2.0, 4.0)

    class _SlowSession:
        def __init__(self) -> None:
            self.calls = 0

        async def get(self, url: str, **kwargs: Any) -> Any:
            self.calls += 1
            await asyncio.sleep(0.05)
            return _resp(200, {"data": {"height": 50, "width": 50, "url": "https://img/a.jpg"}})

        async def close(self) -> None:
            return None

    slow_session = _SlowSession()
    checker_sf = CurlCffiFacebookChecker(
        timeout_seconds=4.0,
        max_retries=1,
        verify_delay_seconds=0.0,
        session=slow_session,  # type: ignore[arg-type]
    )
    results = await asyncio.gather(*(checker_sf.check("100077") for _ in range(5)))
    assert all(r.outcome == CheckOutcome.LIVE for r in results)
    assert slow_session.calls == 1

    verified = await checker_sf.verify_live("100077")
    assert verified.outcome == CheckOutcome.LIVE
    assert slow_session.calls == 2


def test_parse_public_profile_html_extracts_name_and_avatar() -> None:
    html_ok = (
        "<html><head><title>Vui Nguyễn (@vuinguyen.2026) • Facebook</title>"
        '<meta property="og:title" content="Vui Nguyễn" />'
        '<meta property="og:image" content="https://scontent.xx.fbcdn.net/v/avt.jpg" />'
        "</head></html>"
    )
    assert parse_public_profile_html(html_ok) == (
        "Vui Nguyễn",
        "https://scontent.xx.fbcdn.net/v/avt.jpg",
    )

    html_die = (
        "<html><head><title>Facebook</title>"
        '<meta property="og:image" content="https://static.xx.fbcdn.net/rsrc.php/fb_icon.png" />'
        "</head></html>"
    )
    assert parse_public_profile_html(html_die) == (None, None)
    assert parse_public_profile_html("<title>Đăng nhập Facebook</title>") == (None, None)
    assert parse_public_profile_html("<title>Log in to Facebook</title>") == (None, None)
    assert parse_public_profile_html(
        '<meta property="og:image" content="https://example.com/fb_logo.png" />'
    ) == (None, None)


@pytest.mark.asyncio
async def test_fetch_profile_info_uses_singleflight_and_always_fetches_latest() -> None:
    class _ProfileSession:
        def __init__(self) -> None:
            self.calls = 0

        async def get(self, url: str, **kwargs: Any) -> Any:
            self.calls += 1
            await asyncio.sleep(0.03)
            name = "Mark Zuckerberg" if self.calls == 1 else "Mark Updated"
            return SimpleNamespace(
                text=(
                    f'<html><head><meta property="og:title" content="{name}" />'
                    f'<meta property="og:image" content="https://scontent.xx.fbcdn.net/a{self.calls}.jpg" />'
                    "</head></html>"
                )
            )

        async def close(self) -> None:
            return None

    sess = _ProfileSession()
    checker = CurlCffiFacebookChecker(session=sess)  # type: ignore[arg-type]
    batch = await asyncio.gather(*(checker.fetch_profile_info("4") for _ in range(4)))
    assert all(r == ("Mark Zuckerberg", "https://scontent.xx.fbcdn.net/a1.jpg") for r in batch)
    assert sess.calls == 1
    again = await checker.fetch_profile_info("4")
    assert again == ("Mark Updated", "https://scontent.xx.fbcdn.net/a2.jpg")
    assert sess.calls == 2
    await checker.close()


@pytest.mark.asyncio
async def test_fetch_profile_single_request_no_negative_cache_and_avatar_bytes() -> None:
    sess = _FakeSession(
        [
            SimpleNamespace(status_code=403, text=""),
            SimpleNamespace(
                status_code=200,
                url="https://www.facebook.com/login/?next=...",
                text="<html><head><title>Log in to Facebook</title></head></html>",
            ),
            SimpleNamespace(
                status_code=200,
                text=(
                    '<html><head><meta property="og:title" content="Vui Nguyễn" />'
                    '<meta property="og:image" content="https://scontent.xx.fbcdn.net/v.jpg" /></head></html>'
                ),
            ),
        ]
    )
    checker = CurlCffiFacebookChecker(session=sess)  # type: ignore[arg-type]
    assert await checker.fetch_profile_info("100004030621748") == (None, None)
    assert await checker.fetch_profile_info("100004030621748") == (None, None)
    assert await checker.fetch_profile_info("100004030621748") == (
        "Vui Nguyễn",
        "https://scontent.xx.fbcdn.net/v.jpg",
    )
    assert len(sess.calls) == 3
    assert all("www.facebook.com" in url for url, _ in sess.calls)
    assert sess.calls[0][1]["headers"]["User-Agent"].startswith("WhatsApp/")

    avt_sess = _FakeSession(
        [
            SimpleNamespace(
                status_code=200, headers={"content-type": "image/jpeg"}, content=b"\xff\xd8\xff"
            ),
            SimpleNamespace(
                status_code=403, headers={"content-type": "image/jpeg"}, content=b"nope"
            ),
            SimpleNamespace(
                status_code=200, headers={"content-type": "text/html"}, content=b"<html/>"
            ),
            SimpleNamespace(status_code=200, headers={}, content=b"<!DOCTYPE html><html>"),
        ]
    )
    checker_avt = CurlCffiFacebookChecker(session=avt_sess)  # type: ignore[arg-type]
    assert (
        await checker_avt.fetch_avatar_bytes("https://scontent.xx.fbcdn.net/a.jpg")
        == b"\xff\xd8\xff"
    )
    assert await checker_avt.fetch_avatar_bytes("https://scontent.xx.fbcdn.net/403.jpg") is None
    assert await checker_avt.fetch_avatar_bytes("https://scontent.xx.fbcdn.net/html_ct.jpg") is None
    assert await checker_avt.fetch_avatar_bytes("https://scontent.xx.fbcdn.net/html.jpg") is None
    assert await checker_avt.fetch_avatar_bytes("not-a-url") is None


def test_config_env_file_parsing_overrides_and_formatters(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import logging
    from pathlib import Path

    from pydantic import ValidationError

    from src.core.config import _ConsoleFormatter, _JsonFormatter, _load_env_file  # type: ignore[reportPrivateUsage]

    missing = _load_env_file(Path(tmp_path) / "nonexistent.env")
    assert missing == {}

    env_file = Path(tmp_path) / ".env"
    env_file.write_text(
        "\n# comment line\n"
        "INVALID_LINE_NO_EQUALS\n"
        " =empty_key\n"
        'BOT_TOKEN="quoted-token"\n'
        "REDIS_URL='redis://custom:6379/1'\n"
        "CONCURRENCY=42\n"
        "PROXY_LIST=http://a:80, http://b:80\n",
        encoding="utf-8",
    )
    parsed = _load_env_file(env_file)
    assert parsed["BOT_TOKEN"] == "quoted-token"
    assert parsed["REDIS_URL"] == "redis://custom:6379/1"
    assert parsed["CONCURRENCY"] == "42"

    monkeypatch.setenv("CONCURRENCY", "77")
    s_env = Settings(BOT_TOKEN="t", REDIS_URL="redis://localhost:6379/0")
    assert s_env.concurrency == 77
    s_override = Settings(bot_token="override", concurrency=15)
    assert s_override.bot_token == "override"
    assert s_override.concurrency == 15

    with pytest.raises(ValidationError):
        Settings.model_validate({"BOT_TOKEN": "t", "CONCURRENCY": 9999})
    with pytest.raises(ValidationError):
        Settings.model_validate({"BOT_TOKEN": "t", "POLL_INTERVAL_SECONDS": 1})

    json_fmt = _JsonFormatter()
    console_fmt = _ConsoleFormatter()
    rec = logging.LogRecord("test.logger", logging.INFO, __file__, 1, "hello %s", ("world",), None)
    assert '"message": "hello world"' in json_fmt.format(rec)
    assert "hello world" in console_fmt.format(rec)

    try:
        raise ValueError("sample failure")
    except ValueError:
        import sys

        exc_rec = logging.LogRecord(
            "test.logger", logging.ERROR, __file__, 1, "boom", (), sys.exc_info()
        )
    assert '"exception"' in json_fmt.format(exc_rec)
    assert "ValueError: sample failure" in console_fmt.format(exc_rec)


@pytest.mark.asyncio
async def test_middleware_pruning_and_anonymous_event(monkeypatch: pytest.MonkeyPatch) -> None:
    now_ref = [500.0]
    monkeypatch.setattr("src.core.middleware.time.monotonic", lambda: now_ref[0])
    mw = ThrottlingMiddleware(limit_per_minute=2)

    for uid in range(2050):
        assert mw.check_rate_limit(uid) is True
    now_ref[0] += 120.0
    assert mw.check_rate_limit(99999) is True
    assert mw.retry_after_seconds(99999) == 0

    handler = AsyncMock(return_value="passed")
    anon_msg = AsyncMock(spec=Message)
    anon_msg.from_user = None
    assert await mw(handler, anon_msg, {}) == "passed"
    assert handler.await_count == 1


@pytest.mark.asyncio
async def test_checker_stream_head_adaptive_429_redirects_and_profile_edge_cases() -> None:
    html_reversed = (
        '<html><head><meta content="Nguyễn &amp; Bạn" property="og:title" />'
        '<meta content="https://scontent.xx.fbcdn.net/img.jpg" property="og:image" />'
        "</head></html>"
    )
    assert parse_public_profile_html(html_reversed) == (
        "Nguyễn & Bạn",
        "https://scontent.xx.fbcdn.net/img.jpg",
    )

    html_title_fallback = (
        "<html><head><title>Jane Doe (@janedoe) • Facebook</title>"
        '<meta property="og:image" content="not-a-url" /></head></html>'
    )
    assert parse_public_profile_html(html_title_fallback) == ("Jane Doe", None)
    assert parse_public_profile_html("<title>Log in or sign up</title>") == (None, None)
    assert parse_public_profile_html("<title>Đăng nhập Facebook</title>") == (None, None)
    assert parse_public_profile_html("<title>Log in to Facebook</title>") == (None, None)
    assert parse_public_profile_html("") == (None, None)

    class _StreamResponse:
        def __init__(self, chunks: list[bytes]) -> None:
            self._chunks = chunks
            self.closed = False
            self.yielded = 0

        async def aiter_content(self) -> Any:
            for c in self._chunks:
                self.yielded += 1
                yield c

        async def aclose(self) -> None:
            self.closed = True

    stream_resp = _StreamResponse(
        [
            b'<html><head><meta property="og:title" content="Stream User" />',
            b'<meta property="og:image" content="https://scontent.xx.fbcdn.net/s.jpg" /></head>',
            b"<body>HUGE BODY SHOULD NOT BE READ</body>",
        ]
    )
    stream_session = _FakeSession([stream_resp])
    checker_stream = CurlCffiFacebookChecker(session=stream_session)  # type: ignore[arg-type]
    assert await checker_stream.fetch_profile_info("10001") == (
        "Stream User",
        "https://scontent.xx.fbcdn.net/s.jpg",
    )
    assert stream_resp.yielded == 2
    assert stream_resp.closed is True

    err_session = _FakeSession([RuntimeError("profile network down")])
    checker_err = CurlCffiFacebookChecker(
        proxies=["http://p1:8080"],
        session=err_session,  # type: ignore[arg-type]
    )
    assert await checker_err.fetch_profile_info("10002") == (None, None)

    redirect_and_429 = _FakeSession(
        [
            _resp(302, ValueError("redirect html")),
            _resp(429, {}),
            _resp(429, {}),
            _resp(429, {}),
            _resp(200, {"data": {"height": 50, "width": 50, "url": "https://scontent/ok.jpg"}}),
        ]
    )
    checker_rl = CurlCffiFacebookChecker(
        max_retries=5,
        session=redirect_and_429,  # type: ignore[arg-type]
    )
    res_rl = await checker_rl.check("10003")
    assert res_rl.outcome == CheckOutcome.LIVE
    assert len(redirect_and_429.calls) == 5

    pool = ProxyPool(["http://p1:8080", "http://p2:8080"], base_cooldown_seconds=30.0)
    assert pool.has_healthy_proxy() is True
    pool.report_failure(None)
    pool.report_success(None)
    pool.report_failure("http://p1:8080")
    pool.report_failure("http://p2:8080")
    assert pool.has_healthy_proxy() is False
    assert pool.next_proxy() is None
    assert ProxyPool([]).has_healthy_proxy() is False


@pytest.mark.asyncio
async def test_runtime_run_bot_validates_token_and_closes_redis_on_ping_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.core.runtime import install_uvloop_if_available, run_bot

    install_uvloop_if_available()

    with pytest.raises(RuntimeError, match="BOT_TOKEN is required"):
        await run_bot(Settings(BOT_TOKEN=""))

    fake_redis = AsyncMock()
    fake_redis.ping = AsyncMock(side_effect=ConnectionError("redis down"))
    fake_redis.aclose = AsyncMock()

    def _fake_client(_url: str, **_kw: Any) -> AsyncMock:
        return fake_redis

    monkeypatch.setattr("src.core.runtime.create_redis_client", _fake_client)

    with pytest.raises(ConnectionError, match="redis down"):
        await run_bot(Settings(BOT_TOKEN="123:abc", REDIS_URL="redis://localhost:6379/0"))
    fake_redis.aclose.assert_awaited_once()


@pytest.mark.asyncio
async def test_runtime_run_bot_full_lifecycle_and_clean_shutdown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import MagicMock

    from src.core.runtime import run_bot

    fake_redis = AsyncMock()
    fake_redis.ping = AsyncMock(return_value=True)
    fake_redis.aclose = AsyncMock()
    fake_redis.smembers = AsyncMock(return_value=set())
    fake_redis.sunion = AsyncMock(return_value=set())

    fake_bot = MagicMock()
    fake_bot.set_my_commands = AsyncMock()
    fake_bot.delete_webhook = AsyncMock()
    fake_bot.session = MagicMock(close=AsyncMock())

    polling_started = asyncio.Event()

    async def _fake_start_polling(_self: Any, _bot: Any) -> None:
        polling_started.set()
        await asyncio.sleep(0.02)

    fake_checker = MagicMock()
    fake_checker.close = AsyncMock()

    def _fake_redis_client(_url: str, **_kw: Any) -> AsyncMock:
        return fake_redis

    def _fake_bot_factory(**_kw: Any) -> MagicMock:
        return fake_bot

    def _fake_checker_factory(**_kw: Any) -> MagicMock:
        return fake_checker

    monkeypatch.setattr("src.core.runtime.create_redis_client", _fake_redis_client)
    monkeypatch.setattr("src.core.runtime.Bot", _fake_bot_factory)
    monkeypatch.setattr("src.core.runtime.CurlCffiFacebookChecker", _fake_checker_factory)
    monkeypatch.setattr("src.core.runtime.Dispatcher.start_polling", _fake_start_polling)

    await run_bot(Settings(BOT_TOKEN="123:abc", REDIS_URL="redis://localhost:6379/0"))

    assert polling_started.is_set()
    fake_bot.set_my_commands.assert_awaited_once()
    fake_bot.delete_webhook.assert_awaited_once_with(drop_pending_updates=False)
    fake_checker.close.assert_awaited_once()
    fake_bot.session.close.assert_awaited_once()
    fake_redis.aclose.assert_awaited_once()


@pytest.mark.asyncio
async def test_checker_inflight_cancel_avatar_limits_and_head_early_stop() -> None:
    class _ChunkResp:
        def __init__(self, chunks: list[bytes]) -> None:
            self._chunks = chunks
            self.yielded = 0

        async def aiter_content(self) -> Any:
            for c in self._chunks:
                self.yielded += 1
                yield c

    early_resp = _ChunkResp(
        [
            b'<meta property="og:title" content="Fast" />',
            b'<meta property="og:image" content="https://scontent.xx.fbcdn.net/f.jpg" />',
            b"MORE HEAD BYTES THAT SHOULD NOT BE READ</head>",
        ]
    )
    body = await CurlCffiFacebookChecker._read_head(early_resp)  # type: ignore[reportPrivateUsage]
    assert early_resp.yielded == 2
    assert parse_public_profile_html(body) == ("Fast", "https://scontent.xx.fbcdn.net/f.jpg")

    huge_resp = _ChunkResp([b"x" * 100000 for _ in range(5)])
    huge_body = await CurlCffiFacebookChecker._read_head(huge_resp)  # type: ignore[reportPrivateUsage]
    assert huge_resp.yielded == 3
    assert len(huge_body) == 300000

    avt_sess = _FakeSession(
        [
            SimpleNamespace(
                status_code=200,
                headers={"Content-Type": "image/png"},
                content=b"0" * (5 * 1024 * 1024 + 1),
            ),
            SimpleNamespace(status_code=200, headers={"content-type": "image/jpeg"}, content=b""),
            RuntimeError("cdn timeout"),
            SimpleNamespace(status_code=200, headers={}, content=b"\xff\xd8\xff"),
        ]
    )
    checker_avt = CurlCffiFacebookChecker(
        proxies=["http://p1:8080"],
        max_retries=1,
        session=avt_sess,  # type: ignore[arg-type]
    )
    assert await checker_avt.fetch_avatar_bytes("https://scontent.xx.fbcdn.net/big.png") is None
    assert await checker_avt.fetch_avatar_bytes("https://scontent.xx.fbcdn.net/empty.jpg") is None
    assert await checker_avt.fetch_avatar_bytes("https://scontent.xx.fbcdn.net/err.jpg") is None
    assert (
        await checker_avt.fetch_avatar_bytes("https://scontent.xx.fbcdn.net/ok.jpg")
        == b"\xff\xd8\xff"
    )
    assert avt_sess.calls[0][1]["proxy"] == "http://p1:8080"

    assert parse_graph_picture_payload({"error": "plain string error"}, 200) == (
        CheckOutcome.DIE,
        "graph_error",
    )
    assert parse_public_profile_html("<title>An Nguyễn - Trang chủ | Facebook</title>") == (
        "An Nguyễn",
        None,
    )
    assert parse_public_profile_html("<title>John Smith - Home | Facebook</title>") == (
        "John Smith",
        None,
    )
    assert parse_public_profile_html('<meta property="og:title" content="Conan O\'Brien" />') == (
        "Conan O'Brien",
        None,
    )

    alt_first_resp = _ChunkResp(
        [
            b'<meta property="og:title" content="Mark" />'
            b'<meta property="og:image:alt" content="Mark" />',
            b'<meta property="og:image" content="https://scontent.xx.fbcdn.net/real.jpg" />',
            b"TRAILING</head>",
        ]
    )
    alt_body = await CurlCffiFacebookChecker._read_head(alt_first_resp)  # type: ignore[reportPrivateUsage]
    assert alt_first_resp.yielded == 2
    assert parse_public_profile_html(alt_body) == (
        "Mark",
        "https://scontent.xx.fbcdn.net/real.jpg",
    )

    resolve_sess = _FakeSession(
        [
            SimpleNamespace(
                status_code=200,
                url="https://www.facebook.com/vuinguyen.2026",
                text=(
                    '<html><head><meta property="al:android:url" content="fb://profile/100004030621748" />'
                    '<meta property="og:title" content="Vui Nguyễn" />'
                    '<meta property="og:image" content="https://scontent.xx.fbcdn.net/v.jpg" /></head></html>'
                ),
            ),
            SimpleNamespace(
                status_code=200,
                url="https://www.facebook.com/profile.php?id=4",
                text="",
            ),
            SimpleNamespace(status_code=404, url="https://www.facebook.com/missing", text=""),
        ]
    )
    checker_res = CurlCffiFacebookChecker(session=resolve_sess)  # type: ignore[arg-type]
    assert (
        await checker_res.resolve_uid_from_url("https://www.facebook.com/vuinguyen.2026")
        == "100004030621748"
    )
    assert await checker_res.resolve_uid_from_url("https://www.facebook.com/share/1abc") == "4"
    assert await checker_res.resolve_uid_from_url("https://www.facebook.com/missing") is None
    assert len(resolve_sess.calls) == 3

    started = asyncio.Event()

    class _HangingSession:
        async def get(self, url: str, **kwargs: Any) -> Any:
            started.set()
            await asyncio.sleep(10.0)

        async def close(self) -> None:
            return None

    checker_hang = CurlCffiFacebookChecker(session=_HangingSession())  # type: ignore[arg-type]
    t1 = asyncio.create_task(checker_hang.check("555"))
    t2 = asyncio.create_task(checker_hang.fetch_profile_info("555"))
    await asyncio.wait_for(started.wait(), timeout=1.0)
    await checker_hang.close()
    for t in (t1, t2):
        with pytest.raises(asyncio.CancelledError):
            await t


@pytest.mark.asyncio
async def test_core_hardening_group_throttle_ssrf_and_proxy_redaction() -> None:
    from pydantic import ValidationError

    from src.core.checker import (
        _is_allowed_fb_url,  # type: ignore[reportPrivateUsage]
        _redact_proxy_auth,  # type: ignore[reportPrivateUsage]
    )

    with pytest.raises(ValidationError):
        Settings(bot_token="t", log_level="TRACE")

    assert _is_allowed_fb_url("https://www.facebook.com/zuck") is True
    assert _is_allowed_fb_url("https://fb.watch/abc") is True
    assert _is_allowed_fb_url("http://127.0.0.1:8080/admin") is False
    assert _is_allowed_fb_url("https://evil.com/facebook.com") is False
    assert (
        _redact_proxy_auth("proxy failed via http://user1:s3cr3t@10.0.0.1:8080")
        == "proxy failed via http://***:***@10.0.0.1:8080"
    )

    sess = _FakeSession([])
    checker = CurlCffiFacebookChecker(session=sess)  # type: ignore[arg-type]
    assert await checker.resolve_uid_from_url("http://169.254.169.254/latest") is None
    assert len(sess.calls) == 0

    mw = ThrottlingMiddleware(limit_per_minute=1)
    handler = AsyncMock(return_value="ok")
    group_chat = SimpleNamespace(id=-1001, type="group")
    chatter = MagicMock(spec=Message)
    chatter.from_user = SimpleNamespace(id=77)
    chatter.chat = group_chat
    chatter.text = "hello everyone"
    chatter.document = None
    chatter.reply_to_message = None
    await mw(handler, chatter, {})
    await mw(handler, chatter, {})
    assert handler.await_count == 2

    cmd_msg = MagicMock(spec=Message)
    cmd_msg.from_user = SimpleNamespace(id=77)
    cmd_msg.chat = group_chat
    cmd_msg.text = "/check 4"
    cmd_msg.document = None
    cmd_msg.reply_to_message = None
    cmd_msg.answer = AsyncMock()
    await mw(handler, cmd_msg, {})
    await mw(handler, cmd_msg, {})
    assert handler.await_count == 3
    cmd_msg.answer.assert_awaited_once()

    class _BodyUidResp:
        status_code = 200
        url = "https://www.facebook.com/vanity.user"

        async def aiter_content(self) -> Any:
            yield b'<html><head><meta property="og:title" content="X" /><meta property="og:image" content="https://scontent.xx.fbcdn.net/x.jpg" /></head>'
            yield b'<body><script>{"userID":"100098765432100"}</script></body></html>'

    class _BodyUidSession:
        async def get(self, url: str, **kwargs: Any) -> Any:
            return _BodyUidResp()

        async def close(self) -> None:
            return None

    body_checker = CurlCffiFacebookChecker(session=_BodyUidSession())  # type: ignore[arg-type]
    assert (
        await body_checker.resolve_uid_from_url(
            "https://www.facebook.com/share/1FDDT4Su9K/?mibextid=wwXIfr"
        )
        == "100098765432100"
    )


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://www.facebook.com/zuck", True),
        ("https://m.facebook.com/profile.php?id=4", True),
        ("http://mbasic.fb.com/10001", True),
        ("https://fb.watch/xyz/", True),
        ("ftp://facebook.com/zuck", False),
        ("javascript:alert(1)", False),
        ("file:///etc/passwd", False),
        ("https://facebook.com.evil.com/zuck", False),
        ("https://notfacebook.com/zuck", False),
        ("https://facebook.com@evil.com/zuck", False),
        ("http://127.0.0.1/facebook.com", False),
        ("", False),
    ],
)
def test_strict_ssrf_allowlist_matrix(url: str, expected: bool) -> None:
    from src.core.checker import _is_allowed_fb_url  # type: ignore[reportPrivateUsage]

    assert _is_allowed_fb_url(url) is expected


@pytest.mark.asyncio
async def test_strict_telegram_auth_middleware_and_redis_lock_edge_cases() -> None:
    from aiogram.exceptions import TelegramAPIError
    from aiogram.methods import GetChatMember

    from src.core.telegram import is_actor_authorized

    group_chat = SimpleNamespace(id=-10055, type="supergroup")
    private_chat = SimpleNamespace(id=55, type="private")
    assert await is_actor_authorized(None, private_chat, 99, 10) is True  # type: ignore[arg-type]
    assert await is_actor_authorized(None, group_chat, 99, 0) is True  # type: ignore[arg-type]
    assert await is_actor_authorized(None, group_chat, 10, 10) is True  # type: ignore[arg-type]
    assert await is_actor_authorized(None, group_chat, 99, 10) is False  # type: ignore[arg-type]

    bot_ok = AsyncMock()
    bot_ok.get_chat_member = AsyncMock(return_value=SimpleNamespace(status="creator"))
    assert await is_actor_authorized(bot_ok, group_chat, 0, 10) is False  # type: ignore[arg-type]
    assert await is_actor_authorized(bot_ok, group_chat, 99, 10) is True  # type: ignore[arg-type]

    bot_err = AsyncMock()
    bot_err.get_chat_member = AsyncMock(
        side_effect=TelegramAPIError(
            method=GetChatMember(chat_id=-10055, user_id=99),
            message="chat not found",
        )
    )
    assert await is_actor_authorized(bot_err, group_chat, 99, 10) is False  # type: ignore[arg-type]

    mw = ThrottlingMiddleware(limit_per_minute=1)
    handler = AsyncMock(return_value="ok")

    def _group_msg(
        *,
        user_id: int,
        text: str | None = None,
        file_name: str | None = None,
        reply_is_bot: bool = False,
    ) -> MagicMock:
        m = MagicMock(spec=Message)
        m.chat = SimpleNamespace(id=-10055, type="supergroup")
        m.from_user = SimpleNamespace(id=user_id)
        m.text = text
        m.document = SimpleNamespace(file_name=file_name) if file_name else None
        m.reply_to_message = (
            SimpleNamespace(from_user=SimpleNamespace(is_bot=reply_is_bot))
            if reply_is_bot
            else None
        )
        m.answer = AsyncMock()
        return m

    m_empty = _group_msg(user_id=101, text=None)
    assert await mw(handler, m_empty, {}) == "ok"
    assert await mw(handler, m_empty, {}) == "ok"

    m_txt = _group_msg(user_id=102, file_name="UIDS.TXT")
    assert await mw(handler, m_txt, {}) == "ok"
    assert await mw(handler, m_txt, {}) is None
    m_txt.answer.assert_awaited_once()

    m_reply = _group_msg(user_id=103, text="normal reply", reply_is_bot=True)
    assert await mw(handler, m_reply, {}) == "ok"
    assert await mw(handler, m_reply, {}) is None
    m_reply.answer.assert_awaited_once()

    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    lock_a = RedisLock(redis, prefix="strict")
    lock_b = RedisLock(redis, prefix="strict")
    await lock_a.release_lock("never-held")
    winners = await asyncio.gather(
        lock_a.acquire_lock("race-key", 60),
        lock_b.acquire_lock("race-key", 60),
    )
    assert winners.count(True) == 1
    assert winners.count(False) == 1
    await redis.aclose()


@pytest.mark.asyncio
async def test_strict_checker_resolve_uid_streaming_errors_and_proxy_redaction() -> None:
    class _BigNoUidResp:
        status_code = 200
        url = "https://www.facebook.com/no.uid.here"

        def __init__(self) -> None:
            self.closed = False

        async def aiter_content(self) -> Any:
            for _ in range(10):
                yield b"x" * 100000

        async def aclose(self) -> None:
            self.closed = True

    big_resp = _BigNoUidResp()
    sess = _FakeSession(
        [
            big_resp,
            RuntimeError("connect failed via http://alice:topsecret@10.0.0.2:8080"),
        ]
    )
    checker = CurlCffiFacebookChecker(
        proxies=["http://alice:topsecret@10.0.0.2:8080"],
        session=sess,  # type: ignore[arg-type]
    )
    assert await checker.resolve_uid_from_url("https://www.facebook.com/no.uid.here") is None
    assert big_resp.closed is True
    assert await checker.resolve_uid_from_url("https://www.facebook.com/boom") is None
    assert checker._proxy_pool.has_healthy_proxy() is False  # type: ignore[reportPrivateUsage]

    checker._fetch_graph_once = AsyncMock(side_effect=ValueError("unexpected parse bug"))  # type: ignore[method-assign]
    res = await checker.check("100099")
    assert res.outcome == CheckOutcome.ERROR
    assert res.detail == "unexpected parse bug"


@pytest.mark.asyncio
async def test_multi_platform_parsers_and_group_middleware() -> None:
    from src.core.middleware import _is_group_bot_interaction  # type: ignore[reportPrivateUsage]
    from src.core.ports import Platform
    from src.core.redis import create_redis_client

    ig_live_html = (
        '<meta property="og:title" content="Vui Nguyễn Quang (@vuinguyen16003069) • Instagram photos and videos">'
        '<meta property="og:image" content="https://scontent.cdninstagram.com/avatar.jpg">'
        '<script>{"profile_id":"55481814376"}</script>'
    )

    class _IGResp:
        def __init__(self, status_code: int, text: str = "", url: str = "") -> None:
            self.status_code = status_code
            self.text = text
            self.url = url

    ig_sess = _FakeSession(
        [
            _IGResp(200, ig_live_html, "https://www.instagram.com/vuinguyen16003069/"),
            _IGResp(200, "<title>Instagram</title>", "https://www.instagram.com/ghost_user/"),
            _IGResp(200, "<title>Login</title>", "https://www.instagram.com/accounts/login/"),
            _IGResp(429, "", "https://www.instagram.com/u/"),
        ]
    )
    ig_checker = CurlCffiFacebookChecker(session=ig_sess, cache_ttl_seconds=0.0)  # type: ignore[arg-type]
    ig_live = await ig_checker.check("vuinguyen16003069", platform=Platform.INSTAGRAM)
    assert (ig_live.outcome, ig_live.detail, ig_live.platform_uid) == (
        CheckOutcome.LIVE,
        None,
        "55481814376",
    )
    assert await ig_checker.fetch_profile_info(
        "vuinguyen16003069", platform=Platform.INSTAGRAM
    ) == (
        "Vui Nguyễn Quang",
        "https://scontent.cdninstagram.com/avatar.jpg",
    )
    assert (
        await ig_checker.check("ghost_user", platform=Platform.INSTAGRAM)
    ).outcome == CheckOutcome.DIE
    assert (
        await ig_checker.check("vuinguyen16003069", platform=Platform.INSTAGRAM)
    ).outcome == CheckOutcome.ERROR
    assert (await ig_checker.check("u", platform=Platform.INSTAGRAM)).outcome == CheckOutcome.ERROR
    await ig_checker.close()

    tt_live_html = (
        '<meta property="og:title" content="kẻ đánh cắp kí ức on TikTok">'
        '<meta property="og:image" content="https://p16-sign.tiktokcdn.com/avt.jpg">'
        '<meta property="al:android:url" content="snssdk1180://user/profile/7046049655025468417?refer=fb">'
    )
    tt_die_html = '<meta property="og:title" content="Visit TikTok to discover profiles!">'

    class _TTResp:
        def __init__(self, status_code: int, text: str = "", location: str = "") -> None:
            self.status_code = status_code
            self.text = text
            self.headers = {"location": location} if location else {}

    tt_sess = _FakeSession(
        [
            _TTResp(301, location="https://www.tiktok.com/@kadusa38"),
            _TTResp(301, location="https://www.tiktok.com/404?fromUrl=x"),
            _TTResp(429),
            _TTResp(200, text=tt_live_html),
            _TTResp(200, text=tt_die_html),
            _TTResp(200, text="<html></html>"),
        ]
    )
    tt_checker = CurlCffiFacebookChecker(session=tt_sess, cache_ttl_seconds=0.0)  # type: ignore[arg-type]
    r_uid_live = await tt_checker.check("7046049655025468417", platform=Platform.TIKTOK)
    assert (r_uid_live.outcome, r_uid_live.detail, r_uid_live.username) == (
        CheckOutcome.LIVE,
        None,
        "kadusa38",
    )
    assert (await tt_checker.check("111", platform=Platform.TIKTOK)).outcome == CheckOutcome.DIE
    assert (await tt_checker.check("222", platform=Platform.TIKTOK)).outcome == CheckOutcome.ERROR

    r_user_live = await tt_checker.check("kadusa38", platform=Platform.TIKTOK)
    assert (r_user_live.outcome, r_user_live.detail, r_user_live.platform_uid) == (
        CheckOutcome.LIVE,
        None,
        "7046049655025468417",
    )
    assert await tt_checker.fetch_profile_info("kadusa38", platform=Platform.TIKTOK) == (
        "kẻ đánh cắp kí ức",
        "https://p16-sign.tiktokcdn.com/avt.jpg",
    )
    assert (await tt_checker.check("ghost", platform=Platform.TIKTOK)).outcome == CheckOutcome.DIE
    assert (
        await tt_checker.check("ghost2", platform=Platform.TIKTOK)
    ).outcome == CheckOutcome.ERROR
    await tt_checker.close()

    for sample in (
        "https://www.instagram.com/vuinguyen16003069/",
        "https://www.tiktok.com/@kadusa38",
        "ig:vuinguyen16003069",
        "tt:7046049655025468417",
    ):
        msg = MagicMock()
        msg.chat.type = "supergroup"
        msg.document = None
        msg.reply_to_message = None
        msg.text = sample
        assert _is_group_bot_interaction(msg) is True

    client_default = create_redis_client("rediss://user:pass@host:6379/0")
    assert client_default.connection_pool.connection_kwargs.get("ssl_cert_reqs") == "required"
    client_noverify = create_redis_client("rediss://user:pass@host:6379/0", ssl_verify=False)
    assert client_noverify.connection_pool.connection_kwargs.get("ssl_cert_reqs") is None


@pytest.mark.asyncio
async def test_redis_lock_task_scoped_token_prevents_cross_task_release() -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    lock = RedisLock(redis, prefix="locktest")

    async def task_a(ready: asyncio.Event, proceed: asyncio.Event) -> None:
        assert await lock.acquire_lock("k1", ttl_seconds=10) is True
        ready.set()
        await proceed.wait()
        await lock.release_lock("k1")

    ready = asyncio.Event()
    proceed = asyncio.Event()
    ta = asyncio.create_task(task_a(ready, proceed))
    await ready.wait()

    await redis.delete("locktest:lock:k1")
    assert await lock.acquire_lock("k1", ttl_seconds=10) is True
    token_b = await redis.get("locktest:lock:k1")
    assert token_b is not None

    proceed.set()
    await ta
    assert await redis.get("locktest:lock:k1") == token_b
    await lock.release_lock("k1")
    assert await redis.get("locktest:lock:k1") is None
    await redis.aclose()


def test_ports_profile_url_and_canonical_key_matrix() -> None:
    from src.core.ports import Platform, canonical_target_key, platform_label, profile_url_for

    assert canonical_target_key(Platform.FACEBOOK, " 10001 ") == "10001"
    assert canonical_target_key(Platform.INSTAGRAM, " User.Name ") == "ig:user.name"
    assert (
        canonical_target_key(Platform.TIKTOK, " 7046049655025468417 ") == "tt:7046049655025468417"
    )

    assert platform_label(Platform.FACEBOOK) == "Facebook"
    assert platform_label(Platform.INSTAGRAM) == "Instagram"
    assert platform_label(Platform.TIKTOK) == "TikTok"

    assert profile_url_for(Platform.FACEBOOK, "4") == "https://www.facebook.com/profile.php?id=4"
    assert profile_url_for(Platform.INSTAGRAM, "@Alice") == "https://www.instagram.com/Alice/"
    assert (
        profile_url_for(Platform.INSTAGRAM, "123", "@real_alice")
        == "https://www.instagram.com/real_alice/"
    )
    assert (
        profile_url_for(Platform.TIKTOK, "7046049655025468417", "@kadusa38")
        == "https://www.tiktok.com/@kadusa38"
    )
    assert (
        profile_url_for(Platform.TIKTOK, "7046049655025468417")
        == "https://www.tiktok.com/share/user/7046049655025468417"
    )
    assert profile_url_for(Platform.TIKTOK, "@kadusa38") == "https://www.tiktok.com/@kadusa38"


@pytest.mark.asyncio
async def test_instagram_check_and_profile_edge_matrix() -> None:
    from src.core.ports import Platform

    class _IGResp:
        def __init__(self, status_code: int, text: str = "", url: str = "") -> None:
            self.status_code = status_code
            self.text = text
            self.url = url

    fallback_html = (
        '<meta property="og:title" content="Instagram (@fallback_user)">'
        '<meta property="og:image" content="ftp://invalid-scheme/pic.jpg">'
        "<script>profilePage_99887766</script>"
    )
    login_title_html = '<meta property="og:title" content="Login • Instagram">'
    sess = _FakeSession(
        [
            _IGResp(404, "", "https://www.instagram.com/missing/"),
            _IGResp(401, "", "https://www.instagram.com/unauth/"),
            _IGResp(503, "", "https://www.instagram.com/down/"),
            _IGResp(200, login_title_html, "https://www.instagram.com/walled/"),
            _IGResp(200, fallback_html, "https://www.instagram.com/fallback_user/"),
            RuntimeError("proxy http://alice:secret@1.2.3.4:8080 reset"),
            _IGResp(
                200,
                '<meta property="og:title" content="Profile Name (@puser)">'
                '<meta property="og:image" content="https://cdn.ig/a.jpg">',
                "https://www.instagram.com/puser/",
            ),
        ]
    )
    checker = CurlCffiFacebookChecker(
        session=sess,  # type: ignore[arg-type]
        proxies=["http://alice:secret@1.2.3.4:8080"],
        max_retries=1,
        cache_ttl_seconds=0.0,
    )

    r_404 = await checker.check("missing", platform=Platform.INSTAGRAM)
    assert (r_404.outcome, r_404.detail) == (CheckOutcome.DIE, "ig_http_404")

    r_401 = await checker.check("unauth", platform=Platform.INSTAGRAM)
    assert (r_401.outcome, r_401.detail) == (CheckOutcome.ERROR, "ig_http_401")

    r_503 = await checker.check("down", platform=Platform.INSTAGRAM)
    assert (r_503.outcome, r_503.detail) == (CheckOutcome.ERROR, "ig_http_503")

    r_login = await checker.check("walled", platform=Platform.INSTAGRAM)
    assert (r_login.outcome, r_login.detail) == (CheckOutcome.ERROR, "ig_login_title")

    r_fb = await checker.check("@Fallback_User", platform=Platform.INSTAGRAM)
    assert (r_fb.outcome, r_fb.platform_uid, r_fb.username) == (
        CheckOutcome.LIVE,
        "99887766",
        "fallback_user",
    )
    assert await checker.fetch_profile_info("fallback_user", platform=Platform.INSTAGRAM) == (
        "@fallback_user",
        None,
    )

    r_err = await checker.check("boom", platform=Platform.INSTAGRAM)
    assert r_err.outcome == CheckOutcome.ERROR
    assert r_err.detail is not None
    assert "secret" not in r_err.detail

    prof = await checker.fetch_profile_info("puser", platform=Platform.INSTAGRAM)
    assert prof == ("Profile Name", "https://cdn.ig/a.jpg")
    await checker.close()


@pytest.mark.asyncio
async def test_tiktok_uid_and_username_edge_matrix() -> None:
    from src.core.ports import Platform

    class _TTResp:
        def __init__(self, status_code: int, text: str = "", location: str = "") -> None:
            self.status_code = status_code
            self.text = text
            self.headers = {"location": location} if location else {}

    live_html_default_avt = (
        '<meta property="og:title" content=" on TikTok">'
        '<meta property="og:image" content="https://sf16.ibytedtos.com/default.png">'
        '<meta property="al:android:url" content="snssdk1233://user/profile/9001">'
    )
    chain_html = (
        '<meta property="og:title" content="Kadusa Real on TikTok">'
        '<meta property="og:image" content="https://p16-sign.tiktokcdn.com/real.jpg">'
        '<meta property="al:android:url" content="snssdk1180://user/profile/7046049655025468417">'
    )
    sess = _FakeSession(
        [
            _TTResp(404),
            _TTResp(200),
            _TTResp(302, location="https://www.tiktok.com/unknown"),
            RuntimeError("connect http://u:pw@9.9.9.9:80 failed"),
            _TTResp(404),
            _TTResp(500),
            _TTResp(200, text=live_html_default_avt),
            RuntimeError("timeout http://u:pw@9.9.9.9:80"),
            _TTResp(301, location="https://www.tiktok.com/@kadusa38"),
            _TTResp(200, text=chain_html),
            _TTResp(301, location="https://www.tiktok.com/404"),
        ]
    )
    checker = CurlCffiFacebookChecker(
        session=sess,  # type: ignore[arg-type]
        proxies=["http://u:pw@9.9.9.9:80"],
        max_retries=1,
        cache_ttl_seconds=0.0,
    )

    assert (await checker.check("1001", platform=Platform.TIKTOK)).detail == "tt_http_404"
    assert (await checker.check("1002", platform=Platform.TIKTOK)).detail == "tt_unexpected_200"
    assert (await checker.check("1003", platform=Platform.TIKTOK)).detail == "tt_unexpected_302"

    r_uid_err = await checker.check("1004", platform=Platform.TIKTOK)
    assert r_uid_err.outcome == CheckOutcome.ERROR
    assert r_uid_err.detail is not None
    assert "pw" not in r_uid_err.detail

    assert (await checker.check("u404", platform=Platform.TIKTOK)).detail == "tt_http_404"
    assert (await checker.check("u500", platform=Platform.TIKTOK)).detail == "tt_http_500"

    r_default = await checker.check("blankname", platform=Platform.TIKTOK)
    assert (r_default.outcome, r_default.platform_uid) == (CheckOutcome.LIVE, "9001")
    assert await checker.fetch_profile_info("blankname", platform=Platform.TIKTOK) == (
        "on TikTok",
        None,
    )

    r_user_err = await checker.check("utimeout", platform=Platform.TIKTOK)
    assert r_user_err.outcome == CheckOutcome.ERROR
    assert r_user_err.detail is not None
    assert "pw" not in r_user_err.detail

    chained = await checker.fetch_profile_info("7046049655025468417", platform=Platform.TIKTOK)
    assert chained == ("Kadusa Real", "https://p16-sign.tiktokcdn.com/real.jpg")
    assert await checker.fetch_profile_info("kadusa38", platform=Platform.TIKTOK) == chained

    assert await checker.fetch_profile_info("999999", platform=Platform.TIKTOK) == (None, None)
    await checker.close()


@pytest.mark.asyncio
async def test_ttl_cache_expiry_and_fb_stream_resolve_boundaries() -> None:
    from src.core.checker import _TTLCache  # type: ignore[reportPrivateUsage]
    from src.core.ports import Platform

    cache = _TTLCache[str](ttl_seconds=0.02, max_size=2)
    cache.put((Platform.FACEBOOK, "1"), "a")
    cache.put((Platform.FACEBOOK, "2"), "b")
    await asyncio.sleep(0.03)
    assert cache.get((Platform.FACEBOOK, "1")) is None
    cache.put((Platform.FACEBOOK, "3"), "c")
    cache.put((Platform.FACEBOOK, "4"), "d")
    cache.put((Platform.FACEBOOK, "5"), "e")
    assert cache.get((Platform.FACEBOOK, "3")) is None
    assert cache.get((Platform.FACEBOOK, "5")) == "e"

    class _StreamResp:
        def __init__(self, status_code: int, chunks: list[bytes], url: str = "") -> None:
            self.status_code = status_code
            self.url = url
            self._chunks = chunks
            self.closed = False

        async def aiter_content(self) -> Any:
            for c in self._chunks:
                yield c

        async def aclose(self) -> None:
            self.closed = True

    split_resp = _StreamResp(
        200,
        [b'<html><body>"entity_id":"1000', b'987654321"</body></html>'],
        url="https://www.facebook.com/vanity.name",
    )
    cap_resp = _StreamResp(
        200,
        [b"x" * 300_000, b"y" * 300_000, b'"userID":"123456"'],
        url="https://www.facebook.com/huge",
    )
    err_resp = _StreamResp(500, [], url="https://www.facebook.com/err")
    sess = _FakeSession([split_resp, cap_resp, err_resp])
    checker = CurlCffiFacebookChecker(session=sess)  # type: ignore[arg-type]

    assert (
        await checker.resolve_uid_from_url("https://www.facebook.com/vanity.name")
        == "1000987654321"
    )
    assert split_resp.closed is True
    assert await checker.resolve_uid_from_url("https://www.facebook.com/huge") is None
    assert cap_resp.closed is True
    assert await checker.resolve_uid_from_url("https://www.facebook.com/err") is None
    assert err_resp.closed is True
    await checker.close()


@pytest.mark.asyncio
async def test_throttling_middleware_prunes_stale_users() -> None:
    from collections import deque

    mw_disabled = ThrottlingMiddleware(limit_per_minute=0)
    assert mw_disabled.retry_after_seconds(1) == 0

    mw = ThrottlingMiddleware(limit_per_minute=5)
    for uid in range(1, 2_060):
        mw._windows[uid] = deque([0.0])  # type: ignore[reportPrivateUsage]

    msg = MagicMock(spec=Message)
    msg.from_user = SimpleNamespace(id=999_999)
    msg.chat = SimpleNamespace(id=999_999, type="private")
    msg.text = "/start"
    msg.document = None
    msg.reply_to_message = None
    msg.answer = AsyncMock()

    handler = AsyncMock(return_value="ok")
    assert await mw(handler, msg, {}) == "ok"
    assert len(mw._windows) < 100  # type: ignore[reportPrivateUsage]


@pytest.mark.asyncio
async def test_proxy_pool_auto_scheme_dedupe_rotation_and_direct_fallback_across_platforms() -> (
    None
):
    from src.core.ports import Platform

    pool = ProxyPool(["u:p@host1:8080", "http://u:p@host1:8080", "socks5h://u:p@host2:1080"])
    assert len(pool) == 2
    assert pool.next_proxy() == "http://u:p@host1:8080"
    assert pool.next_proxy() == "socks5h://u:p@host2:1080"
    pool.report_failure("http://u:p@host1:8080")
    pool.report_failure("socks5h://u:p@host2:1080")
    assert pool.next_proxy() is None

    class _Resp:
        def __init__(
            self,
            status_code: int,
            text: str = "",
            url: str = "",
            location: str = "",
            content: bytes = b"",
            content_type: str = "",
        ) -> None:
            self.status_code = status_code
            self.text = text
            self.url = url
            self.content = content
            self.headers: dict[str, str] = {}
            if location:
                self.headers["location"] = location
            if content_type:
                self.headers["content-type"] = content_type

    ig_live = '<meta property="og:title" content="Direct IG (@igok)"><meta property="og:image" content="https://cdn.ig/1.jpg">'
    tt_live = '<meta property="og:title" content="Direct TT on TikTok">'
    fb_prof = '<meta property="og:title" content="Direct FB"><meta property="og:image" content="https://scontent.xx.fbcdn.net/a.jpg">'
    sess = _FakeSession(
        [
            RuntimeError("dead proxy 1"),
            _Resp(200, text=ig_live, url="https://www.instagram.com/igok/"),
            _Resp(429),
            _Resp(301, location="https://www.tiktok.com/@kadusa38"),
            RuntimeError("dead proxy 2"),
            _Resp(200, text=tt_live),
            _Resp(500),
            _Resp(200, text=fb_prof, url="https://www.facebook.com/profile.php?id=4"),
            RuntimeError("dead proxy 3"),
            _Resp(200, content=b"\xff\xd8\xff\xe0img", content_type="image/jpeg"),
        ]
    )
    checker = CurlCffiFacebookChecker(
        session=sess,  # type: ignore[arg-type]
        proxies=["p1:8080"],
        max_retries=2,
        cache_ttl_seconds=0.0,
    )

    r_ig = await checker.check("igok", platform=Platform.INSTAGRAM)
    assert r_ig.outcome == CheckOutcome.LIVE
    assert sess.calls[0][1]["proxy"] == "http://p1:8080"
    assert "proxy" not in sess.calls[1][1]

    checker._proxy_pool.report_success("http://p1:8080")  # type: ignore[reportPrivateUsage]
    r_tt_uid = await checker.check("7046049655025468417", platform=Platform.TIKTOK)
    assert r_tt_uid.outcome == CheckOutcome.LIVE
    assert sess.calls[2][1]["proxy"] == "http://p1:8080"
    assert "proxy" not in sess.calls[3][1]

    checker._proxy_pool.report_success("http://p1:8080")  # type: ignore[reportPrivateUsage]
    r_tt_user = await checker.check("kadusa38", platform=Platform.TIKTOK)
    assert r_tt_user.outcome == CheckOutcome.LIVE
    assert sess.calls[4][1]["proxy"] == "http://p1:8080"
    assert "proxy" not in sess.calls[5][1]

    checker._proxy_pool.report_success("http://p1:8080")  # type: ignore[reportPrivateUsage]
    prof = await checker.fetch_profile_info("4", platform=Platform.FACEBOOK)
    assert prof == ("Direct FB", "https://scontent.xx.fbcdn.net/a.jpg")
    assert sess.calls[6][1]["proxy"] == "http://p1:8080"
    assert "proxy" not in sess.calls[7][1]

    checker._proxy_pool.report_success("http://p1:8080")  # type: ignore[reportPrivateUsage]
    avt = await checker.fetch_avatar_bytes("https://scontent.xx.fbcdn.net/a.jpg")
    assert avt == b"\xff\xd8\xff\xe0img"
    assert sess.calls[8][1]["proxy"] == "http://p1:8080"
    assert "proxy" not in sess.calls[9][1]
    await checker.close()
