from __future__ import annotations

import html
import re
from datetime import UTC, datetime, timedelta, timezone
from enum import StrEnum

from pydantic import BaseModel, Field

from src.core.ports import Platform, canonical_target_key, platform_label, profile_url_for
from src.modules.bulk.domain import extract_target


class WatchStatus(StrEnum):
    DIE = "DIE"
    LIVE = "LIVE"
    DONE = "DONE"
    CANCELLED = "CANCELLED"


class WatchItem(BaseModel):
    id: int
    chat_id: int
    owner_user_id: int
    uid: str
    platform: Platform = Platform.FACEBOOK
    username: str = ""
    platform_uid: str = ""
    fb_name: str = ""
    avatar_url: str = ""
    avatar_file_id: str = ""
    note: str
    price: str
    faq: str = ""
    status: WatchStatus = WatchStatus.DIE
    is_hidden: bool = False
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    last_checked_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    live_detected_at: datetime | None = None
    die_detected_at: datetime | None = None
    completed_at: datetime | None = None

    @property
    def canonical_key(self) -> str:
        return canonical_target_key(self.platform, self.uid)

    @property
    def profile_url(self) -> str:
        return profile_url_for(self.platform, self.uid, self.username)

    @property
    def is_active(self) -> bool:
        return self.status in (WatchStatus.DIE, WatchStatus.LIVE)

    @property
    def last_transition_at(self) -> datetime | None:
        if self.status == WatchStatus.LIVE:
            return self.live_detected_at
        if self.status == WatchStatus.DIE:
            return self.die_detected_at
        candidates = [dt for dt in (self.live_detected_at, self.die_detected_at) if dt is not None]
        return max(candidates) if candidates else None


class WatchStats(BaseModel):
    total: int = 0
    die: int = 0
    live: int = 0
    done: int = 0
    cancelled: int = 0


class ParsedWatchInput(BaseModel):
    uid: str
    platform: Platform = Platform.FACEBOOK
    note: str
    price: str
    faq: str = ""


def normalize_watch_fields(
    note: str,
    price: str,
    faq: str,
    *,
    default_note: str = "Không có ghi chú",
) -> tuple[str, str, str]:
    cleaned_note = note.strip() or default_note
    cleaned_price = price.strip() or "0"
    cleaned_faq = faq.strip()
    if cleaned_faq == "-":
        cleaned_faq = ""
    if len(cleaned_note) > 400:
        raise ValueError("Ghi chú tối đa 400 ký tự.")
    if len(cleaned_price) > 64:
        raise ValueError("Giá tối đa 64 ký tự.")
    if len(cleaned_faq) > 128:
        raise ValueError("FAQ tối đa 128 ký tự.")
    return cleaned_note, cleaned_price, cleaned_faq


def format_duration(start: datetime, end: datetime) -> str:
    seconds = max(0, int((end - start).total_seconds()))
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    chunks: list[str] = []
    if days:
        chunks.append(f"{days} ngày")
    if hours:
        chunks.append(f"{hours} giờ")
    if minutes:
        chunks.append(f"{minutes} phút")
    if not chunks:
        chunks.append(f"{secs} giây")
    return " ".join(chunks)


def _format_price(raw_price: str) -> str:
    cleaned = raw_price.strip()
    if not cleaned:
        return "0đ"
    if cleaned.isdigit():
        num = int(cleaned)
        return f"{num:,}đ".replace(",", ".") if num >= 1000 else f"{num}đ"
    return cleaned


def _spoiler(html_text: str, hidden: bool) -> str:
    return f"<tg-spoiler>{html_text}</tg-spoiler>" if hidden else html_text


def _format_note_html(note: str, hidden: bool) -> str:
    if hidden:
        return f"<tg-spoiler>{html.escape(note)}</tg-spoiler>"
    out: list[str] = []
    last = 0
    for match in re.finditer(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", note):
        out.append(html.escape(note[last : match.start()]))
        out.append(f"<code>{html.escape(match.group(0))}</code>")
        last = match.end()
    out.append(html.escape(note[last:]))
    return "".join(out)


def _format_identity_part(item: WatchItem) -> str:
    if item.platform == Platform.FACEBOOK:
        uid_val = (
            f"<tg-spoiler>{html.escape(item.uid)}</tg-spoiler>"
            if item.is_hidden
            else f"<code>{html.escape(item.uid)}</code>"
        )
        return f"<b>UID</b> {uid_val}"

    tag = f"[{item.platform.value}]"
    handle = (item.username or ("" if item.uid.isdigit() else item.uid)).lstrip("@")
    num_uid = item.platform_uid or (item.uid if item.uid.isdigit() else "")
    parts: list[str] = [f"<b>{tag}</b>"]
    if handle:
        parts.append(_spoiler(f"@{html.escape(handle)}", item.is_hidden))
    if num_uid:
        uid_val = (
            f"<tg-spoiler>{html.escape(num_uid)}</tg-spoiler>"
            if item.is_hidden
            else f"<code>{html.escape(num_uid)}</code>"
        )
        parts.append(f"UID {uid_val}")
    return " · ".join(parts) if len(parts) > 2 else " ".join(parts)


def _format_list_note(note: str, max_len: int = 120) -> str:
    cleaned = " ".join(note.split())
    if len(cleaned) > max_len:
        cleaned = cleaned[: max_len - 1].rstrip() + "…"
    return html.escape(cleaned).replace("@", "@\u2060").replace(".", ".\u2060")


def parse_add_line(raw: str) -> ParsedWatchInput:
    """Single canonical format: UID | Ghi chú | Giá | FAQ (only UID is required)."""
    text = raw.strip()
    if not text:
        raise ValueError(
            "Thiếu dữ liệu. Dùng: <code>/add UID | Ghi chú | Giá | FAQ</code>\n"
            "Hoặc gọn: <code>/add 100045216769361</code>"
        )

    parts = [part.strip() for part in text.split("|")]
    target = extract_target(parts[0])
    if target is None:
        raise ValueError(
            "UID không hợp lệ (cần UID Facebook, link FB/IG/TikTok, "
            "hoặc <code>ig:username</code> / <code>tt:username</code> / <code>tt:uid</code>)."
        )
    platform, uid = target

    raw_note = parts[1] if len(parts) >= 2 else ""
    raw_price = parts[2] if len(parts) >= 3 else ""
    raw_faq = parts[3] if len(parts) >= 4 else ""
    note, price, faq = normalize_watch_fields(raw_note, raw_price, raw_faq)
    return ParsedWatchInput(uid=uid, platform=platform, note=note, price=price, faq=faq)


def format_watch_card(item: WatchItem, title: str | None = None) -> str:
    if title is None:
        if item.status == WatchStatus.LIVE and item.live_detected_at is not None:
            header = f"🔔 <b>THÔNG BÁO TÀI KHOẢN ĐÃ LIVE!</b> <i>(#{item.id})</i>"
        elif item.status == WatchStatus.DIE and item.die_detected_at is not None:
            header = f"🔔 <b>THÔNG BÁO TÀI KHOẢN ĐÃ DIE!</b> <i>(#{item.id})</i>"
        else:
            header = f"✅ <b>Chi tiết kèo theo dõi</b> <i>(#{item.id})</i>"
    else:
        header = f"<b>{html.escape(title)}</b> <i>(#{item.id})</i>"

    id_part = _format_identity_part(item)
    note_val = _format_note_html(item.note, item.is_hidden)
    price_val = _spoiler(html.escape(_format_price(item.price)), item.is_hidden)

    if item.status == WatchStatus.LIVE:
        label = "đã Sống lại" if item.live_detected_at is not None else "LIVE (chờ DIE)"
        uid_line = f"✅ {id_part} - <b>{label}</b>"
    elif item.status == WatchStatus.DIE:
        label = "đã DIE" if item.die_detected_at is not None else "DIE (chờ LIVE)"
        uid_line = f"❌ {id_part} - <b>{label}</b>"
    elif item.status == WatchStatus.DONE:
        uid_line = f"✅ {id_part} - <b>DONE</b>"
    else:
        uid_line = f"❌ {id_part} - <b>ĐÃ HỦY</b>"

    name_label = f"Tên {platform_label(item.platform)}"
    lines = [header, "", uid_line]
    if item.fb_name:
        lines.append(
            f"👤 <b>{name_label}:</b> {_spoiler(html.escape(item.fb_name), item.is_hidden)}"
        )
    elif item.status == WatchStatus.DIE:
        lines.append(f"👤 <b>{name_label}:</b> {_spoiler('UID DIE', item.is_hidden)}")
    lines.append(f"📝 <b>Ghi chú:</b> {note_val}")
    lines.append(f"💰 <b>Giá:</b> {price_val}")

    if item.faq:
        if item.status == WatchStatus.LIVE and item.live_detected_at is not None:
            faq_raw = f"{html.escape(item.faq)} → LIVE ✅"
        elif item.status == WatchStatus.DIE and item.die_detected_at is not None:
            faq_raw = f"{html.escape(item.faq)} → DIE ❌"
        else:
            faq_raw = html.escape(item.faq)
        lines.append(f"⚠️ <b>FAQ:</b> {_spoiler(faq_raw, item.is_hidden)}")

    aware_time = (
        item.created_at
        if item.created_at.tzinfo is not None
        else item.created_at.replace(tzinfo=UTC)
    )
    vn_time = aware_time.astimezone(timezone(timedelta(hours=7))).strftime("%H:%M:%S %d/%m/%Y")
    lines.append(f"🕒 <b>Thời gian khởi tạo:</b> {_spoiler(vn_time, item.is_hidden)}")

    transition_at = item.last_transition_at
    if transition_at is not None:
        elapsed = format_duration(item.created_at, transition_at)
        lines.append(f"└ <b>Thời gian xử lý:</b> {_spoiler(elapsed, item.is_hidden)}")

    return "\n".join(lines)


def format_live_notification(item: WatchItem) -> str:
    return format_watch_card(item, title="🔔 THÔNG BÁO TÀI KHOẢN ĐÃ LIVE!")


def format_die_notification(item: WatchItem) -> str:
    return format_watch_card(item, title="🔔 THÔNG BÁO TÀI KHOẢN ĐÃ DIE!")


def format_watch_list(
    items: list[WatchItem],
    *,
    status_filter: str,
    page: int,
    total_pages: int,
    total_items: int,
    bot_username: str | None = None,
) -> str:
    header = (
        f"📋 <b>Danh sách kèo</b> · <b>{html.escape(status_filter)}</b> "
        f"(Trang {page}/{total_pages} · {total_items} kèo)"
    )
    if not items:
        return f"{header}\n\n📭 Chưa có kèo nào phù hợp."
    blocks: list[str] = [header]
    for item in items:
        badge = {
            WatchStatus.DIE: "🔴",
            WatchStatus.LIVE: "🟢",
            WatchStatus.DONE: "✅",
            WatchStatus.CANCELLED: "❌",
        }[item.status]
        escaped_uid = html.escape(item.uid)
        if bot_username:
            uid_display = (
                f'<a href="https://t.me/{html.escape(bot_username)}?start=w_{item.id}">'
                f"{escaped_uid}</a>"
            )
        else:
            uid_display = f"<code>{escaped_uid}</code>"
        price_display = html.escape(_format_price(item.price))
        platform_part = f" [{item.platform.value}]" if item.platform != Platform.FACEBOOK else ""
        faq_part = f"  [{html.escape(item.faq)}]" if item.faq else ""
        note_display = _format_list_note(item.note)
        blocks.append(
            f"{badge} <b>#\u200b{item.id}</b>{platform_part} · {uid_display} · <b>{price_display}</b>{faq_part}\n"
            f"   └ {note_display}"
        )
    hint = (
        "<i>⇨ Chạm UID để mở chi tiết · hoặc gửi UID / link FB để tra cứu.</i>"
        if bot_username
        else "<i>⇨ Gửi UID hoặc link Facebook để tra cứu nhanh chi tiết kèo.</i>"
    )
    blocks.append(hint)
    return "\n\n".join(blocks)


def format_welcome_dashboard(stats: WatchStats, *, poll_interval_seconds: int = 15) -> str:
    active = stats.die + stats.live
    return (
        "🎉 <b>CHÀO MỪNG ĐẾN VỚI CHECKLIVEBOT</b>\n\n"
        f"📋 <b>Theo dõi:</b> <b>{active}</b> kèo\n"
        f"  ├ 🔴 Chờ LIVE (DIE): <b>{stats.die}</b>\n"
        f"  └ 🟢 Chờ DIE (LIVE): <b>{stats.live}</b>\n"
        f"✅ Đã Done: <b>{stats.done}</b>  ·  📦 Tổng: <b>{stats.total}</b>\n"
        f"🔄 Chu kỳ quét: <b>{poll_interval_seconds}s / lần</b>\n\n"
        "⇨ <b>Dùng nhanh:</b> dán thẳng <b>UID / link FB · IG · TikTok · @user · file .txt</b> "
        "hoặc chọn 1 - 4 nút bên dưới."
    )


def format_watch_stats(stats: WatchStats) -> str:
    return (
        "📊 <b>Thống kê kèo hiện có</b>\n\n"
        f"• Tổng số kèo: <b>{stats.total}</b>\n"
        f"• 🔴 Đang theo dõi (chờ LIVE): <b>{stats.die}</b>\n"
        f"• 🟢 Đang theo dõi (chờ DIE): <b>{stats.live}</b>\n"
        f"• ✅ Đã Done: <b>{stats.done}</b>\n"
        f"• ❌ Đã Hủy: <b>{stats.cancelled}</b>"
    )
