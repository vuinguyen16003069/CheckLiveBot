from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from enum import StrEnum
from typing import Protocol

from pydantic import BaseModel, Field

# --- [Models & Enums] ---


class Platform(StrEnum):
    FACEBOOK = "FB"
    INSTAGRAM = "IG"
    TIKTOK = "TT"


class CheckOutcome(StrEnum):
    LIVE = "LIVE"
    DIE = "DIE"
    ERROR = "ERROR"


class UidCheckResult(BaseModel):
    uid: str
    outcome: CheckOutcome
    checked_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    detail: str | None = None
    username: str = ""
    platform_uid: str = ""


# --- [Hàm tiện ích] ---


def canonical_target_key(platform: Platform, identifier: str) -> str:
    cleaned = identifier.strip()
    if platform == Platform.FACEBOOK:
        return cleaned
    return f"{platform.value.lower()}:{cleaned.lower()}"


def platform_label(platform: Platform) -> str:
    return {
        Platform.FACEBOOK: "Facebook",
        Platform.INSTAGRAM: "Instagram",
        Platform.TIKTOK: "TikTok",
    }[platform]


def profile_url_for(platform: Platform, identifier: str, username: str = "") -> str:
    if platform == Platform.INSTAGRAM:
        handle = (username or identifier).lstrip("@")
        return f"https://www.instagram.com/{handle}/"
    if platform == Platform.TIKTOK:
        if username:
            return f"https://www.tiktok.com/@{username.lstrip('@')}"
        if identifier.isdigit():
            return f"https://www.tiktok.com/share/user/{identifier}"
        return f"https://www.tiktok.com/@{identifier.lstrip('@')}"
    return f"https://www.facebook.com/profile.php?id={identifier}"


# --- [Hàm chính] ---


class FacebookCheckerPort(Protocol):
    async def check(
        self, uid: str, *, platform: Platform = Platform.FACEBOOK
    ) -> UidCheckResult: ...
    async def verify_live(
        self, uid: str, *, platform: Platform = Platform.FACEBOOK
    ) -> UidCheckResult: ...
    async def fetch_profile_info(
        self, uid: str, *, platform: Platform = Platform.FACEBOOK
    ) -> tuple[str | None, str | None]: ...
    async def fetch_avatar_bytes(self, url: str) -> bytes | None: ...
    async def resolve_uid_from_url(self, url: str) -> str | None: ...
    async def close(self) -> None: ...


class LockPort(Protocol):
    async def acquire_lock(self, key: str, ttl_seconds: int) -> bool: ...
    async def release_lock(self, key: str) -> None: ...


class BulkNotifierPort(Protocol):
    async def update_progress(self, chat_id: int, message_id: int, text: str) -> None: ...
    async def send_bulk_results(
        self,
        chat_id: int,
        caption: str,
        live_uids: Sequence[str],
        die_uids: Sequence[str],
        error_uids: Sequence[str],
        job_id: str,
        status_message_id: int | None = None,
    ) -> None: ...
