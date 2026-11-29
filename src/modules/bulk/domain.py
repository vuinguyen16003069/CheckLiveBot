from __future__ import annotations

import html
import re
from collections.abc import Sequence

from pydantic import BaseModel

from src.core.ports import CheckOutcome, Platform, canonical_target_key, platform_label


class BulkSummary(BaseModel):
    job_id: str
    total: int
    live: int
    die: int
    error: int
    elapsed_seconds: float
    truncated: int = 0


def _is_ig_reserved(user: str) -> bool:
    return user in {
        "p",
        "reel",
        "reels",
        "stories",
        "explore",
        "accounts",
        "direct",
        "about",
        "legal",
        "developer",
        "developers",
        "tv",
        "api",
        "web",
        "static",
        "ad_tools",
    }


def extract_fb_url(raw: str) -> str | None:
    text = raw.strip()
    if not text or "\n" in text or " " in text:
        return None
    match = re.match(
        r"^(?:https?://)?(?:(?:www|m|mbasic|web)\.)?(?:facebook|fb)\.com/([^\s?#]+)",
        text,
        re.IGNORECASE,
    )
    if not match:
        return None
    first_segment = match.group(1).strip("/").split("/", 1)[0].lower()
    if not first_segment or first_segment in {
        "login",
        "groups",
        "watch",
        "marketplace",
        "events",
        "gaming",
        "reel",
        "reels",
        "stories",
        "photo",
        "photo.php",
        "videos",
        "sharer",
        "sharer.php",
        "help",
        "settings",
        "pages",
        "hashtag",
        "search",
    }:
        return None
    return text if text.lower().startswith(("http://", "https://")) else f"https://{text}"


def _is_tiktok_snowflake_uid(value: str) -> bool:
    return len(value) == 19 and value[0] in ("6", "7", "8") and value.isascii() and value.isdigit()


def _is_possible_ig_numeric_uid(value: str) -> bool:
    return (
        10 <= len(value) <= 11
        and value.isascii()
        and value.isdigit()
        and value[0] != "0"
        and not value.startswith(("1000", "2053"))
    )


def extract_ig_numeric_prefix(raw: str) -> str | None:
    match = re.match(r"^ig:@?([1-9]\d{4,19})$", raw.strip(), re.IGNORECASE)
    return match.group(1) if match else None


def extract_ambiguous_handle(raw: str) -> str | None:
    match = re.match(r"^@([A-Za-z0-9._]{2,30})$", raw.strip())
    if not match:
        return None
    handle = match.group(1).lower()
    if handle.isdigit() or _is_ig_reserved(handle):
        return None
    return handle


def extract_uid(raw: str) -> str | None:
    text = raw.strip()
    if not text:
        return None
    if text.isascii() and text.isdigit():
        return text if len(text) <= 20 and text[0] != "0" else None
    for pattern in (
        r"(?:profile\.php\?[^#\s]*\bid=)([1-9]\d{0,19})",
        r"(?:(?:facebook|fb)\.com/people/[^/?#\s]+/)([1-9]\d{0,19})(?:[/?#\s]|$)",
        r"(?:https?://)?(?:(?:www|m|mbasic|web)\.)?(?:facebook|fb)\.com/([1-9]\d{0,19})(?:[/?#\s]|$)",
    ):
        if match := re.search(pattern, text, re.IGNORECASE):
            return match.group(1)
    return None


def extract_target(raw: str) -> tuple[Platform, str] | None:
    text = raw.strip()
    if not text:
        return None

    if match := re.match(r"^fb:([1-9]\d{0,19})$", text, re.IGNORECASE):
        return Platform.FACEBOOK, match.group(1)
    if match := re.match(r"^ig:@?([A-Za-z0-9._]{1,30})$", text, re.IGNORECASE):
        user = match.group(1).lower()
        if user.isdigit() or _is_ig_reserved(user):
            return None
        return Platform.INSTAGRAM, user
    if match := re.match(r"^tt:@?([A-Za-z0-9._]{2,24}|[1-9]\d{4,19})$", text, re.IGNORECASE):
        ident = match.group(1)
        return Platform.TIKTOK, ident if ident.isdigit() else ident.lower()

    if match := re.match(
        r"^(?:https?://)?(?:www\.|m\.)?(?:instagram\.com|instagr\.am)/([A-Za-z0-9._]{1,30})(?:[/?#].*)?$",
        text,
        re.IGNORECASE,
    ):
        user = match.group(1).lower()
        if _is_ig_reserved(user):
            return None
        return Platform.INSTAGRAM, user

    if match := re.match(
        r"^(?:https?://)?(?:www\.|m\.)?tiktok\.com/@([A-Za-z0-9._]{2,24})(?:[/?#].*)?$",
        text,
        re.IGNORECASE,
    ):
        return Platform.TIKTOK, match.group(1).lower()
    if match := re.match(
        r"^(?:https?://)?(?:www\.|m\.)?tiktok\.com/share/user/([1-9]\d{4,19})(?:[/?#].*)?$",
        text,
        re.IGNORECASE,
    ):
        return Platform.TIKTOK, match.group(1)

    if _is_tiktok_snowflake_uid(text):
        return Platform.TIKTOK, text

    uid = extract_uid(text)
    if uid:
        return Platform.FACEBOOK, uid
    return None


def extract_targets_from_text(
    text: str, max_uids: int = 50000
) -> tuple[list[tuple[Platform, str]], int, int]:
    seen: set[str] = set()
    targets: list[tuple[Platform, str]] = []
    skipped = 0
    truncated = 0
    uid_token_re = re.compile(r"\b([1-9]\d{4,19})\b")
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if len(targets) >= max_uids:
            truncated += 1
            continue
        target = extract_target(stripped)
        if target is None:
            token_match = uid_token_re.search(stripped)
            if token_match:
                tok = token_match.group(1)
                target = (
                    Platform.TIKTOK if _is_tiktok_snowflake_uid(tok) else Platform.FACEBOOK,
                    tok,
                )
        if target is None:
            skipped += 1
            continue
        key = canonical_target_key(*target)
        if key in seen:
            skipped += 1
            continue
        seen.add(key)
        targets.append(target)
    return targets, skipped, truncated


def extract_uids_from_text(text: str, max_uids: int = 50000) -> tuple[list[str], int, int]:
    """Extract deduplicated canonical target keys preserving order."""
    targets, skipped, truncated = extract_targets_from_text(text, max_uids=max_uids)
    return [canonical_target_key(p, ident) for p, ident in targets], skipped, truncated


def render_progress_bar(done: int, total: int, width: int = 12) -> str:
    if total <= 0:
        return "[" + "░" * width + "] 0%"
    ratio = min(max(done / total, 0.0), 1.0)
    filled = round(ratio * width)
    percent = int(ratio * 100)
    return f"[{'█' * filled}{'░' * (width - filled)}] {percent}%"


def format_bulk_progress(
    job_id: str,
    done: int,
    total: int,
    live: int,
    die: int,
    error: int,
    elapsed_seconds: float = 0.0,
) -> str:
    bar = render_progress_bar(done, total)
    speed_line = ""
    if done > 0 and elapsed_seconds >= 0.2:
        rate = done / elapsed_seconds
        remaining = max(0, total - done)
        eta_sec = int(remaining / rate) if rate > 0 else 0
        eta_text = f"{eta_sec // 60}m{eta_sec % 60:02d}s" if eta_sec >= 60 else f"{eta_sec}s"
        speed_line = f"\n⚡ <b>{rate:,.0f} UID/s</b> | ⏳ ETA ~<b>{eta_text}</b>"
    return (
        f"⚙️ <b>Đang kiểm tra hàng loạt</b> (<code>#{html.escape(job_id)}</code>)\n\n"
        f"<code>{bar}</code> ({done:,}/{total:,})\n"
        f"✅ LIVE: <b>{live:,}</b> | ❌ DIE: <b>{die:,}</b> | ⚠️ Lỗi: <b>{error:,}</b>"
        f"{speed_line}"
    )


def format_bulk_summary(summary: BulkSummary) -> str:
    truncated_line = (
        f"\n• ⚠️ Đã cắt bớt: <b>{summary.truncated:,}</b> dòng vượt giới hạn"
        if summary.truncated > 0
        else ""
    )
    return (
        f"🏁 <b>Hoàn tất kiểm tra hàng loạt</b> (<code>#{html.escape(summary.job_id)}</code>)\n\n"
        f"• Tổng UID: <b>{summary.total:,}</b>\n"
        f"• ✅ LIVE: <b>{summary.live:,}</b>\n"
        f"• ❌ DIE: <b>{summary.die:,}</b>\n"
        f"• ⚠️ Lỗi: <b>{summary.error:,}</b>\n"
        f"• ⏱ Thời gian: <b>{summary.elapsed_seconds:.1f}s</b>"
        f"{truncated_line}"
    )


def format_single_check(
    uid: str,
    outcome: CheckOutcome,
    *,
    fb_name: str | None = None,
    platform: Platform = Platform.FACEBOOK,
    username: str = "",
    platform_uid: str = "",
) -> str:
    label = platform_label(platform)
    uid_html = f"<code>{html.escape(uid)}</code>"
    id_line = uid_html
    if platform == Platform.INSTAGRAM:
        handle = f"@{html.escape((username or uid).lstrip('@'))}"
        id_line = (
            f"{handle} · UID <code>{html.escape(platform_uid)}</code>" if platform_uid else handle
        )
    elif platform == Platform.TIKTOK:
        if username and platform_uid:
            id_line = f"@{html.escape(username.lstrip('@'))} · UID <code>{html.escape(platform_uid)}</code>"
        elif username:
            id_line = f"@{html.escape(username.lstrip('@'))}"
        else:
            id_line = f"UID {uid_html}"
    else:
        id_line = f"UID {uid_html}"

    if outcome == CheckOutcome.LIVE:
        status_line = f"✅ <b>{id_line}</b> - <b>LIVE</b>"
        name_display = html.escape(fb_name) if fb_name else "Không công khai"
        return f"🔎 <b>Kiểm tra nhanh {label}</b>\n\n{status_line}\n👤 <b>Tên {label}:</b> {name_display}"
    if outcome == CheckOutcome.DIE:
        hint = (
            "\n💡 <i>Nếu đây là UID Instagram: IG không hỗ trợ check bằng số, "
            "hãy gửi <code>@username</code> hoặc link Instagram.</i>"
            if platform == Platform.FACEBOOK and _is_possible_ig_numeric_uid(uid)
            else ""
        )
        return (
            f"🔎 <b>Kiểm tra nhanh {label}</b>\n\n"
            f"❌ <b>{id_line}</b> - <b>DIE</b>\n"
            f"👤 <b>Tên {label}:</b> UID DIE{hint}"
        )
    return (
        f"🔎 <b>Kiểm tra nhanh {label}</b>\n\n⚠️ <b>{id_line}</b> - <b>LỖI MẠNG / KHÔNG XÁC ĐỊNH</b>"
    )


def build_combined_result_file(
    live_uids: Sequence[str],
    die_uids: Sequence[str],
    error_uids: Sequence[str],
    job_id: str,
) -> tuple[str, bytes]:
    sections: list[str] = []
    if live_uids:
        sections.append(f"=== LIVE ({len(live_uids)}) ===\n" + "\n".join(live_uids))
    if die_uids:
        sections.append(f"=== DIE ({len(die_uids)}) ===\n" + "\n".join(die_uids))
    if error_uids:
        sections.append(f"=== ERROR ({len(error_uids)}) ===\n" + "\n".join(error_uids))
    content = ("\n\n".join(sections) + "\n") if sections else ""
    return f"result_{job_id}.txt", content.encode("utf-8")
