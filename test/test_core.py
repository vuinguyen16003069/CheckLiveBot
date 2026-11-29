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
    assert session.calls[2][1]["proxy"] == "http://p1:8080"
    # Injected session must NOT be closed by context manager
    assert session.closed is False

    # HTTP 404 with non-JSON body returns DIE immediately without retrying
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

    # Token-safe release_lock must NOT delete a lock overwritten by another owner
    await redis.set("test:lock:notify:1", "other-owner-token", ex=60)
    await lock.release_lock("notify:1")
    assert await redis.get("test:lock:notify:1") == "other-owner-token"

    # Unlimited mode (limit=0)
    unlimited = ThrottlingMiddleware(limit_per_minute=0)
    assert all(unlimited.check_rate_limit(1) for _ in range(50))

    # Sliding window expiry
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

    # Middleware __call__ blocks Message & CallbackQuery when rate-limited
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

    # interval_seconds=3 is minimum; override wait_for timeout via immediate stop on 2nd call
    task = asyncio.create_task(run_watcher_loop(_FlakyScanner(), 3, stop_event))  # type: ignore[arg-type]
    await asyncio.wait_for(task, timeout=6.0)
    assert calls == 2


@pytest.mark.asyncio
async def test_proxy_pool_cooldown_and_singleflight_and_transient_retry() -> None:
    # Health-aware ProxyPool skips failing proxy and recovers on success
    pool = ProxyPool(["http://p1:8080", "http://p2:8080"], base_cooldown_seconds=30.0)
    assert pool.next_proxy() == "http://p1:8080"
    pool.report_failure("http://p1:8080")
    assert pool.next_proxy() == "http://p2:8080"
    assert pool.next_proxy() == "http://p2:8080"
    pool.report_success("http://p1:8080")
    assert pool.next_proxy() == "http://p1:8080"

    # Graph transient error (code 4) retries with next proxy instead of false DIE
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

    # Singleflight coalesces concurrent check() calls into 1 HTTP request; verify_live stays independent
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
    # 4 concurrent calls coalesce into 1 HTTP request via singleflight
    batch = await asyncio.gather(*(checker.fetch_profile_info("4") for _ in range(4)))
    assert all(r == ("Mark Zuckerberg", "https://scontent.xx.fbcdn.net/a1.jpg") for r in batch)
    assert sess.calls == 1
    # Subsequent call always fetches fresh from Facebook (no stale cache)
    again = await checker.fetch_profile_info("4")
    assert again == ("Mark Updated", "https://scontent.xx.fbcdn.net/a2.jpg")
    assert sess.calls == 2
    await checker.close()


@pytest.mark.asyncio
async def test_fetch_profile_single_request_no_negative_cache_and_avatar_bytes() -> None:
    # 1. Sends 1 request to www.facebook.com with WhatsApp crawler UA; HTTP>=400/login wall is NOT cached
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

    # 2. fetch_avatar_bytes validates status, content-type, non-HTML payload, and non-empty bytes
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

    # Explicit overrides take priority over os.environ and .env (including lowercase field name)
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

    # Formatters with and without exception info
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

    # Fill > 2048 stale users to trigger opportunistic pruning
    for uid in range(2050):
        assert mw.check_rate_limit(uid) is True
    now_ref[0] += 120.0
    assert mw.check_rate_limit(99999) is True
    assert mw.retry_after_seconds(99999) == 0

    # Event with from_user=None bypasses throttling
    handler = AsyncMock(return_value="passed")
    anon_msg = AsyncMock(spec=Message)
    anon_msg.from_user = None
    assert await mw(handler, anon_msg, {}) == "passed"
    assert handler.await_count == 1


@pytest.mark.asyncio
async def test_checker_stream_head_adaptive_429_redirects_and_profile_edge_cases() -> None:
    # 1. parse_public_profile_html: reversed attr order, <title> fallback, invalid names/images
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

    # 2. Streaming aiter_content stops early at </head> and always calls aclose()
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

    # 3. Profile fetch error returns (None, None) without raising
    err_session = _FakeSession([RuntimeError("profile network down")])
    checker_err = CurlCffiFacebookChecker(
        proxies=["http://p1:8080"],
        session=err_session,  # type: ignore[arg-type]
    )
    assert await checker_err.fetch_profile_info("10002") == (None, None)

    # 4. HTTP 302 redirect is treated as retryable; 429 triggers adaptive rate-limit backoff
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

    # 5. ProxyPool all-cooldown fallback picks earliest-ready proxy and handles None reports
    pool = ProxyPool(["http://p1:8080", "http://p2:8080"], base_cooldown_seconds=30.0)
    assert pool.has_healthy_proxy() is True
    pool.report_failure(None)
    pool.report_success(None)
    pool.report_failure("http://p1:8080")
    pool.report_failure("http://p2:8080")
    assert pool.has_healthy_proxy() is False
    assert pool.next_proxy() == "http://p1:8080"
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
    # 1. _read_head stops early on og:title + og:image before </head> and caps at 256 KB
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

    # 3. fetch_avatar_bytes rejects oversized (>5MB), empty, exceptions, and forwards proxy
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

    # 4. parse_graph_picture_payload non-dict error & _extract_name Vietnamese/English title suffixes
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
    # Apostrophe inside double-quoted og:title must not be truncated
    assert parse_public_profile_html('<meta property="og:title" content="Conan O\'Brien" />') == (
        "Conan O'Brien",
        None,
    )

    # _read_head must NOT stop early on og:image:alt before actual og:image arrives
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

    # 4. resolve_uid_from_url parses fb://profile/<uid> and redirect URLs, and pre-caches profile info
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

    # 5. close() cancels in-flight check & profile tasks cleanly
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

    # 1. Invalid LOG_LEVEL fails fast
    with pytest.raises(ValidationError):
        Settings(bot_token="t", log_level="TRACE")

    # 2. SSRF allowlist & proxy credential redaction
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

    # 3. ThrottlingMiddleware skips normal group chatter, throttles commands in group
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

    # 4. resolve_uid_from_url streams past </head> to extract userID in body when needed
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

    # 1. is_actor_authorized fails closed on missing bot, invalid actor, non-admin, and TelegramAPIError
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

    # 2. ThrottlingMiddleware group filters: .txt doc, reply-to-bot, empty media, and FB hint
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

    # Empty/media-only group message bypasses throttle
    m_empty = _group_msg(user_id=101, text=None)
    assert await mw(handler, m_empty, {}) == "ok"
    assert await mw(handler, m_empty, {}) == "ok"

    # .txt document in group IS throttled
    m_txt = _group_msg(user_id=102, file_name="UIDS.TXT")
    assert await mw(handler, m_txt, {}) == "ok"
    assert await mw(handler, m_txt, {}) is None
    m_txt.answer.assert_awaited_once()

    # Reply to bot in group IS throttled
    m_reply = _group_msg(user_id=103, text="normal reply", reply_is_bot=True)
    assert await mw(handler, m_reply, {}) == "ok"
    assert await mw(handler, m_reply, {}) is None
    m_reply.answer.assert_awaited_once()

    # 3. RedisLock release_lock on unheld key is a safe no-op & concurrent acquire allows only 1 winner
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
    # 1. Streaming response exceeding max_bytes without UID returns None and closes response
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
    # 2. Exception containing proxy credentials is handled cleanly and fails proxy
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

    # 3. _check_direct returns ERROR on unexpected non-retryable exception
    checker._fetch_graph_once = AsyncMock(side_effect=ValueError("unexpected parse bug"))  # type: ignore[method-assign]
    res = await checker.check("100099")
    assert res.outcome == CheckOutcome.ERROR
    assert res.detail == "unexpected parse bug"


@pytest.mark.asyncio
async def test_multi_platform_parsers_and_group_middleware() -> None:
    from src.core.middleware import _is_group_bot_interaction  # type: ignore[reportPrivateUsage]
    from src.core.ports import Platform
    from src.core.redis import create_redis_client

    # 1. Instagram HTML check: LIVE + profile_id + profile cache, DIE, login wall -> ERROR, 429 -> ERROR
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

    # 2. TikTok /share/user/{uid} redirect path (48 B) & WhatsApp-UA HTML path (~6 KB)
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

    # 4. Group middleware recognizes IG & TikTok links and prefixes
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

    # 5. Redis TLS verification defaults to required for rediss://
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
        # Even after Task B replaced the key, Task A's release must NOT delete Task B's lock
        await lock.release_lock("k1")

    ready = asyncio.Event()
    proceed = asyncio.Event()
    ta = asyncio.create_task(task_a(ready, proceed))
    await ready.wait()

    # Simulate TTL expiry and Task B acquiring the same key
    await redis.delete("locktest:lock:k1")
    assert await lock.acquire_lock("k1", ttl_seconds=10) is True
    token_b = await redis.get("locktest:lock:k1")
    assert token_b is not None

    proceed.set()
    await ta
    # Task B's lock must still be intact
    assert await redis.get("locktest:lock:k1") == token_b
    await lock.release_lock("k1")
    assert await redis.get("locktest:lock:k1") is None
    await redis.aclose()
