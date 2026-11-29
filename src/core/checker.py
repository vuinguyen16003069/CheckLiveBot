from __future__ import annotations

import asyncio
import contextlib
import html
import logging
import re
import secrets
import time
from collections.abc import Callable, Coroutine, Sequence
from typing import Any, Literal, cast
from urllib.parse import urlparse

from curl_cffi import CurlOpt
from curl_cffi.requests import AsyncSession

from src.core.ports import CheckOutcome, Platform, UidCheckResult

logger = logging.getLogger(__name__)


def _redact_proxy_auth(value: object) -> str:
    return re.sub(r"://[^/\s:@]+:[^/\s@]+@", "://***:***@", str(value))


def _contains_any(text: str, markers: Sequence[str]) -> bool:
    return any(marker in text for marker in markers)


def _is_http_url(value: str) -> bool:
    return value.startswith(("http://", "https://"))


def _clean_handle(value: str) -> str:
    return value.strip().lstrip("@").lower()


def _status(response: Any) -> int:
    return int(getattr(response, "status_code", 200))


def _text(response: Any) -> str:
    return str(getattr(response, "text", "") or "")


def _header(response: Any, name: str) -> str:
    getter = getattr(getattr(response, "headers", None), "get", None)
    return str(getter(name) or "") if callable(getter) else ""


async def _aclose(response: Any) -> None:
    if response is not None and callable(getattr(response, "aclose", None)):
        with contextlib.suppress(Exception):
            await response.aclose()


async def _share[T](
    inflight: dict[tuple[Platform, str], asyncio.Task[T]],
    key: tuple[Platform, str],
    factory: Callable[[], Coroutine[Any, Any, T]],
) -> T:
    task = inflight.get(key)
    if task is None:
        task = asyncio.create_task(factory())
        inflight[key] = task

        def release(done: asyncio.Task[T]) -> None:
            if inflight.get(key) is done:
                del inflight[key]

        task.add_done_callback(release)
    return await asyncio.shield(task)


def _meta_content(body: str, prop: str) -> str | None:
    prop_attr = rf"""property=["']{re.escape(prop)}["']"""
    content_attr = r"""content=(?P<q>["'])(?P<val>[^<>]*?)(?P=q)"""
    for pattern in (
        rf"<meta[^>]+{prop_attr}[^>]+{content_attr}",
        rf"<meta[^>]+{content_attr}[^>]+{prop_attr}",
    ):
        if match := re.search(pattern, body, re.IGNORECASE):
            return html.unescape(match.group("val")).strip()
    return None


class _RetryableCheckError(Exception):
    pass


class _TTLCache[T]:
    def __init__(self, ttl_seconds: float, max_size: int) -> None:
        self._ttl = max(0.0, ttl_seconds)
        self._max_size = max_size
        self._items: dict[tuple[Platform, str], tuple[float, T]] = {}

    def get(self, key: tuple[Platform, str]) -> T | None:
        entry = self._items.get(key)
        if entry is None:
            return None
        expires, value = entry
        if expires <= time.monotonic():
            del self._items[key]
            return None
        return value

    def put(self, key: tuple[Platform, str], value: T) -> None:
        if self._ttl <= 0:
            return
        now = time.monotonic()
        if key not in self._items and len(self._items) >= self._max_size:
            for stale in [k for k, (exp, _) in self._items.items() if exp <= now]:
                del self._items[stale]
            if len(self._items) >= self._max_size:
                self._items.pop(next(iter(self._items)))
        self._items[key] = (now + self._ttl, value)


class ProxyPool:
    def __init__(
        self,
        proxies: Sequence[str] | None = None,
        *,
        base_cooldown_seconds: float = 15.0,
        max_cooldown_seconds: float = 60.0,
    ) -> None:
        normalized: list[str] = []
        seen: set[str] = set()
        for raw in proxies or []:
            item = raw.strip()
            if not item:
                continue
            if "://" not in item:
                item = f"http://{item}"
            if item not in seen:
                seen.add(item)
                normalized.append(item)
        self._proxies = normalized
        self._base_cooldown = max(1.0, base_cooldown_seconds)
        self._max_cooldown = max(self._base_cooldown, max_cooldown_seconds)
        self._cursor = 0
        self._cooldown_until: dict[str, float] = {}
        self._failures: dict[str, int] = {}
        self._last_exhausted_log = float("-inf")

    def _ready_at(self, index: int) -> float:
        return self._cooldown_until.get(self._proxies[index], 0.0)

    def next_proxy(self) -> str | None:
        total = len(self._proxies)
        if total == 0:
            return None

        now = time.monotonic()
        order = [(self._cursor + offset) % total for offset in range(total)]
        chosen = next((i for i in order if self._ready_at(i) <= now), None)
        if chosen is None:
            return None

        self._cursor = (chosen + 1) % total
        return self._proxies[chosen]

    def report_failure(self, proxy: str | None) -> None:
        if not proxy:
            return
        failures = self._failures.get(proxy, 0) + 1
        self._failures[proxy] = failures
        cooldown = min(self._base_cooldown * 2 ** (failures - 1), self._max_cooldown)
        now = time.monotonic()
        self._cooldown_until[proxy] = now + cooldown
        if self.healthy_count() == 0 and now - self._last_exhausted_log >= 60.0:
            self._last_exhausted_log = now
            logger.warning("proxy_pool_exhausted_fallback_direct total=%s", len(self._proxies))

    def report_success(self, proxy: str | None) -> None:
        if not proxy:
            return
        self._failures.pop(proxy, None)
        self._cooldown_until.pop(proxy, None)

    def healthy_count(self) -> int:
        now = time.monotonic()
        return sum(1 for p in self._proxies if self._cooldown_until.get(p, 0.0) <= now)

    def has_healthy_proxy(self) -> bool:
        return self.healthy_count() > 0

    def __len__(self) -> int:
        return len(self._proxies)


class CurlCffiFacebookChecker:
    def __init__(
        self,
        *,
        timeout_seconds: float = 5.0,
        max_retries: int = 2,
        proxies: Sequence[str] | None = None,
        session: AsyncSession[Any] | None = None,
        verify_delay_seconds: float = 0.5,
        max_clients: int = 100,
        cache_ttl_seconds: float = 5.0,
    ) -> None:
        self.timeout = timeout_seconds
        self.connect_timeout = min(2.0, timeout_seconds * 0.5)
        self.max_retries = max(1, max_retries)
        self._verify_delay = max(0.0, verify_delay_seconds)
        self._proxy_pool = ProxyPool(proxies)
        self._owns_session = session is None
        curl_opts = {CurlOpt.IPRESOLVE: 1, CurlOpt.DNS_CACHE_TIMEOUT: 300}
        self.session: AsyncSession[Any] = (
            session
            if session is not None
            else AsyncSession(
                impersonate="chrome",
                max_clients=max(20, max_clients + 25),
                allow_redirects=False,
                discard_cookies=True,
                curl_options=curl_opts,
            )
        )
        self.profile_session: AsyncSession[Any] = (
            session
            if session is not None
            else AsyncSession(
                max_clients=max(10, min(max_clients, 50)),
                allow_redirects=True,
                discard_cookies=True,
                default_headers=False,
                curl_options=curl_opts,
            )
        )
        self.http_sem = asyncio.Semaphore(max(1, max_clients))
        self._inflight: dict[tuple[Platform, str], asyncio.Task[UidCheckResult]] = {}
        self._profile_inflight: dict[
            tuple[Platform, str], asyncio.Task[tuple[str | None, str | None]]
        ] = {}
        self._check_cache = _TTLCache[UidCheckResult](cache_ttl_seconds, 512)
        self._profile_cache = _TTLCache[tuple[str | None, str | None]](30.0, 1024)
        self._rate_limit_until = 0.0
        self._consecutive_rate_limits = 0

    async def __aenter__(self) -> CurlCffiFacebookChecker:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()

    async def close(self) -> None:
        pending: list[asyncio.Task[Any]] = [
            *self._inflight.values(),
            *self._profile_inflight.values(),
        ]
        self._inflight.clear()
        self._profile_inflight.clear()
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        if self._owns_session:
            await self.session.close()
            await self.profile_session.close()

    def proxy_attempts(self) -> int:
        if self.max_retries <= 1 or len(self._proxy_pool) == 0:
            return 1
        return min(self.max_retries + 1, len(self._proxy_pool) + 1)

    def options(
        self,
        *,
        timeout: tuple[float, float] | None = None,
        **extra: Any,
    ) -> tuple[dict[str, Any], str | None]:
        proxy = self._proxy_pool.next_proxy()
        opts: dict[str, Any] = {
            "timeout": timeout or (4.0, max(6.0, self.timeout)),
            **extra,
        }
        if proxy:
            opts["proxy"] = proxy
        return opts, proxy

    def report_proxy(self, proxy: str | None, *, ok: bool) -> None:
        if ok:
            self._proxy_pool.report_success(proxy)
        else:
            self._proxy_pool.report_failure(proxy)

    def fail_check(self, uid: str, proxy: str | None, event: str, exc: Exception) -> UidCheckResult:
        self._proxy_pool.report_failure(proxy)
        error = _redact_proxy_auth(exc)
        logger.warning("%s uid=%s error=%s", event, uid, error)
        return UidCheckResult(uid=uid, outcome=CheckOutcome.ERROR, detail=error)

    def fail_profile(
        self, proxy: str | None, event: str, uid: str, detail: object
    ) -> tuple[str | None, str | None]:
        self._proxy_pool.report_failure(proxy)
        logger.warning("%s uid=%s detail=%s", event, uid, _redact_proxy_auth(detail))
        return None, None

    def remember_profile(
        self, platform: Platform, uid: str, name: str | None, avatar: str | None
    ) -> None:
        if name or avatar:
            self._profile_cache.put((platform, uid), (name, avatar))

    def cached_profile(self, platform: Platform, uid: str) -> tuple[str | None, str | None] | None:
        return self._profile_cache.get((platform, uid))

    async def check(self, uid: str, *, platform: Platform = Platform.FACEBOOK) -> UidCheckResult:
        key = (platform, uid)
        if (cached := self._check_cache.get(key)) is not None:
            return cached
        result = await _share(self._inflight, key, lambda: self._dispatch_check(uid, platform))
        if result.outcome != CheckOutcome.ERROR:
            self._check_cache.put(key, result)
        return result

    async def verify_live(
        self, uid: str, *, platform: Platform = Platform.FACEBOOK
    ) -> UidCheckResult:
        await asyncio.sleep(self._verify_delay)
        result = await self._dispatch_check(uid, platform)
        if result.outcome != CheckOutcome.ERROR:
            self._check_cache.put((platform, uid), result)
        return result

    async def fetch_profile_info(
        self, uid: str, *, platform: Platform = Platform.FACEBOOK
    ) -> tuple[str | None, str | None]:
        key = (platform, uid)
        if (cached := self._profile_cache.get(key)) is not None:
            return cached
        return await _share(
            self._profile_inflight, key, lambda: self._dispatch_profile(uid, platform)
        )

    async def fetch_avatar_bytes(self, url: str) -> bytes | None:
        if not _is_http_url(url):
            return None

        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
            "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
        }
        for _ in range(self.proxy_attempts()):
            opts, proxy = self.options(allow_redirects=True, headers=headers)
            try:
                async with self.http_sem:
                    response: Any = await self.profile_session.get(url, **opts)

                status = _status(response)
                if status != 200:
                    self._proxy_pool.report_failure(proxy)
                    logger.warning("fb_avatar_rejected reason=%s", f"status={status}")
                    if proxy is None:
                        return None
                    continue

                content_type = _header(response, "content-type").lower()
                if content_type and not content_type.startswith("image/"):
                    self._proxy_pool.report_failure(proxy)
                    logger.warning("fb_avatar_rejected reason=%s", f"content_type={content_type}")
                    if proxy is None:
                        return None
                    continue

                content = getattr(response, "content", b"")
                if not isinstance(content, (bytes, bytearray)) or not (
                    0 < len(content) <= 5 * 1024 * 1024
                ):
                    return None

                if bytes(content[:32]).lstrip().lower().startswith((b"<html", b"<!doctype")):
                    self._proxy_pool.report_failure(proxy)
                    logger.warning("fb_avatar_rejected reason=%s", "html_payload")
                    if proxy is None:
                        return None
                    continue

                self._proxy_pool.report_success(proxy)
                return bytes(content)
            except Exception as exc:
                self._proxy_pool.report_failure(proxy)
                logger.warning("fb_avatar_download_failed error=%s", _redact_proxy_auth(exc))
                if proxy is None:
                    return None
        return None

    async def resolve_uid_from_url(self, url: str) -> str | None:
        return cast(str | None, await _fb_check(self, url, mode="resolve"))

    async def _fetch_graph_once(self, url: str) -> tuple[CheckOutcome, str | None]:
        def note_rate_limit() -> None:
            if self._proxy_pool.has_healthy_proxy():
                return
            self._consecutive_rate_limits += 1
            if self._consecutive_rate_limits >= 3:
                pause = min(0.5 * 2 ** (self._consecutive_rate_limits - 3), 2.0)
                jitter = 0.6 + secrets.randbelow(801) / 1000
                self._rate_limit_until = max(
                    self._rate_limit_until, time.monotonic() + pause * jitter
                )

        if (wait := self._rate_limit_until - time.monotonic()) > 0:
            await asyncio.sleep(wait)

        opts, proxy = self.options(timeout=(self.connect_timeout, self.timeout))
        try:
            async with self.http_sem:
                response: Any = await self.session.get(url, **opts)
        except Exception as exc:
            self._proxy_pool.report_failure(proxy)
            raise _RetryableCheckError(f"request_failed: {_redact_proxy_auth(exc)}") from exc

        status = _status(response)
        if status in (403, 429) or status >= 500 or 300 <= status < 400:
            self._proxy_pool.report_failure(proxy)
            if status == 429:
                note_rate_limit()
            raise _RetryableCheckError(f"http_{status}")

        try:
            payload: Any = response.json()
        except Exception as exc:
            if status == 404:
                self._proxy_pool.report_success(proxy)
                self._consecutive_rate_limits = 0
                return CheckOutcome.DIE, "http_404"
            self._proxy_pool.report_failure(proxy)
            raise _RetryableCheckError(f"invalid_json_http_{status}") from exc

        outcome, detail = parse_graph_picture_payload(payload, status)
        if outcome == CheckOutcome.ERROR and detail and detail.startswith("graph_transient_"):
            self._proxy_pool.report_failure(proxy)
            note_rate_limit()
            raise _RetryableCheckError(detail)

        self._proxy_pool.report_success(proxy)
        self._consecutive_rate_limits = 0
        return outcome, detail

    async def fetch_graph_once(self, url: str) -> tuple[CheckOutcome, str | None]:
        return await self._fetch_graph_once(url)

    @staticmethod
    async def _read_head(response: Any) -> str:
        if not callable(getattr(response, "aiter_content", None)):
            text = getattr(response, "text", "")
            return text if isinstance(text, str) else ""

        buf = bytearray()
        async for chunk in response.aiter_content():
            buf.extend(chunk)
            if b"</head>" in buf or b"</HEAD>" in buf or len(buf) >= 262_144:
                break
            image_idx = max(buf.rfind(b'og:image"'), buf.rfind(b"og:image'"))
            title_idx = max(buf.rfind(b'og:title"'), buf.rfind(b"og:title'"))
            if image_idx != -1 and title_idx != -1 and b">" in buf[max(image_idx, title_idx) :]:
                break
        return buf.decode("utf-8", errors="ignore")

    async def read_head(self, response: Any) -> str:
        return await self._read_head(response)

    async def _dispatch_check(self, uid: str, platform: Platform) -> UidCheckResult:
        if platform == Platform.INSTAGRAM:
            return await _ig_check(self, uid)
        if platform == Platform.TIKTOK:
            return await _tt_check(self, uid)
        return cast(UidCheckResult, await _fb_check(self, uid))

    async def _dispatch_profile(
        self, uid: str, platform: Platform
    ) -> tuple[str | None, str | None]:
        if platform == Platform.INSTAGRAM:
            handle = _clean_handle(uid)
            await _ig_check(self, handle)
            return self.cached_profile(Platform.INSTAGRAM, handle) or (None, None)
        if platform == Platform.TIKTOK:
            res = await _tt_check(self, uid, fetch_profile=True)
            return (
                self.cached_profile(Platform.TIKTOK, uid)
                or self.cached_profile(Platform.TIKTOK, _clean_handle(uid))
                or (self.cached_profile(Platform.TIKTOK, res.username) if res.username else None)
                or (None, None)
            )
        return cast(tuple[str | None, str | None], await _fb_check(self, uid, mode="profile"))


def _is_allowed_fb_url(url: str) -> bool:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    return parsed.scheme.lower() in ("http", "https") and any(
        host == base or host.endswith(f".{base}") for base in ("facebook.com", "fb.com", "fb.watch")
    )


def parse_graph_picture_payload(
    payload: Any,
    status_code: int = 200,
) -> tuple[CheckOutcome, str | None]:
    if not isinstance(payload, dict):
        return CheckOutcome.ERROR, f"unexpected_payload_http_{status_code}"

    body = cast(dict[str, Any], payload)
    if "error" in body:
        error_raw = body["error"]
        if isinstance(error_raw, dict):
            error = cast(dict[str, Any], error_raw)
            code: Any = error.get("code")
            if error.get("is_transient") or (
                type(code) is int and code in {1, 2, 4, 17, 32, 341, 613}
            ):
                return CheckOutcome.ERROR, f"graph_transient_{code}"
        return CheckOutcome.DIE, "graph_error"

    data_raw = body.get("data")
    if not isinstance(data_raw, dict):
        return CheckOutcome.DIE, f"no_data_http_{status_code}"

    data = cast(dict[str, Any], data_raw)
    height: Any = data.get("height")
    width: Any = data.get("width")
    url: Any = data.get("url")
    if not (
        type(height) is int
        and height > 0
        and type(width) is int
        and width > 0
        and isinstance(url, str)
        and url.strip()
    ):
        return CheckOutcome.DIE, "missing_avatar_dimensions"

    if data.get("is_silhouette") and _contains_any(
        url.lower(), ("static.xx.fbcdn.net", "/rsrc.php/", "c5yt7c_3z_g")
    ):
        return CheckOutcome.DIE, "silhouette_placeholder"

    return CheckOutcome.LIVE, None


def parse_public_profile_html(body: str) -> tuple[str | None, str | None]:
    candidate = _meta_content(body, "og:title")
    if candidate is None:
        match = re.search(r"<title[^>]*>(.*?)</title>", body, re.IGNORECASE | re.DOTALL)
        candidate = html.unescape(match.group(1)).strip() if match else ""
        for suffix in (
            " - Trang chủ | Facebook",
            " - Home | Facebook",
            " | Facebook",
            " - Facebook",
            " • Facebook",
            " (@",
        ):
            if suffix in candidate:
                candidate = candidate.split(suffix, 1)[0].strip()

    name = (
        candidate
        if candidate
        and candidate.lower()
        not in {
            "facebook",
            "log in or sign up",
            "log in to facebook",
            "log into facebook",
            "facebook - log in or sign up",
            "đăng nhập facebook",
            "đăng nhập hoặc đăng ký",
            "facebook - đăng nhập hoặc đăng ký",
            "error",
            "lỗi",
            "page not found",
            "content not found",
            "không tìm thấy trang",
            "checkpoint",
            "security check",
        }
        else None
    )

    image = _meta_content(body, "og:image")
    avatar = (
        image
        if image
        and _is_http_url(image)
        and not _contains_any(
            image.lower(),
            (
                "static.xx.fbcdn.net",
                "/rsrc.php/",
                "c5yt7c_3z_g",
                "fb_icon",
                "facebook_icon",
                "fb_logo",
            ),
        )
        else None
    )
    return name, avatar


async def _fb_check(
    checker: CurlCffiFacebookChecker,
    target: str,
    *,
    mode: Literal["check", "profile", "resolve"] = "check",
) -> UidCheckResult | tuple[str | None, str | None] | str | None:
    if mode == "profile":
        url = f"https://www.facebook.com/profile.php?id={target}"
        headers = {
            "User-Agent": "WhatsApp/2.23.20.0",
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": "en-US,en;q=0.9",
        }
        for _ in range(checker.proxy_attempts()):
            opts, proxy = checker.options(allow_redirects=True, stream=True, headers=headers)
            response: Any = None
            try:
                async with checker.http_sem:
                    response = await checker.profile_session.get(url, **opts)
                    status = _status(response)
                    final_url = str(getattr(response, "url", url) or url)

                    if status >= 400:
                        checker.fail_profile(proxy, "fb_profile_info_http_error", target, status)
                        if proxy is None:
                            return None, None
                        continue
                    if _contains_any(
                        final_url.lower(),
                        ("/login", "/checkpoint", "/recover/", "login.php", "unsupportedbrowser"),
                    ):
                        checker.fail_profile(proxy, "fb_profile_info_login_wall", target, final_url)
                        if proxy is None:
                            return None, None
                        continue

                    body = await checker.read_head(response)

                name, avatar = parse_public_profile_html(body) if body else (None, None)
                if name is None and avatar is None:
                    logger.warning(
                        "fb_profile_info_empty uid=%s status=%s final_url=%s",
                        target,
                        status,
                        final_url,
                    )
                    return None, None

                checker.report_proxy(proxy, ok=True)
                return name, avatar
            except Exception as exc:
                checker.fail_profile(proxy, "fb_profile_info_failed", target, exc)
                if proxy is None:
                    return None, None
            finally:
                await _aclose(response)
        return None, None

    if mode == "resolve":
        if not _is_allowed_fb_url(target):
            return None

        headers = {
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": "en-US,en;q=0.9",
            "Sec-Fetch-Dest": "document",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Site": "none",
        }
        uid_patterns = (
            r"fb://profile/([1-9]\d{0,19})",
            r'"userID"\s*:\s*"([1-9]\d{0,19})"',
            r'"selectedID"\s*:\s*"([1-9]\d{0,19})"',
            r'"entity_id"\s*:\s*"([1-9]\d{0,19})"',
        )

        def find_uid(text: str) -> str | None:
            return next((m.group(1) for p in uid_patterns if (m := re.search(p, text))), None)

        for _ in range(checker.proxy_attempts()):
            opts, proxy = checker.options(
                allow_redirects=True, max_redirects=5, stream=True, headers=headers
            )
            response = None
            try:
                async with checker.http_sem:
                    response = await checker.session.get(target, **opts)

                    final_url = str(getattr(response, "url", "") or "")
                    match = (
                        re.search(
                            r"(?:profile\.php\?[^#\s]*\bid=|facebook\.com/|fb\.com/)([1-9]\d{0,19})(?:[/?#&]|$)",
                            final_url,
                            re.IGNORECASE,
                        )
                        if final_url
                        else None
                    )
                    if match:
                        checker.report_proxy(proxy, ok=True)
                        return match.group(1)

                    if _status(response) >= 400:
                        checker.report_proxy(proxy, ok=False)
                        if proxy is None:
                            return None
                        continue

                    uid: str | None = None
                    if not callable(getattr(response, "aiter_content", None)):
                        raw_text = getattr(response, "text", "")
                        uid = find_uid(raw_text) if isinstance(raw_text, str) else None
                    else:
                        buf = bytearray()
                        async for chunk in response.aiter_content():
                            buf.extend(chunk)
                            if found := find_uid(
                                buf[-(len(chunk) + 64) :].decode("utf-8", errors="ignore")
                            ):
                                uid = found
                                break
                            if len(buf) >= 524_288:
                                break

                if uid:
                    checker.report_proxy(proxy, ok=True)
                return uid
            except Exception as exc:
                checker.report_proxy(proxy, ok=False)
                logger.warning(
                    "fb_resolve_uid_failed url=%s error=%s", target, _redact_proxy_auth(exc)
                )
                if proxy is None:
                    return None
            finally:
                await _aclose(response)
        return None

    url = f"https://graph.facebook.com/{target}/picture?type=normal&redirect=false"
    last_error: _RetryableCheckError | None = None

    for attempt in range(checker.max_retries):
        try:
            outcome, detail = await checker.fetch_graph_once(url)
        except _RetryableCheckError as exc:
            last_error = exc
            if attempt + 1 < checker.max_retries:
                backoff = min(0.2 * 2**attempt, 1.0)
                await asyncio.sleep(backoff * (0.5 + secrets.randbelow(501) / 1000))
        except Exception as exc:
            logger.warning("fb_check_unexpected_error uid=%s error=%s", target, exc)
            return UidCheckResult(uid=target, outcome=CheckOutcome.ERROR, detail=str(exc))
        else:
            return UidCheckResult(uid=target, outcome=outcome, detail=detail)

    logger.warning("fb_check_retry_exhausted uid=%s error=%s", target, last_error)
    return UidCheckResult(uid=target, outcome=CheckOutcome.ERROR, detail=str(last_error))


async def _ig_check(checker: CurlCffiFacebookChecker, username: str) -> UidCheckResult:
    clean = _clean_handle(username)
    url = f"https://www.instagram.com/{clean}/"
    headers = {
        "User-Agent": "WhatsApp/2.23.20.0",
        "Accept": "text/html,application/xhtml+xml",
        "Accept-Language": "en-US,en;q=0.9",
    }
    last_result = UidCheckResult(uid=clean, outcome=CheckOutcome.ERROR, detail="ig_retry_exhausted")

    for _ in range(checker.proxy_attempts()):
        opts, proxy = checker.options(allow_redirects=True, stream=True, headers=headers)
        response: Any = None
        try:
            async with checker.http_sem:
                response = await checker.profile_session.get(url, **opts)
                status = _status(response)
                final_url = str(getattr(response, "url", url) or url)
                body = await checker.read_head(response) if status == 200 else ""
        except Exception as exc:
            last_result = checker.fail_check(clean, proxy, "ig_check_failed", exc)
            if proxy is None:
                return last_result
            continue
        finally:
            await _aclose(response)

        outcome: CheckOutcome
        detail: str | None
        name: str | None = None
        avatar: str | None = None
        profile_id = ""

        if status == 404:
            outcome, detail = CheckOutcome.DIE, "ig_http_404"
        elif status != 200:
            outcome, detail = CheckOutcome.ERROR, f"ig_http_{status}"
        elif _contains_any(final_url.lower(), ("/accounts/login", "/challenge/", "/checkpoint")):
            outcome, detail = CheckOutcome.ERROR, "ig_login_wall"
        else:
            og_title = _meta_content(body, "og:title")
            if not og_title:
                outcome, detail = CheckOutcome.DIE, "ig_no_og_title"
            elif og_title.lower().strip() in {
                "instagram",
                "login • instagram",
                "log in • instagram",
            }:
                outcome, detail = CheckOutcome.ERROR, "ig_login_title"
            else:
                outcome, detail = CheckOutcome.LIVE, None
                display_name = og_title.split(" (@", 1)[0].strip()
                name = (
                    f"@{clean}"
                    if not display_name or display_name.lower() == "instagram"
                    else display_name
                )
                og_image = _meta_content(body, "og:image")
                avatar = og_image if og_image and _is_http_url(og_image) else None
                profile_id = next(
                    (
                        m.group(1)
                        for pattern in (r'"profile_id"\s*:\s*"(\d+)"', r"profilePage_(\d+)")
                        if (m := re.search(pattern, body))
                    ),
                    "",
                )

        checker.report_proxy(proxy, ok=outcome != CheckOutcome.ERROR)
        if outcome == CheckOutcome.ERROR:
            logger.warning(
                "ig_check_error user=%s status=%s detail=%s final_url=%s",
                clean,
                status,
                detail,
                final_url,
            )
            last_result = UidCheckResult(
                uid=clean, outcome=outcome, detail=detail, username=clean, platform_uid=profile_id
            )
            if proxy is None:
                return last_result
            continue

        if outcome == CheckOutcome.LIVE:
            checker.remember_profile(Platform.INSTAGRAM, clean, name, avatar)
        return UidCheckResult(
            uid=clean, outcome=outcome, detail=detail, username=clean, platform_uid=profile_id
        )

    return last_result


async def _tt_check(
    checker: CurlCffiFacebookChecker,
    identifier: str,
    *,
    fetch_profile: bool = False,
) -> UidCheckResult:
    clean = _clean_handle(identifier)
    handle = clean

    if clean.isdigit():
        url = f"https://www.tiktok.com/share/user/{clean}"
        uid_result = UidCheckResult(
            uid=clean, outcome=CheckOutcome.ERROR, detail="tt_retry_exhausted", platform_uid=clean
        )
        resolved_handle = ""
        for _ in range(checker.proxy_attempts()):
            opts, proxy = checker.options(
                allow_redirects=False, headers={"User-Agent": "WhatsApp/2.23.20.0"}
            )
            try:
                async with checker.http_sem:
                    response: Any = await checker.profile_session.get(url, **opts)
                status = _status(response)
                location = _header(response, "location")
            except Exception as exc:
                uid_result = checker.fail_check(clean, proxy, "tt_uid_check_failed", exc)
                if proxy is None:
                    return uid_result
                continue

            outcome: CheckOutcome
            detail: str | None
            resolved_handle = ""
            if status in (403, 429) or status >= 500:
                outcome, detail = CheckOutcome.ERROR, f"tt_http_{status}"
            elif status in (301, 302, 307, 308) and location:
                if "/404" in location.lower():
                    outcome, detail = CheckOutcome.DIE, "tt_redirect_404"
                elif match := re.search(
                    r"tiktok\.com/@([A-Za-z0-9._]{2,24})(?:[/?#]|$)", location, re.IGNORECASE
                ):
                    outcome, detail, resolved_handle = (
                        CheckOutcome.LIVE,
                        None,
                        match.group(1).lower(),
                    )
                else:
                    outcome, detail = CheckOutcome.ERROR, f"tt_unexpected_{status}"
            elif status == 404:
                outcome, detail = CheckOutcome.DIE, "tt_http_404"
            else:
                outcome, detail = CheckOutcome.ERROR, f"tt_unexpected_{status}"

            checker.report_proxy(proxy, ok=outcome != CheckOutcome.ERROR)
            uid_result = UidCheckResult(
                uid=clean,
                outcome=outcome,
                detail=detail,
                username=resolved_handle,
                platform_uid=clean,
            )
            if outcome == CheckOutcome.ERROR:
                logger.warning(
                    "tt_uid_check_error uid=%s status=%s detail=%s", clean, status, detail
                )
                if proxy is None:
                    return uid_result
                continue
            break

        if not fetch_profile or uid_result.outcome != CheckOutcome.LIVE or not resolved_handle:
            return uid_result
        handle = resolved_handle

    url = f"https://www.tiktok.com/@{handle}"
    user_headers = {"User-Agent": "WhatsApp/2.23.20.0", "Accept-Language": "en-US,en;q=0.9"}
    user_result = UidCheckResult(
        uid=handle,
        outcome=CheckOutcome.ERROR,
        detail="tt_retry_exhausted",
        username=handle,
        platform_uid=clean if clean.isdigit() else "",
    )
    for _ in range(checker.proxy_attempts()):
        opts, proxy = checker.options(allow_redirects=True, headers=user_headers)
        try:
            async with checker.http_sem:
                response = await checker.profile_session.get(url, **opts)
            status = _status(response)
            body = _text(response)
        except Exception as exc:
            user_result = checker.fail_check(handle, proxy, "tt_user_check_failed", exc)
            if proxy is None:
                return user_result
            continue

        name: str | None = None
        avatar: str | None = None
        tt_uid = ""
        if status == 404:
            outcome, detail = CheckOutcome.DIE, "tt_http_404"
        elif status != 200:
            outcome, detail = CheckOutcome.ERROR, f"tt_http_{status}"
        else:
            og_title = _meta_content(body, "og:title")
            if not og_title:
                outcome, detail = CheckOutcome.ERROR, "tt_missing_og_title"
            elif og_title.strip().lower().startswith("visit tiktok to discover"):
                outcome, detail = CheckOutcome.DIE, "tt_not_found_title"
            else:
                outcome, detail = CheckOutcome.LIVE, None
                name = (
                    re.sub(r"\s+on\s+TikTok\s*$", "", og_title, flags=re.IGNORECASE).strip()
                    or f"@{handle}"
                )
                og_image = _meta_content(body, "og:image")
                avatar = (
                    og_image
                    if og_image
                    and _is_http_url(og_image)
                    and "ibytedtos.com" not in og_image.lower()
                    else None
                )
                uid_match = re.search(r"snssdk\d+://user/profile/(\d+)", body)
                tt_uid = uid_match.group(1) if uid_match else ""

        checker.report_proxy(proxy, ok=outcome != CheckOutcome.ERROR)
        user_result = UidCheckResult(
            uid=handle,
            outcome=outcome,
            detail=detail,
            username=handle,
            platform_uid=tt_uid or (clean if clean.isdigit() else ""),
        )
        if outcome == CheckOutcome.ERROR:
            logger.warning(
                "tt_user_check_error user=%s status=%s detail=%s", handle, status, detail
            )
            if proxy is None:
                return user_result
            continue

        if outcome == CheckOutcome.LIVE:
            for key in {handle, tt_uid, clean}:
                if key:
                    checker.remember_profile(Platform.TIKTOK, key, name, avatar)
        return user_result

    return user_result
