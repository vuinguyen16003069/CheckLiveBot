from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import cast
from unittest.mock import AsyncMock, MagicMock

import fakeredis.aioredis
import pytest
from aiogram.types import Message

from src.core.ports import CheckOutcome, Platform, UidCheckResult
from src.core.redis import RedisLock
from src.modules.watch.domain import (
    WatchItem,
    WatchStats,
    WatchStatus,
    format_die_notification,
    format_duration,
    format_live_notification,
    format_watch_card,
    format_watch_list,
    format_watch_stats,
    format_welcome_dashboard,
    parse_add_line,
)
from src.modules.watch.handlers import create_watch_router
from src.modules.watch.service import (
    DuplicateWatchError,
    RedisWatchRepository,
    WatcherScanService,
    WatchService,
    WatchTtlPolicy,
)
from src.modules.watch.ui import (
    DealDraft,
    WatchActionCallback,
    build_delete_confirm_keyboard,
    build_list_keyboard,
    build_reply_keyboard,
    build_watch_keyboard,
    build_wizard_keyboard,
    format_wizard_step,
)


class _StubChecker:
    def __init__(
        self,
        mapping: dict[str, CheckOutcome],
        verify_mapping: dict[str, tuple[CheckOutcome, str | None]] | None = None,
    ) -> None:
        self.mapping = mapping
        self.verify_mapping = verify_mapping or {}
        self.check_calls: list[str] = []

    async def check(self, uid: str, *, platform: Platform = Platform.FACEBOOK) -> UidCheckResult:
        self.check_calls.append(uid)
        return UidCheckResult(uid=uid, outcome=self.mapping.get(uid, CheckOutcome.DIE))

    async def verify_live(
        self, uid: str, *, platform: Platform = Platform.FACEBOOK
    ) -> UidCheckResult:
        if uid in self.verify_mapping:
            outcome, name = self.verify_mapping[uid]
            return UidCheckResult(uid=uid, outcome=outcome, detail=name)
        return UidCheckResult(
            uid=uid,
            outcome=self.mapping.get(uid, CheckOutcome.DIE),
            detail="Trang Linh",
        )

    async def fetch_profile_info(
        self, uid: str, *, platform: Platform = Platform.FACEBOOK
    ) -> tuple[str | None, str | None]:
        if self.mapping.get(uid) == CheckOutcome.LIVE:
            return "Trang Linh", "https://scontent.xx.fbcdn.net/avatar.jpg"
        return None, None

    async def fetch_avatar_bytes(self, url: str) -> bytes | None:
        return b"\xff\xd8\xff" if url else None

    async def resolve_uid_from_url(self, url: str) -> str | None:
        return "100004030621748" if "vuinguyen" in url.lower() else None

    async def close(self) -> None:
        return None


class _StubNotifier:
    def __init__(self) -> None:
        self.notified: list[WatchItem] = []
        self.notified_die: list[WatchItem] = []

    async def notify_live(self, item: WatchItem) -> None:
        self.notified.append(item)

    async def notify_die(self, item: WatchItem) -> None:
        self.notified_die.append(item)


def test_parse_add_line_duration_and_card_formatting() -> None:
    parsed = parse_add_line(
        "https://facebook.com/profile.php?id=100012345678901 | <VIP> & Co | 150000 | 282"
    )
    assert (parsed.uid, parsed.note, parsed.price, parsed.faq) == (
        "100012345678901",
        "<VIP> & Co",
        "150000",
        "282",
    )

    with pytest.raises(ValueError, match="Thiếu dữ liệu"):
        parse_add_line("   ")
    with pytest.raises(ValueError, match="UID không hợp lệ"):
        parse_add_line("invalid_line")

    bare = parse_add_line("4")
    assert (bare.uid, bare.note, bare.price, bare.faq) == ("4", "Không có ghi chú", "0", "")

    t0 = datetime(2026, 1, 1, 10, 0, 0, tzinfo=UTC)
    assert format_duration(t0, t0 - timedelta(seconds=10)) == "0 giây"
    assert format_duration(t0, t0 + timedelta(seconds=42)) == "42 giây"
    assert format_duration(t0, t0 + timedelta(hours=2, minutes=15)) == "2 giờ 15 phút"
    assert format_duration(t0, t0 + timedelta(days=3, hours=4, minutes=5)) == "3 ngày 4 giờ 5 phút"

    naive_created = datetime(2026, 1, 1, 10, 0, 0, tzinfo=UTC).replace(tzinfo=None)
    item = WatchItem(
        id=1,
        chat_id=10,
        owner_user_id=20,
        uid=parsed.uid,
        note=parsed.note,
        price=parsed.price,
        faq=parsed.faq,
        created_at=naive_created,
        last_checked_at=naive_created,
    )
    card = format_watch_card(item)
    assert "&lt;VIP&gt; &amp; Co" in card
    assert "150.000đ" in card
    assert "<code>100012345678901</code>" in card

    item.is_hidden = True
    hidden_card = format_watch_card(item)
    assert "<tg-spoiler>100012345678901</tg-spoiler>" in hidden_card
    assert "<tg-spoiler><code>" not in hidden_card
    assert "<b>Thời gian khởi tạo:</b> <tg-spoiler>" in hidden_card

    live_item = item.model_copy(
        update={
            "status": WatchStatus.LIVE,
            "is_hidden": False,
            "price": "",
            "created_at": t0,
            "live_detected_at": t0 + timedelta(minutes=30),
        }
    )
    live_text = format_live_notification(live_item)
    assert "THÔNG BÁO TÀI KHOẢN ĐÃ LIVE!" in live_text
    assert "282 → LIVE ✅" in live_text
    assert "30 phút" in live_text
    assert "0đ" in live_text
    assert "17:00:00 01/01/2026" in live_text

    done_card = format_watch_card(
        item.model_copy(update={"status": WatchStatus.DONE, "price": "500"})
    )
    assert "DONE" in done_card
    assert "500đ" in done_card

    cancel_card = format_watch_card(item.model_copy(update={"status": WatchStatus.CANCELLED}))
    assert "ĐÃ HỦY" in cancel_card


def test_ui_keyboards_list_formats_and_wizard_recovery() -> None:
    stats = WatchStats(total=10, die=4, live=2, done=4, cancelled=0)
    assert "Chờ LIVE: <b>4</b>" in format_welcome_dashboard(stats)
    assert "Chờ DIE: <b>2</b>" in format_welcome_dashboard(stats)
    assert "Tổng số kèo: <b>10</b>" in format_watch_stats(stats)

    rk = build_reply_keyboard()
    assert len(rk.keyboard) == 2
    assert len(rk.keyboard[0]) == 2

    draft = DealDraft()
    assert "Bước 1/4" in format_wizard_step(1, draft)
    assert len(build_wizard_keyboard(step=1).inline_keyboard[0]) == 1

    kb3 = build_wizard_keyboard(step=3)
    assert any(btn.text == "50k" for btn in kb3.inline_keyboard[0])
    assert any("Quay lại" in btn.text for btn in kb3.inline_keyboard[1])

    kb4 = build_wizard_keyboard(step=4)
    assert [btn.text for btn in kb4.inline_keyboard[0]] == ["282", "956", "583"]

    sample_item = WatchItem(id=7, chat_id=1, owner_user_id=1, uid="10001", note="N", price="0")
    list_kb = build_list_keyboard("ALL", 2, 3)
    flat_texts = [btn.text for row in list_kb.inline_keyboard for btn in row]
    assert "🔄 Quét lại DIE" not in flat_texts
    assert "◀️" in flat_texts
    assert "▶️" in flat_texts
    assert "📄 2/3" in flat_texts

    empty_list = format_watch_list([], status_filter="DIE", page=1, total_pages=1, total_items=0)
    assert "Chưa có kèo nào phù hợp" in empty_list

    list_no_bot = format_watch_list(
        [sample_item],
        status_filter="ALL",
        page=1,
        total_pages=1,
        total_items=1,
        bot_username=None,
    )
    assert "<code>10001</code>" in list_no_bot

    list_html = format_watch_list(
        [
            sample_item.model_copy(
                update={
                    "note": "VIA CỔ 1000X - " + "a" * 120,
                    "faq": "583 toàn vẹn",
                }
            )
        ],
        status_filter="ALL",
        page=1,
        total_pages=1,
        total_items=1,
        bot_username="my_checklive_bot",
    )
    assert 'href="https://t.me/my_checklive_bot?start=w_7"' in list_html
    assert "<b>0đ</b>" in list_html
    assert "[583 toàn vẹn]" in list_html
    assert "…" in list_html
    assert "⇨ Chạm UID để mở chi tiết" in list_html

    list_email = format_watch_list(
        [sample_item.model_copy(update={"note": "abc@gmail.com"})],
        status_filter="ALL",
        page=1,
        total_pages=1,
        total_items=1,
        bot_username="my_checklive_bot",
    )
    assert "abc@\u2060gmail.\u2060com" in list_email

    del_kb = build_delete_confirm_keyboard(7)
    assert any("Xác nhận xóa #7" in btn.text for btn in del_kb.inline_keyboard[0])

    die_kb = build_watch_keyboard(sample_item)
    assert [btn.text for btn in die_kb.inline_keyboard[0]] == [
        "🙈 Ẩn thông tin",
        "🐵 Hiện thông tin",
    ]
    assert [btn.text for btn in die_kb.inline_keyboard[1]] == ["✅ Done kèo", "❌ Hủy kèo"]
    assert [btn.text for btn in die_kb.inline_keyboard[2]] == ["✏️ Sửa", "🗑 Xóa"]
    assert [btn.text for btn in die_kb.inline_keyboard[3]] == ["🔙 Về danh sách"]

    live_item = sample_item.model_copy(update={"status": WatchStatus.LIVE})
    live_kb = build_watch_keyboard(live_item)
    live_texts = [btn.text for row in live_kb.inline_keyboard for btn in row]
    assert "✏️ Sửa" in live_texts
    assert "🔄 Tiếp tục theo dõi" not in live_texts
    assert "✅ Done kèo" in live_texts

    done_kb = build_watch_keyboard(sample_item.model_copy(update={"status": WatchStatus.DONE}))
    done_texts = [btn.text for row in done_kb.inline_keyboard for btn in row]
    assert "✅ Done kèo" not in done_texts
    assert "🔄 Tiếp tục theo dõi" in done_texts

    cancelled_kb = build_watch_keyboard(
        sample_item.model_copy(update={"status": WatchStatus.CANCELLED})
    )
    cancelled_texts = [btn.text for row in cancelled_kb.inline_keyboard for btn in row]
    assert "❌ Hủy kèo" not in cancelled_texts
    assert "✅ Done kèo" not in cancelled_texts

    edit_draft = DealDraft(uid="10001", edit_watch_id=7)
    assert "SỬA KÈO #7" in format_wizard_step(2, edit_draft)
    assert "Bước 1/3" in format_wizard_step(2, edit_draft)
    assert [
        b.text for b in build_wizard_keyboard(step=2, min_step=2, is_edit=True).inline_keyboard[0]
    ] == [
        "⏭ Giữ nguyên",
        "❌ Hủy",
    ]


@pytest.mark.asyncio
async def test_watch_duplicate_rejection_cap_and_delete() -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    repo = RedisWatchRepository(redis, prefix="test")
    checker = _StubChecker(
        {"100099": CheckOutcome.DIE, "100100": CheckOutcome.DIE, "20531316728": CheckOutcome.LIVE}
    )
    svc = WatchService(repo=repo, checker=checker, max_active_per_chat=1)

    item1 = await svc.add_watch(100, 1, "100099 | Khách cũ | 10k")
    with pytest.raises(DuplicateWatchError) as exc_info:
        await svc.add_watch(100, 1, "100099 | Khách mới | 50k")
    assert exc_info.value.existing.id == item1.id

    with pytest.raises(ValueError, match="đạt giới hạn 1 kèo đang theo dõi"):
        await svc.add_watch(100, 1, "100100 | Bị chặn cap | 10k")

    await svc.delete_watch(100, item1.id)
    re_added = await svc.add_watch(100, 1, "100099 | Lên lại | 50k")
    assert re_added.uid == "100099"
    await redis.aclose()


@pytest.mark.asyncio
async def test_watch_service_lifecycle_pagination_recheck_and_isolation() -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    repo = RedisWatchRepository(redis, prefix="test")
    checker = _StubChecker(
        {"100001": CheckOutcome.DIE, "100002": CheckOutcome.LIVE, "100003": CheckOutcome.DIE}
    )
    svc = WatchService(repo=repo, checker=checker, max_active_per_chat=50)

    w1 = await svc.add_watch(chat_id=100, user_id=1, raw_args="100001 | Khách 1 | 50k")
    w2 = await svc.add_watch(chat_id=100, user_id=1, raw_args="100002 | Khách 2 | 80k")
    await svc.save_avatar_file_id(w2, "AgACAgUAAxkBAA_cached_file_id")
    reloaded_w2 = await svc.get_watch(chat_id=100, watch_id=w2.id)
    assert reloaded_w2.avatar_file_id == "AgACAgUAAxkBAA_cached_file_id"
    w3 = await svc.add_watch(chat_id=100, user_id=1, raw_args="100003 | Khách 3 | 90k")
    assert (w1.status, w2.status, w3.status) == (
        WatchStatus.DIE,
        WatchStatus.LIVE,
        WatchStatus.DIE,
    )

    with pytest.raises(ValueError, match="Không tìm thấy kèo"):
        await svc.mark_status(chat_id=200, watch_id=w1.id, new_status=WatchStatus.DONE)
    with pytest.raises(ValueError, match="Không tìm thấy kèo"):
        await svc.update_watch(200, w1.id, note="Hack", price="0", faq="")

    w1_hidden = await svc.set_hidden(chat_id=100, watch_id=w1.id, hidden=True)
    assert w1_hidden.is_hidden is True
    ttl_pref = await redis.ttl("test:pref:hidden:100")
    assert 364 * 86400 < ttl_pref <= 365 * 86400
    assert (await svc.get_watch(chat_id=100, watch_id=w2.id)).is_hidden is True

    w1_edited = await svc.update_watch(100, w1.id, note="Khách VIP mới", price="200k", faq="956")
    assert (w1_edited.note, w1_edited.price, w1_edited.faq, w1_edited.is_hidden) == (
        "Khách VIP mới",
        "200k",
        "956",
        True,
    )
    w1_cleared = await svc.update_watch(100, w1.id, note="  ", price="", faq="-")
    assert (w1_cleared.note, w1_cleared.price, w1_cleared.faq) == ("Theo dõi nhanh", "0", "")

    assert (await svc.set_hidden(chat_id=100, watch_id=w1.id, hidden=False)).is_hidden is False
    assert await redis.exists("test:pref:hidden:100") == 0

    w1_done = await svc.mark_status(chat_id=100, watch_id=w1.id, new_status=WatchStatus.DONE)
    assert w1_done.status == WatchStatus.DONE
    assert w1_done.completed_at is not None

    w1_resumed = await svc.mark_status(chat_id=100, watch_id=w1.id, new_status=WatchStatus.DIE)
    assert w1_resumed.status == WatchStatus.DIE
    assert w1_resumed.completed_at is None

    for i in range(12):
        uid = str(200000 + i)
        checker.mapping[uid] = CheckOutcome.DIE
        await svc.add_watch(chat_id=300, user_id=1, raw_args=f"{uid} | Item {i} | 10k")
    page1, total300, pages300 = await svc.list_watches(300, page=1)
    assert (len(page1), total300, pages300) == (10, 12, 2)
    page_clamped, _, _ = await svc.list_watches(300, page=99)
    assert len(page_clamped) == 2

    await redis.aclose()


@pytest.mark.asyncio
async def test_watcher_double_verify_dedupe_and_lock() -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    lock = RedisLock(redis, prefix="test")
    repo = RedisWatchRepository(redis, prefix="test")
    checker = _StubChecker(
        {"100010": CheckOutcome.DIE, "100011": CheckOutcome.DIE, "100012": CheckOutcome.DIE}
    )
    svc = WatchService(repo=repo, checker=checker)
    notifier = _StubNotifier()
    scanner = WatcherScanService(repo=repo, checker=checker, lock=lock, notifier=notifier)

    assert await scanner.scan_once() == 0
    assert checker.check_calls == []

    await svc.add_watch(chat_id=100, user_id=1, raw_args="100010 | Error | 10k")
    w_live_1 = await svc.add_watch(chat_id=100, user_id=1, raw_args="100011 | Real Live | 20k")
    await svc.add_watch(chat_id=200, user_id=2, raw_args="100011 | Same UID Chat 2 | 25k")
    await svc.add_watch(chat_id=100, user_id=1, raw_args="100012 | False Live | 30k")

    assert await lock.acquire_lock(f"notify:{w_live_1.id}", ttl_seconds=60) is True

    checker.mapping["100010"] = CheckOutcome.ERROR
    checker.mapping["100011"] = CheckOutcome.LIVE
    checker.mapping["100012"] = CheckOutcome.LIVE
    checker.verify_mapping["100011"] = (CheckOutcome.LIVE, "Trang Linh")
    checker.verify_mapping["100012"] = (CheckOutcome.DIE, None)

    checker.check_calls.clear()
    count = await scanner.scan_once()
    assert count == 1
    assert checker.check_calls.count("100011") == 1
    assert [n.chat_id for n in notifier.notified] == [200]
    await redis.aclose()


@pytest.mark.asyncio
async def test_tiered_ttl_policy_lazy_prune_reopen_and_chat_uid_compaction() -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    policy = WatchTtlPolicy(
        die_days=90,
        live_days=60,
        done_days=30,
        cancelled_days=14,
        pref_days=365,
        seq_days=0,
    )
    repo = RedisWatchRepository(redis, prefix="test", ttl_policy=policy)
    checker = _StubChecker(
        {
            "100001": CheckOutcome.DIE,
            "100002": CheckOutcome.LIVE,
            "100003": CheckOutcome.DIE,
            "100004": CheckOutcome.DIE,
        }
    )
    svc = WatchService(repo=repo, checker=checker)

    w_die = await svc.add_watch(100, 1, "100001 | Active DIE | 10k")
    w_live = await svc.add_watch(100, 1, "100002 | Active LIVE | 20k")
    w_done = await svc.add_watch(100, 1, "100003 | Done Deal | 30k")
    w_done = await svc.mark_status(100, w_done.id, WatchStatus.DONE)
    w_cancel = await svc.add_watch(100, 1, "100004 | Cancelled Deal | 40k")
    w_cancel = await svc.mark_status(100, w_cancel.id, WatchStatus.CANCELLED)
    await svc.set_hidden(100, w_die.id, True)

    assert await redis.ttl("test:seq:watch_id") == -1
    assert 364 * 86400 < await redis.ttl("test:pref:hidden:100") <= 365 * 86400
    assert 89 * 86400 < await redis.ttl(f"test:watch:{w_die.id}") <= 90 * 86400
    assert 59 * 86400 < await redis.ttl(f"test:watch:{w_live.id}") <= 60 * 86400
    assert 29 * 86400 < await redis.ttl(f"test:watch:{w_done.id}") <= 30 * 86400
    assert 13 * 86400 < await redis.ttl(f"test:watch:{w_cancel.id}") <= 14 * 86400

    assert 89 * 86400 < await redis.ttl("test:watches:chat:100") <= 90 * 86400
    assert 89 * 86400 < await redis.ttl("test:chat_uid:100") <= 90 * 86400
    assert 89 * 86400 < await redis.ttl("test:watches:active") <= 90 * 86400
    assert 13 * 86400 < await redis.ttl("test:watches:chat:100:status:CANCELLED") <= 14 * 86400

    w_die.created_at = datetime.now(UTC) - timedelta(days=85)
    w_die.status = WatchStatus.LIVE
    w_die.live_detected_at = datetime.now(UTC)
    await repo.update(w_die, previous_status=WatchStatus.DIE)
    assert 59 * 86400 < await redis.ttl(f"test:watch:{w_die.id}") <= 60 * 86400

    reopened = await svc.mark_status(100, w_die.id, WatchStatus.DIE)
    assert reopened.status == WatchStatus.DIE
    assert 89 * 86400 < await redis.ttl(f"test:watch:{w_die.id}") <= 90 * 86400

    ts_16d = (datetime.now(UTC) - timedelta(days=16)).timestamp()
    ts_35d = (datetime.now(UTC) - timedelta(days=35)).timestamp()
    await redis.zadd("test:watches:chat:100:status:CANCELLED", {str(w_cancel.id): ts_16d})
    await redis.zadd("test:watches:chat:100:status:DONE", {str(w_done.id): ts_35d})
    await redis.delete(f"test:watch:{w_cancel.id}", f"test:watch:{w_done.id}")

    stats = await svc.get_stats(100)
    assert (stats.total, stats.die, stats.live, stats.done, stats.cancelled) == (2, 1, 1, 0, 0)

    items, total, _ = await svc.list_watches(100)
    assert total == 2
    assert {it.id for it in items} == {w_die.id, w_live.id}
    assert await redis.zcard("test:watches:chat:100") == 2

    async with redis.pipeline(transaction=False) as pipe:
        for i in range(60):
            pipe.hset("test:chat_uid:100", f"9000{i:03d}", str(9000 + i))
        await pipe.execute()
    assert await redis.hlen("test:chat_uid:100") >= 62
    await svc.get_stats(100)
    remaining_uids = cast(dict[str, str], await redis.hgetall("test:chat_uid:100"))
    assert remaining_uids == {w_die.uid: str(w_die.id), w_live.uid: str(w_live.id)}

    assert await svc.find_by_uid(100, "100004") is None
    re_added = await svc.add_watch(100, 1, "100004 | Re-added | 50k")
    assert re_added.uid == "100004"
    await redis.aclose()


@pytest.mark.asyncio
async def test_cmd_start_attaches_persistent_reply_keyboard_and_dashboard() -> None:
    from unittest.mock import AsyncMock, MagicMock

    from aiogram.filters import CommandObject
    from aiogram.types import ReplyKeyboardMarkup

    from src.modules.watch.handlers import create_watch_router

    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    repo = RedisWatchRepository(redis, prefix="test")
    svc = WatchService(repo=repo, checker=_StubChecker({}))
    router = create_watch_router(svc)

    start_handler = next(
        h.callback for h in router.message.handlers if h.callback.__name__ == "cmd_start"
    )

    sent_messages: list[MagicMock] = []

    class _UnhashableSendMethod:
        __hash__ = None  # type: ignore[assignment]

        def __init__(self, text: str, kwargs: dict[str, object]) -> None:
            self._text = text
            self._kwargs = kwargs

        def __await__(self) -> object:
            async def _send() -> MagicMock:
                sent = MagicMock()
                sent.text = self._text
                sent.kwargs = self._kwargs
                sent.delete = AsyncMock()
                sent_messages.append(sent)
                return sent

            return _send().__await__()

    def _fake_answer(text: str, **kwargs: object) -> _UnhashableSendMethod:
        return _UnhashableSendMethod(text, kwargs)

    message = MagicMock()
    message.chat.id = 100
    message.answer = MagicMock(side_effect=_fake_answer)
    state = MagicMock()
    state.clear = AsyncMock()

    await start_handler(
        message=message,
        command=CommandObject(prefix="/", command="start", args=None),
        state=state,
    )

    assert len(sent_messages) == 1
    assert "Chờ LIVE: <b>0</b>" in sent_messages[0].text
    reply_kb = sent_messages[0].kwargs.get("reply_markup")
    assert isinstance(reply_kb, ReplyKeyboardMarkup)
    assert reply_kb.is_persistent is True
    assert reply_kb.resize_keyboard is True
    assert sum(len(row) for row in reply_kb.keyboard) == 4
    sent_messages[0].delete.assert_not_awaited()

    photo_msg = MagicMock()
    photo_msg.chat.id = 100
    photo_msg.bot = MagicMock()
    photo_msg.bot.id = 9203773178
    photo_msg.bot.get_user_profile_photos = AsyncMock(
        return_value=MagicMock(photos=[[MagicMock(file_id="bot_avt_123")]])
    )
    photo_msg.answer_photo = AsyncMock()
    photo_msg.answer = AsyncMock()

    await start_handler(
        message=photo_msg,
        command=CommandObject(prefix="/", command="start", args=None),
        state=state,
    )
    await start_handler(
        message=photo_msg,
        command=CommandObject(prefix="/", command="start", args=None),
        state=state,
    )
    photo_msg.bot.get_user_profile_photos.assert_awaited_once_with(9203773178, limit=1)
    assert photo_msg.answer_photo.await_count == 2
    assert photo_msg.answer_photo.call_args.kwargs["photo"] == "bot_avt_123"
    assert "Chào mừng đến với CheckLiveBot" in photo_msg.answer_photo.call_args.kwargs["caption"]
    photo_msg.answer.assert_not_awaited()

    await redis.aclose()


@pytest.mark.asyncio
async def test_watcher_isolates_transient_notify_failure_and_recheck_uses_lock() -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    lock = RedisLock(redis, prefix="test")
    repo = RedisWatchRepository(redis, prefix="test")
    checker = _StubChecker({"100020": CheckOutcome.DIE, "100021": CheckOutcome.DIE})
    svc = WatchService(repo=repo, checker=checker, lock=lock)

    w_fail = await svc.add_watch(chat_id=100, user_id=1, raw_args="100020 | Chat lỗi mạng | 10k")
    w_ok = await svc.add_watch(chat_id=200, user_id=2, raw_args="100020 | Chat ổn | 20k")
    w_locked = await svc.add_watch(chat_id=300, user_id=3, raw_args="100021 | Đang bị khóa | 30k")

    class _FlakyNotifier:
        def __init__(self) -> None:
            self.fail_chat_100 = True
            self.notified: list[int] = []

        async def notify_live(self, item: WatchItem) -> None:
            if item.chat_id == 100 and self.fail_chat_100:
                raise RuntimeError("transient telegram timeout")
            self.notified.append(item.chat_id)

        async def notify_die(self, item: WatchItem) -> None:
            self.notified.append(item.chat_id)

    notifier = _FlakyNotifier()
    scanner = WatcherScanService(repo=repo, checker=checker, lock=lock, notifier=notifier)

    checker.mapping["100020"] = CheckOutcome.LIVE
    checker.verify_mapping["100020"] = (CheckOutcome.LIVE, "OK")

    assert await scanner.scan_once() == 1
    assert notifier.notified == [200]
    w_fail_after = await repo.get(w_fail.id)
    w_ok_after = await repo.get(w_ok.id)
    assert w_fail_after is not None
    assert w_fail_after.status == WatchStatus.DIE
    assert w_ok_after is not None
    assert w_ok_after.status == WatchStatus.LIVE

    notifier.fail_chat_100 = False
    assert await scanner.scan_once() == 1
    assert notifier.notified == [200, 100]

    checker.mapping["100021"] = CheckOutcome.LIVE
    checker.verify_mapping["100021"] = (CheckOutcome.LIVE, "OK")
    assert await lock.acquire_lock(f"notify:{w_locked.id}", ttl_seconds=60) is True
    assert await scanner.scan_once() == 0
    await redis.aclose()


@pytest.mark.asyncio
async def test_list_lookup_filter_ignores_plain_chat_and_multiline() -> None:
    from unittest.mock import MagicMock

    from src.modules.watch.handlers import create_watch_router

    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    svc = WatchService(repo=RedisWatchRepository(redis, prefix="test"), checker=_StubChecker({}))
    router = create_watch_router(svc)
    handler = next(
        h for h in router.message.handlers if h.callback.__name__ == "handle_list_lookup"
    )
    assert handler.filters is not None
    text_filters = handler.filters[1:]

    async def _matches(text: str) -> bool:
        msg = MagicMock()
        msg.text = text
        for flt in text_filters:
            if not await flt.call(msg):
                return False
        return True

    assert await _matches("100012345678901") is True
    assert await _matches("https://fb.com/profile.php?id=100012345678901") is True
    assert await _matches("xin chào mọi người") is False
    assert await _matches("10001\n10002") is False
    await redis.aclose()


@pytest.mark.asyncio
async def test_telegram_watch_notifier_photo_file_id_fallback_retry_and_forbidden() -> None:
    from unittest.mock import AsyncMock, MagicMock

    from aiogram import Bot
    from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
    from aiogram.methods import SendMessage, SendPhoto

    from src.modules.watch.handlers import TelegramWatchNotifier

    bot = AsyncMock(spec=Bot)
    bot.send_photo.return_value = MagicMock(photo=[MagicMock(file_id="cached_fid_1")])
    notifier = TelegramWatchNotifier(bot, checker=_StubChecker({}))
    item = WatchItem(
        id=1,
        chat_id=10,
        owner_user_id=20,
        uid="4",
        fb_name="Mark Zuckerberg",
        avatar_url="https://scontent.xx.fbcdn.net/zuck.jpg",
        note="VIP",
        price="50k",
        status=WatchStatus.LIVE,
    )
    await notifier.notify_live(item)
    bot.send_photo.assert_awaited_once()
    assert item.avatar_file_id == "cached_fid_1"

    bot2 = AsyncMock(spec=Bot)
    bad_req = TelegramBadRequest(method=SendPhoto(chat_id=10, photo="x"), message="wrong file id")
    bot2.send_photo.side_effect = bad_req
    notifier2 = TelegramWatchNotifier(bot2, checker=_StubChecker({}))
    await notifier2.notify_live(item)
    bot2.send_photo.assert_awaited_once()
    bot2.send_message.assert_awaited_once()

    bot3 = AsyncMock(spec=Bot)
    bot3.send_message.side_effect = [
        TelegramRetryAfter(
            method=SendMessage(chat_id=10, text="hi"),
            message="Too Many Requests",
            retry_after=0,
        ),
        None,
    ]
    item_no_avt = item.model_copy(update={"avatar_url": "", "avatar_file_id": ""})
    await TelegramWatchNotifier(bot3).notify_live(item_no_avt)
    assert bot3.send_message.await_count == 2

    bot4 = AsyncMock(spec=Bot)
    bot4.send_message.side_effect = TelegramForbiddenError(
        method=SendMessage(chat_id=10, text="hi"), message="bot was blocked"
    )
    await TelegramWatchNotifier(bot4).notify_live(item_no_avt)


@pytest.mark.asyncio
async def test_watch_router_commands_wizard_and_callbacks_end_to_end() -> None:
    from unittest.mock import AsyncMock, MagicMock

    from aiogram import Bot
    from aiogram.filters import CommandObject
    from aiogram.types import Message

    from src.modules.watch.handlers import create_watch_router
    from src.modules.watch.ui import (
        ListPageCallback,
        QuickWatchCallback,
        WatchActionCallback,
        WizardCallback,
    )

    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    lock = RedisLock(redis, prefix="test")
    repo = RedisWatchRepository(redis, prefix="test")
    checker = _StubChecker({"100050": CheckOutcome.DIE, "100051": CheckOutcome.LIVE})
    svc = WatchService(repo=repo, checker=checker, lock=lock)
    router = create_watch_router(svc)

    msg_handlers = {h.callback.__name__: h.callback for h in router.message.handlers}
    cb_handlers = {h.callback.__name__: h.callback for h in router.callback_query.handlers}

    class _MemFSM:
        def __init__(self) -> None:
            self.state: object = None
            self.data: dict[str, object] = {}

        async def clear(self) -> None:
            self.state = None
            self.data.clear()

        async def set_state(self, s: object) -> None:
            self.state = s

        async def get_state(self) -> object:
            return self.state

        async def get_data(self) -> dict[str, object]:
            return dict(self.data)

        async def update_data(self, **kwargs: object) -> None:
            self.data.update(kwargs)

    bot = AsyncMock(spec=Bot)
    bot.me = AsyncMock(return_value=MagicMock(username="checklive_bot"))
    bot.edit_message_text = AsyncMock()

    def _msg(text: str = "", chat_id: int = 100, photo: object = None) -> MagicMock:
        m = MagicMock(spec=Message)
        m.chat = MagicMock(id=chat_id)
        m.from_user = MagicMock(id=1)
        m.text = text
        m.photo = photo
        m.message_id = 50
        m.answer = AsyncMock(return_value=MagicMock(message_id=51, delete=AsyncMock()))
        m.answer_photo = AsyncMock(
            return_value=MagicMock(message_id=52, photo=[MagicMock(file_id="fid_99")])
        )
        m.edit_text = AsyncMock()
        m.edit_caption = AsyncMock()
        m.delete = AsyncMock()
        return m

    state = _MemFSM()

    m_help = _msg()
    await msg_handlers["cmd_help"](m_help, state)
    assert "Hướng dẫn sử dụng" in m_help.answer.call_args.args[0]

    m_cancel = _msg()
    await msg_handlers["cmd_cancel"](m_cancel, state)
    assert "Đã hủy" in m_cancel.answer.call_args.args[0]

    m_stats = _msg()
    await msg_handlers["cmd_stats"](m_stats, state)
    assert "Thống kê" in m_stats.answer.call_args.args[0]

    for btn in ("➕ Lên kèo", "📋 Danh sách", "🔎 Check nhanh", "📊 Thống kê"):
        m_sc = _msg(btn)
        await msg_handlers["handle_reply_shortcuts"](m_sc, state, bot)
        m_sc.answer.assert_awaited()

    m_add = _msg()
    await msg_handlers["cmd_add"](
        m_add, CommandObject(prefix="/", command="add", args="100051 | VIP | 100k | 282"), state
    )
    m_add.answer_photo.assert_awaited_once()

    m_dup = _msg()
    await msg_handlers["cmd_add"](
        m_dup, CommandObject(prefix="/", command="add", args="100051 | Trùng"), state
    )
    assert "đã tồn tại" in m_dup.answer.call_args.args[0]

    m_bad = _msg()
    await msg_handlers["cmd_add"](
        m_bad, CommandObject(prefix="/", command="add", args="not_a_uid"), state
    )
    assert "❌" in m_bad.answer.call_args.args[0]

    m_deep_ok = _msg()
    await msg_handlers["cmd_start"](
        m_deep_ok, CommandObject(prefix="/", command="start", args="w_1"), state
    )
    m_deep_ok.answer_photo.assert_awaited_once()

    m_deep_404 = _msg()
    await msg_handlers["cmd_start"](
        m_deep_404, CommandObject(prefix="/", command="start", args="w_999"), state
    )
    assert "Không tìm thấy" in m_deep_404.answer.call_args.args[0]

    m_w = _msg()
    await msg_handlers["cmd_add"](m_w, CommandObject(prefix="/", command="add", args=""), state)
    await msg_handlers["wizard_step_uid"](_msg("bad_uid"), state, bot)
    await msg_handlers["wizard_step_uid"](_msg("100051"), state, bot)
    await msg_handlers["wizard_step_uid"](_msg("100050"), state, bot)
    await msg_handlers["wizard_step_note"](_msg("Khách mới"), state, bot)

    q_wz = MagicMock(message=_msg(), from_user=MagicMock(id=1), answer=AsyncMock())
    await cb_handlers["cb_wizard"](q_wz, WizardCallback(action="pick_price", value="200k"), state)
    await cb_handlers["cb_wizard"](q_wz, WizardCallback(action="prev", value="2"), state)
    await msg_handlers["wizard_step_note"](_msg("Khách mới v2"), state, bot)
    await msg_handlers["wizard_step_price"](_msg("300k"), state, bot)
    await msg_handlers["wizard_step_faq"](_msg("282"), state, bot)

    created = await svc.find_by_uid(100, "100050")
    assert created is not None
    assert (created.note, created.price, created.faq) == ("Khách mới v2", "300k", "282")

    m_lu_ok = _msg("100050")
    await msg_handlers["handle_list_lookup"](m_lu_ok)
    m_lu_ok.answer.assert_awaited_once()

    m_lu_miss = _msg("999999999")
    await msg_handlers["handle_list_lookup"](m_lu_miss)
    assert "Không tìm thấy" in m_lu_miss.answer.call_args.args[0]

    q_lp_photo = MagicMock(message=_msg(photo=[MagicMock()]), answer=AsyncMock())
    await cb_handlers["cb_list_page"](
        q_lp_photo, ListPageCallback(status="ALL", page=1), state, bot
    )
    q_lp_photo.message.answer.assert_awaited_once()

    q_qw_dup = MagicMock(message=_msg(), answer=AsyncMock())
    await cb_handlers["cb_quick_watch"](q_qw_dup, QuickWatchCallback(uid="100050"), state)
    q_qw_dup.message.answer.assert_awaited_once()

    q_qw_new = MagicMock(message=_msg(), answer=AsyncMock())
    await cb_handlers["cb_quick_watch"](q_qw_new, QuickWatchCallback(uid="100099"), state)
    q_qw_new.answer.assert_awaited_once()

    for act, expected_spoiler in (("hide", True), ("show", False)):
        m_photo = _msg(photo=[MagicMock(file_id="fid_1")])
        m_photo.edit_media = AsyncMock()
        q_act = MagicMock(message=m_photo, answer=AsyncMock())
        await cb_handlers["cb_watch_action"](
            q_act, WatchActionCallback(action=act, watch_id=created.id), state
        )
        m_photo.edit_media.assert_awaited_once()
        assert m_photo.edit_media.call_args.kwargs["media"].has_spoiler is expected_spoiler

    for act in ("open", "done", "cancel", "continue", "delete", "delete_cancel"):
        q_act = MagicMock(message=_msg(photo=[MagicMock()]), answer=AsyncMock())
        await cb_handlers["cb_watch_action"](
            q_act, WatchActionCallback(action=act, watch_id=created.id), state
        )
        q_act.message.edit_caption.assert_awaited_once()

    q_edit = MagicMock(message=_msg(), answer=AsyncMock())
    await cb_handlers["cb_watch_action"](
        q_edit, WatchActionCallback(action="edit", watch_id=created.id), state
    )
    q_edit_cancel = MagicMock(message=_msg(), from_user=MagicMock(id=1), answer=AsyncMock())
    await cb_handlers["cb_wizard"](q_edit_cancel, WizardCallback(action="cancel"), state)

    q_bad_act = MagicMock(message=_msg(), answer=AsyncMock())
    await cb_handlers["cb_watch_action"](
        q_bad_act, WatchActionCallback(action="unknown", watch_id=created.id), state
    )
    assert q_bad_act.answer.call_args.kwargs.get("show_alert") is True

    q_del = MagicMock(message=_msg(), answer=AsyncMock())
    await cb_handlers["cb_watch_action"](
        q_del, WatchActionCallback(action="delete_confirm", watch_id=created.id), state
    )
    assert await svc.find_by_uid(100, "100050") is None

    await redis.aclose()


@pytest.mark.asyncio
async def test_watch_service_repo_and_handler_edge_cases() -> None:
    import asyncio
    from unittest.mock import AsyncMock, MagicMock

    from aiogram.exceptions import TelegramBadRequest
    from aiogram.methods import SendPhoto
    from aiogram.types import Message

    from src.modules.watch.handlers import _answer_watch_card, create_watch_router  # type: ignore[reportPrivateUsage]
    from src.modules.watch.ui import WizardCallback

    with pytest.raises(ValueError, match="die_days must be >= 1"):
        WatchTtlPolicy(die_days=0)
    with pytest.raises(ValueError, match="seq_days must be >= 0"):
        WatchTtlPolicy(seq_days=-1)

    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    repo = RedisWatchRepository(redis, prefix="edge", ttl_policy=WatchTtlPolicy(seq_days=30))
    assert await repo.compact_chat_uid(999) == 0

    item = await repo.create(
        chat_id=10,
        owner_user_id=1,
        uid="100001",
        note="n",
        price="0",
        faq="",
        status=WatchStatus.DIE,
    )
    assert await redis.ttl("edge:seq:watch_id") > 0

    live_item = await repo.create(
        chat_id=10,
        owner_user_id=1,
        uid="100002",
        note="n2",
        price="0",
        faq="",
        status=WatchStatus.LIVE,
    )
    await redis.sadd("edge:watches:die", "999999", str(live_item.id))
    active_items = await repo.list_active_items()
    assert {i.id for i in active_items} == {item.id, live_item.id}
    assert await redis.smembers("edge:watches:active") == {str(item.id), str(live_item.id)}
    assert "999999" not in await redis.smembers("edge:watches:die")

    await redis.delete(f"edge:watch:{item.id}")
    assert await repo.find_by_uid(10, "100001") is None
    await redis.hset("edge:chat_uid:10", "100001", str(item.id))
    assert await repo.find_by_uid_with_hidden(10, "100001") is None

    await repo.set_chat_hidden(10, True)
    assert await repo.get_chat_hidden(10) is True
    await repo.set_chat_hidden(10, False)
    assert await repo.get_chat_hidden(10) is False
    assert await repo.set_chat_hidden_and_get(10, 999999, True) is None

    cancelled_uids: list[str] = []

    class _FailingChecker(_StubChecker):
        async def check(
            self, uid: str, *, platform: Platform = Platform.FACEBOOK
        ) -> UidCheckResult:
            if uid == "100077":
                raise RuntimeError("graph boom")
            return await super().check(uid)

        async def fetch_profile_info(
            self, uid: str, *, platform: Platform = Platform.FACEBOOK
        ) -> tuple[str | None, str | None]:
            if uid == "100077":
                try:
                    await asyncio.sleep(5.0)
                except asyncio.CancelledError:
                    cancelled_uids.append(uid)
                    raise
            return await super().fetch_profile_info(uid)

    fail_checker = _FailingChecker(
        {
            "100002": CheckOutcome.LIVE,
            "100080": CheckOutcome.DIE,
            "100081": CheckOutcome.DIE,
        },
        verify_mapping={"100080": (CheckOutcome.DIE, None)},
    )
    svc = WatchService(repo=repo, checker=fail_checker, max_active_per_chat=0)

    with pytest.raises(RuntimeError, match="graph boom"):
        await svc.add_watch(20, 1, "100077")
    assert cancelled_uids == ["100077"]

    w80 = await svc.add_watch(20, 1, "100080")
    await svc.add_watch(20, 1, "100081")

    with pytest.raises(ValueError, match="Không tìm thấy kèo"):
        await svc.set_hidden(999, w80.id, True)

    scanner = WatcherScanService(
        repo=repo,
        checker=fail_checker,
        lock=RedisLock(redis, prefix="edge"),
        notifier=_StubNotifier(),
    )
    await repo.create(
        chat_id=20,
        owner_user_id=1,
        uid="100077",
        note="err",
        price="0",
        faq="",
        status=WatchStatus.DIE,
    )
    assert await scanner.scan_once() == 0

    live_card_item = await repo.create(
        chat_id=30,
        owner_user_id=1,
        uid="4",
        fb_name="Mark Zuckerberg",
        avatar_url="https://scontent.xx.fbcdn.net/zuck.jpg",
        note="VIP",
        price="100k",
        faq="",
        status=WatchStatus.LIVE,
    )
    m_card = MagicMock(spec=Message)
    m_card.answer_photo = AsyncMock(return_value=MagicMock(photo=[MagicMock(file_id="saved_fid")]))
    m_card.answer = AsyncMock()
    await _answer_watch_card(m_card, live_card_item, watch_service=svc)
    m_card.answer_photo.assert_awaited_once()
    assert live_card_item.avatar_file_id == "saved_fid"

    m_card_fail = MagicMock(spec=Message)
    m_card_fail.answer_photo = AsyncMock(
        side_effect=TelegramBadRequest(method=SendPhoto(chat_id=30, photo="x"), message="bad")
    )
    m_card_fail.answer = AsyncMock()
    await _answer_watch_card(m_card_fail, live_card_item, watch_service=svc)
    m_card_fail.answer.assert_awaited_once()

    expired_item = await repo.create(
        chat_id=30,
        owner_user_id=1,
        uid="4",
        fb_name="",
        avatar_url="https://scontent.xx.fbcdn.net/expired.jpg",
        note="Expired CDN",
        price="50k",
        faq="",
        status=WatchStatus.LIVE,
    )
    orig_fetch = fail_checker.fetch_avatar_bytes
    fail_checker.mapping["4"] = CheckOutcome.LIVE

    async def _expired_then_fresh(url: str) -> bytes | None:
        if "expired" in url:
            return None
        return await orig_fetch(url)

    fail_checker.fetch_avatar_bytes = _expired_then_fresh
    m_refresh = MagicMock(spec=Message)
    m_refresh.answer_photo = AsyncMock(
        return_value=MagicMock(photo=[MagicMock(file_id="fresh_fid")])
    )
    m_refresh.answer = AsyncMock()
    await _answer_watch_card(m_refresh, expired_item, watch_service=svc)
    m_refresh.answer_photo.assert_awaited_once()
    assert expired_item.fb_name == "Trang Linh"
    assert expired_item.avatar_url == "https://scontent.xx.fbcdn.net/avatar.jpg"
    assert expired_item.avatar_file_id == "fresh_fid"

    router = create_watch_router(svc)
    cb_handlers = {h.callback.__name__: h.callback for h in router.callback_query.handlers}

    state_data: dict[str, object] = {}

    def _update_state(**kw: object) -> None:
        state_data.update(kw)

    state = MagicMock()
    state.get_data = AsyncMock(side_effect=lambda: dict(state_data))
    state.update_data = AsyncMock(side_effect=_update_state)
    state.set_state = AsyncMock()
    state.clear = AsyncMock(side_effect=state_data.clear)

    q_expired = MagicMock(
        message=MagicMock(
            spec=Message, chat=MagicMock(id=30), text="no draft", photo=None, message_id=1
        ),
        from_user=MagicMock(id=1),
        answer=AsyncMock(),
    )
    await cb_handlers["cb_wizard"](q_expired, WizardCallback(action="skip_faq"), state)
    assert q_expired.answer.call_args.kwargs.get("show_alert") is True

    q_no_msg = MagicMock(message=None, answer=AsyncMock())
    await cb_handlers["cb_wizard"](q_no_msg, WizardCallback(action="cancel"), state)
    q_no_msg.answer.assert_awaited_once()

    add_lock = RedisLock(redis, prefix="edge")
    locked_svc = WatchService(repo=repo, checker=fail_checker, lock=add_lock)
    assert await add_lock.acquire_lock("add:55:100099", ttl_seconds=15) is True
    with pytest.raises(ValueError, match="đang được xử lý"):
        await locked_svc.add_watch(55, 1, "100099")
    await add_lock.release_lock("add:55:100099")

    await redis.aclose()


@pytest.mark.asyncio
async def test_watch_hardening_scan_race_all_ttl_length_caps_and_group_auth() -> None:
    with pytest.raises(ValueError, match="400"):
        parse_add_line(f"10001 | {'n' * 401} | 50k | 282")
    with pytest.raises(ValueError, match="64"):
        parse_add_line(f"10001 | ok | {'p' * 65} | 282")
    with pytest.raises(ValueError, match="128"):
        parse_add_line(f"10001 | ok | 50k | {'f' * 129}")

    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    policy = WatchTtlPolicy(die_days=90, live_days=60, done_days=30, cancelled_days=14)
    repo = RedisWatchRepository(redis, prefix="hardening", ttl_policy=policy)

    created = await repo.create(
        chat_id=10,
        owner_user_id=1,
        uid="100088",
        note="Old DIE",
        price="50k",
        faq="",
        status=WatchStatus.DIE,
    )
    day_85 = created.created_at + timedelta(days=85)
    created.status = WatchStatus.LIVE
    created.live_detected_at = day_85
    await repo.update(created, previous_status=WatchStatus.DIE)

    day_95 = created.created_at + timedelta(days=95)
    all_items, total, _ = await repo.list_chat_items(10, status_filter=None, now=day_95)
    assert total == 1
    assert [it.id for it in all_items] == [created.id]

    class _RaceChecker:
        async def check(
            self, uid: str, *, platform: Platform = Platform.FACEBOOK
        ) -> UidCheckResult:
            return UidCheckResult(uid=uid, outcome=CheckOutcome.LIVE)

        async def verify_live(
            self, uid: str, *, platform: Platform = Platform.FACEBOOK
        ) -> UidCheckResult:
            return UidCheckResult(uid=uid, outcome=CheckOutcome.LIVE)

        async def fetch_profile_info(
            self, uid: str, *, platform: Platform = Platform.FACEBOOK
        ) -> tuple[str | None, str | None]:
            await repo.delete(race_item)
            return "Race User", None

        async def fetch_avatar_bytes(self, url: str) -> bytes | None:
            return None

        async def resolve_uid_from_url(self, url: str) -> str | None:
            return None

        async def close(self) -> None:
            return None

    race_item = await repo.create(
        chat_id=20,
        owner_user_id=1,
        uid="100077",
        note="Race",
        price="0",
        faq="",
        status=WatchStatus.DIE,
    )

    class _FakeNotifier:
        def __init__(self) -> None:
            self.notified: list[int] = []

        async def notify_live(self, item: WatchItem) -> None:
            self.notified.append(item.id)

        async def notify_die(self, item: WatchItem) -> None:
            self.notified.append(item.id)

    notifier = _FakeNotifier()
    scanner = WatcherScanService(
        repo=repo,
        checker=_RaceChecker(),
        lock=RedisLock(redis, prefix="hardening"),
        notifier=notifier,
    )
    assert await scanner.scan_once() == 0
    assert notifier.notified == []
    assert await repo.get(race_item.id) is None

    svc = WatchService(repo=repo, checker=_StubChecker({"100055": CheckOutcome.DIE}))
    group_item = await svc.add_watch(-100777, 10, "100055")
    router = create_watch_router(svc)
    cb_handlers = {h.callback.__name__: h.callback for h in router.callback_query.handlers}
    state = MagicMock()
    state.clear = AsyncMock()

    q_stranger = MagicMock(
        message=MagicMock(
            spec=Message,
            chat=MagicMock(id=-100777, type="group"),
            bot=AsyncMock(get_chat_member=AsyncMock(return_value=MagicMock(status="member"))),
            text="card",
            photo=None,
            message_id=1,
        ),
        from_user=MagicMock(id=99),
        answer=AsyncMock(),
    )
    await cb_handlers["cb_watch_action"](
        q_stranger, WatchActionCallback(action="delete", watch_id=group_item.id), state
    )
    assert q_stranger.answer.call_args.kwargs.get("show_alert") is True

    q_owner = MagicMock(
        message=MagicMock(
            spec=Message,
            chat=MagicMock(id=-100777, type="group"),
            bot=AsyncMock(),
            text="card",
            photo=None,
            message_id=1,
            edit_text=AsyncMock(),
        ),
        from_user=MagicMock(id=10),
        answer=AsyncMock(),
    )
    await cb_handlers["cb_watch_action"](
        q_owner, WatchActionCallback(action="cancel", watch_id=group_item.id), state
    )
    cancelled_item = await repo.get(group_item.id)
    assert cancelled_item is not None
    assert cancelled_item.status == WatchStatus.CANCELLED

    await redis.aclose()


@pytest.mark.asyncio
async def test_strict_watch_concurrency_ttl_validation_url_add_and_wizard_caps() -> None:
    with pytest.raises(ValueError, match="die_days"):
        WatchTtlPolicy(die_days=0)
    with pytest.raises(ValueError, match="seq_days"):
        WatchTtlPolicy(seq_days=-1)

    policy = WatchTtlPolicy()
    old_time = datetime.now(UTC) - timedelta(days=500)
    expired_item = WatchItem(
        id=1,
        chat_id=10,
        owner_user_id=1,
        uid="10001",
        note="Old",
        price="0",
        status=WatchStatus.CANCELLED,
        created_at=old_time,
        last_checked_at=old_time,
        completed_at=old_time,
    )
    assert policy.remaining_ttl(expired_item) == 1
    assert policy.expiry_ts(expired_item) < datetime.now(UTC).timestamp()

    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    lock = RedisLock(redis, prefix="strict_w")
    repo = RedisWatchRepository(redis, prefix="strict_w", ttl_policy=policy)
    assert repo.ttl_policy == policy

    class _SlowCheckStub(_StubChecker):
        async def check(
            self, uid: str, *, platform: Platform = Platform.FACEBOOK
        ) -> UidCheckResult:
            await asyncio.sleep(0.03)
            return await super().check(uid)

    checker = _SlowCheckStub({"100004030621748": CheckOutcome.DIE, "100088": CheckOutcome.DIE})
    svc = WatchService(repo=repo, checker=checker, lock=lock)

    results = await asyncio.gather(
        svc.add_watch(500, 1, "100088 | First | 10k"),
        svc.add_watch(500, 1, "100088 | Second | 20k"),
        return_exceptions=True,
    )
    created_items = [r for r in results if isinstance(r, WatchItem)]
    errors = [r for r in results if isinstance(r, Exception)]
    assert len(created_items) == 1
    assert len(errors) == 1
    items_500, total_500, _ = await svc.list_watches(500)
    assert total_500 == 1
    assert len(items_500) == 1

    via_url = await svc.add_watch(500, 1, "https://www.facebook.com/vuinguyen.2026 | VIP | 50k")
    assert via_url.uid == "100004030621748"
    assert (
        await svc.resolve_input_uid("https://www.facebook.com/vuinguyen.2026") == "100004030621748"
    )
    with pytest.raises(ValueError, match="Không lấy được UID từ link Facebook"):
        await svc.add_watch(500, 1, "https://www.facebook.com/unknown.dead.user | Note")

    await svc.save_profile_snapshot(
        via_url,
        fb_name="Vui Nguyễn",
        avatar_url="https://scontent.xx.fbcdn.net/v.jpg",
        avatar_file_id="fid_1",
    )
    reloaded = await svc.get_watch(500, via_url.id)
    assert (reloaded.fb_name, reloaded.avatar_url, reloaded.avatar_file_id) == (
        "Vui Nguyễn",
        "https://scontent.xx.fbcdn.net/v.jpg",
        "fid_1",
    )
    await svc.save_avatar_file_id(reloaded, "fid_1")

    checker.mapping["100088"] = CheckOutcome.LIVE
    checker.verify_mapping["100088"] = (CheckOutcome.LIVE, "Live User")
    notifier = _StubNotifier()
    scanner = WatcherScanService(repo=repo, checker=checker, lock=lock, notifier=notifier)
    c1, c2 = await asyncio.gather(scanner.scan_once(), scanner.scan_once())
    assert c1 + c2 == 1
    assert len(notifier.notified) == 1

    for idx in range(12):
        uid = str(800000 + idx)
        checker.mapping[uid] = CheckOutcome.DIE
        await svc.add_watch(600, 1, f"{uid} | Item {idx}")
    p2_items, p2_total, p2_pages = await svc.list_watches(
        600, status_filter=WatchStatus.DIE, page=2
    )
    assert (len(p2_items), p2_total, p2_pages) == (2, 12, 2)

    router = create_watch_router(svc)
    msg_handlers = {h.callback.__name__: h.callback for h in router.message.handlers}
    state = MagicMock()
    state.get_data = AsyncMock(return_value={})
    state.set_state = AsyncMock()
    bot = AsyncMock()

    for handler_name, bad_text, expected_limit in (
        ("wizard_step_note", "n" * 401, "400"),
        ("wizard_step_price", "p" * 65, "64"),
        ("wizard_step_faq", "f" * 129, "128"),
    ):
        msg = MagicMock(spec=Message)
        msg.text = bad_text
        msg.answer = AsyncMock()
        await msg_handlers[handler_name](msg, state, bot)
        msg.answer.assert_awaited_once()
        assert expected_limit in msg.answer.call_args.args[0]
        state.set_state.assert_not_awaited()

    await redis.aclose()


@pytest.mark.asyncio
async def test_continuous_die_live_lifecycle_avatar_cache_and_p0_p2_guards() -> None:
    from src.core.checker import ProxyPool
    from src.modules.bulk.service import BulkCheckService
    from src.modules.watch.handlers import _answer_watch_card  # type: ignore[reportPrivateUsage]

    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    repo = RedisWatchRepository(redis, prefix="cont")
    lock = RedisLock(redis, prefix="cont")
    checker = _StubChecker({"300001": CheckOutcome.LIVE, "300002": CheckOutcome.DIE})
    svc = WatchService(repo=repo, checker=checker, lock=lock)

    live_watch = await svc.add_watch(10, 1, "300001 | Via chính | 0 | 583 toàn vẹn")
    assert live_watch.status == WatchStatus.LIVE
    assert live_watch.live_detected_at is None
    assert live_watch.die_detected_at is None
    assert live_watch.fb_name == "Trang Linh"
    assert "Tiến trình:" not in format_watch_card(live_watch)
    assert "<b>UID</b> <code>300001</code> - <b>LIVE (chờ DIE)</b>" in format_watch_card(live_watch)
    assert [it.id for it in await repo.list_active_items()] == [live_watch.id]

    notifier = _StubNotifier()
    scanner = WatcherScanService(repo=repo, checker=checker, lock=lock, notifier=notifier)
    assert await scanner.scan_once() == 0

    checker.mapping["300001"] = CheckOutcome.DIE
    checker.verify_mapping["300001"] = (CheckOutcome.LIVE, "Still Live")
    assert await scanner.scan_once() == 0
    assert notifier.notified_die == []

    checker.verify_mapping["300001"] = (CheckOutcome.DIE, None)
    assert await scanner.scan_once() == 1
    assert len(notifier.notified_die) == 1
    died = await svc.get_watch(10, live_watch.id)
    assert died.status == WatchStatus.DIE
    assert died.die_detected_at is not None
    assert [it.id for it in await repo.list_active_items()] == [live_watch.id]
    die_card = format_die_notification(died)
    assert "🔔 THÔNG BÁO TÀI KHOẢN ĐÃ DIE!" in die_card
    assert "đã DIE" in die_card
    assert "583 toàn vẹn → DIE ❌" in die_card
    assert "Tiến trình:" not in die_card

    await redis.delete(f"cont:lock:notify:{live_watch.id}")
    checker.mapping["300001"] = CheckOutcome.LIVE
    checker.verify_mapping["300001"] = (CheckOutcome.LIVE, "Trang Linh")
    assert await scanner.scan_once() == 1
    assert len(notifier.notified) == 1
    revived = await svc.get_watch(10, live_watch.id)
    assert revived.status == WatchStatus.LIVE
    assert revived.live_detected_at is not None
    live_card = format_live_notification(revived)
    assert "🔔 THÔNG BÁO TÀI KHOẢN ĐÃ LIVE!" in live_card
    assert "583 toàn vẹn → LIVE ✅" in live_card
    assert "Tiến trình:" not in live_card

    await svc.mark_status(10, live_watch.id, WatchStatus.DONE)
    assert await repo.list_active_items() == []
    resumed = await svc.resume_watch(10, live_watch.id)
    assert resumed.status == WatchStatus.LIVE
    assert [it.id for it in await repo.list_active_items()] == [live_watch.id]

    legacy = await repo.create(
        chat_id=10,
        owner_user_id=1,
        uid="300002",
        note="Legacy",
        price="0",
        faq="",
        status=WatchStatus.DIE,
    )
    await redis.srem("cont:watches:active", str(legacy.id))
    await redis.sadd("cont:watches:die", str(legacy.id))
    assert legacy.id in {it.id for it in await repo.list_active_items()}

    cached_item = revived.model_copy(update={"avatar_file_id": "cached_fid_123"})
    fake_msg = MagicMock(spec=Message)
    fake_msg.answer_photo = AsyncMock()
    fake_msg.answer = AsyncMock()
    svc_spy = MagicMock(spec=WatchService)
    svc_spy.fetch_avatar_bytes = AsyncMock()
    await _answer_watch_card(fake_msg, cached_item, watch_service=svc_spy)
    fake_msg.answer_photo.assert_awaited_once()
    assert fake_msg.answer_photo.call_args.kwargs["photo"] == "cached_fid_123"
    svc_spy.fetch_avatar_bytes.assert_not_awaited()

    async def _task_a(ready: asyncio.Event, go_release: asyncio.Event) -> None:
        assert await lock.acquire_lock("shared_k", ttl_seconds=10) is True
        ready.set()
        await go_release.wait()
        await lock.release_lock("shared_k")

    async def _task_b() -> bool:
        return await lock.acquire_lock("shared_k", ttl_seconds=10)

    ev_ready = asyncio.Event()
    ev_release = asyncio.Event()
    t_a = asyncio.create_task(_task_a(ev_ready, ev_release))
    await ev_ready.wait()
    await redis.delete("cont:lock:shared_k")
    assert await asyncio.create_task(_task_b()) is True
    token_b = await redis.get("cont:lock:shared_k")
    ev_release.set()
    await t_a
    assert await redis.get("cont:lock:shared_k") == token_b

    bulk_svc = BulkCheckService(checker=checker)
    assert bulk_svc.reserve_chat(999) is True
    assert bulk_svc.is_chat_busy(999) is True
    assert bulk_svc.reserve_chat(999) is False
    bulk_svc.release_chat(999)
    assert bulk_svc.is_chat_busy(999) is False

    pool = ProxyPool(["http://p1:8080", "http://p2:8080"])
    assert pool.healthy_count() == 2
    pool.report_failure("http://p1:8080")
    assert pool.healthy_count() == 1
    pool.report_failure("http://p2:8080")
    assert pool.healthy_count() == 0
    pool.report_success("http://p1:8080")
    assert pool.healthy_count() == 1

    from src.core.checker import CurlCffiFacebookChecker

    kb2_new = build_wizard_keyboard(step=2, is_edit=False)
    assert [b.text for b in kb2_new.inline_keyboard[0]] == ["⬅️ Quay lại", "❌ Hủy"]
    kb2_edit = build_wizard_keyboard(step=2, min_step=2, is_edit=True)
    assert [b.text for b in kb2_edit.inline_keyboard[0]] == ["⏭ Giữ nguyên", "❌ Hủy"]
    kb3_edit = build_wizard_keyboard(step=3, min_step=2, is_edit=True)
    assert [b.text for b in kb3_edit.inline_keyboard[1]] == ["⬅️ Quay lại", "⏭ Giữ nguyên", "❌ Hủy"]
    kb4_new = build_wizard_keyboard(step=4, is_edit=False)
    assert [b.text for b in kb4_new.inline_keyboard[1]] == ["⬅️ Quay lại", "⏭ Bỏ qua", "❌ Hủy"]
    assert "hiện tại: <i>Note cũ</i>" in format_wizard_step(
        2, DealDraft(uid="10001", orig_note="Note cũ", edit_watch_id=5)
    )

    session = MagicMock()
    live_resp = MagicMock(
        status_code=200,
        json=MagicMock(
            return_value={
                "data": {
                    "height": 50,
                    "width": 50,
                    "is_silhouette": False,
                    "url": "https://scontent.xx.fbcdn.net/a.jpg",
                }
            }
        ),
    )
    session.get = AsyncMock(return_value=live_resp)
    cached_checker = CurlCffiFacebookChecker(
        session=session, verify_delay_seconds=0.0, cache_ttl_seconds=5.0
    )
    r1 = await cached_checker.check("4")
    r2 = await cached_checker.check("4")
    assert r1.outcome == CheckOutcome.LIVE
    assert r2.outcome == CheckOutcome.LIVE
    assert session.get.await_count == 1
    r3 = await cached_checker.verify_live("4")
    assert r3.outcome == CheckOutcome.LIVE
    assert session.get.await_count == 2
    await cached_checker.close()

    await redis.aclose()


@pytest.mark.asyncio
async def test_multi_platform_watch_ig_and_tiktok_uid_and_rename() -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    repo = RedisWatchRepository(redis, prefix="mpwatch")
    lock = RedisLock(redis, prefix="mpwatch")

    class _MultiWatchChecker:
        def __init__(self) -> None:
            self.outcomes: dict[tuple[Platform, str], UidCheckResult] = {
                (Platform.INSTAGRAM, "vuinguyen16003069"): UidCheckResult(
                    uid="vuinguyen16003069",
                    outcome=CheckOutcome.LIVE,
                    username="vuinguyen16003069",
                    platform_uid="55481814376",
                ),
                (Platform.TIKTOK, "kadusa38"): UidCheckResult(
                    uid="kadusa38",
                    outcome=CheckOutcome.LIVE,
                    username="kadusa38",
                    platform_uid="7046049655025468417",
                ),
                (Platform.TIKTOK, "7046049655025468417"): UidCheckResult(
                    uid="7046049655025468417",
                    outcome=CheckOutcome.LIVE,
                    username="kadusa38",
                    platform_uid="7046049655025468417",
                ),
            }

        async def check(
            self, uid: str, *, platform: Platform = Platform.FACEBOOK
        ) -> UidCheckResult:
            return self.outcomes.get(
                (platform, uid), UidCheckResult(uid=uid, outcome=CheckOutcome.DIE)
            )

        async def verify_live(
            self, uid: str, *, platform: Platform = Platform.FACEBOOK
        ) -> UidCheckResult:
            return await self.check(uid, platform=platform)

        async def fetch_profile_info(
            self, uid: str, *, platform: Platform = Platform.FACEBOOK
        ) -> tuple[str | None, str | None]:
            if platform == Platform.INSTAGRAM:
                return "Vui Nguyễn Quang", "https://scontent.cdninstagram.com/a.jpg"
            if platform == Platform.TIKTOK:
                return "kẻ đánh cắp kí ức", "https://p16-sign.tiktokcdn.com/b.jpg"
            return None, None

        async def fetch_avatar_bytes(self, url: str) -> bytes | None:
            return b"\xff\xd8\xff" if url else None

        async def resolve_uid_from_url(self, url: str) -> str | None:
            return None

        async def close(self) -> None:
            return None

    checker = _MultiWatchChecker()
    svc = WatchService(repo=repo, checker=checker, lock=lock)

    ig_item = await svc.add_watch(
        10, 1, "https://www.instagram.com/vuinguyen16003069/ | Kèo IG | 50k | 282"
    )
    assert ig_item.platform == Platform.INSTAGRAM
    assert ig_item.uid == "vuinguyen16003069"
    assert ig_item.platform_uid == "55481814376"
    assert ig_item.fb_name == "Vui Nguyễn Quang"
    ig_card = format_watch_card(ig_item)
    assert "[IG]" in ig_card
    assert "55481814376" in ig_card
    assert "Tên Instagram:" in ig_card

    tt_item = await svc.add_watch(10, 1, "https://www.tiktok.com/@kadusa38 | Kèo TT | 100k")
    assert tt_item.platform == Platform.TIKTOK
    assert tt_item.uid == "7046049655025468417"
    assert tt_item.username == "kadusa38"
    assert tt_item.platform_uid == "7046049655025468417"
    tt_card = format_watch_card(tt_item)
    assert "[TT]" in tt_card
    assert "7046049655025468417" in tt_card
    assert "Tên TikTok:" in tt_card

    notifier = _StubNotifier()
    scanner = WatcherScanService(repo=repo, checker=checker, lock=lock, notifier=notifier)
    checker.outcomes[(Platform.INSTAGRAM, "vuinguyen16003069")] = UidCheckResult(
        uid="vuinguyen16003069", outcome=CheckOutcome.DIE
    )
    checker.outcomes[(Platform.TIKTOK, "7046049655025468417")] = UidCheckResult(
        uid="7046049655025468417", outcome=CheckOutcome.DIE, platform_uid="7046049655025468417"
    )
    assert await scanner.scan_once() == 2
    assert len(notifier.notified_die) == 2

    await lock.release_lock(f"notify:{tt_item.id}")
    await redis.delete(f"mpwatch:lock:notify:{tt_item.id}")
    checker.outcomes[(Platform.TIKTOK, "7046049655025468417")] = UidCheckResult(
        uid="7046049655025468417",
        outcome=CheckOutcome.LIVE,
        username="kadusa_renamed",
        platform_uid="7046049655025468417",
    )
    assert await scanner.scan_once() == 1
    refreshed_tt = await svc.get_watch(10, tt_item.id)
    assert refreshed_tt.status == WatchStatus.LIVE
    assert refreshed_tt.username == "kadusa_renamed"

    await redis.aclose()


def test_watch_domain_multi_platform_cards_notifications_and_xss_safety() -> None:
    now = datetime.now(UTC)
    ig_item = WatchItem(
        id=11,
        chat_id=1,
        owner_user_id=2,
        uid="alice_ig",
        platform=Platform.INSTAGRAM,
        username="alice_ig",
        platform_uid="55481814376",
        fb_name="Alice <script>&",
        note="mail@example.com & <b>bold</b>",
        price="100k",
        faq="282",
        status=WatchStatus.LIVE,
        created_at=now,
    )
    card_visible = format_watch_card(ig_item)
    assert "[IG]" in card_visible
    assert "55481814376" in card_visible
    assert "&lt;script&gt;&amp;" in card_visible
    assert "&lt;b&gt;bold&lt;/b&gt;" in card_visible

    list_msg = format_watch_list(
        [ig_item], status_filter="ALL", page=1, total_pages=1, total_items=1
    )
    assert "mail@\u2060example.\u2060com" in list_msg

    card_hidden = format_watch_card(ig_item.model_copy(update={"is_hidden": True}))
    assert "<tg-spoiler>" in card_hidden

    live_msg = format_live_notification(ig_item)
    die_msg = format_die_notification(ig_item)
    assert "LIVE" in live_msg
    assert "[IG]" in live_msg
    assert "DIE" in die_msg
    assert "[IG]" in die_msg

    welcome = format_welcome_dashboard(WatchStats(total=5, die=2, live=1, done=1, cancelled=1))
    assert "Facebook, Instagram, TikTok" in welcome
    assert "<b>5</b>" in welcome


@pytest.mark.asyncio
async def test_watch_service_cross_platform_isolation_done_continue_and_error_resilience() -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    repo = RedisWatchRepository(redis, prefix="iso")
    lock = RedisLock(redis, prefix="iso")

    class _IsoChecker:
        def __init__(self) -> None:
            self.outcomes: dict[tuple[Platform, str], CheckOutcome] = {}

        async def check(
            self, uid: str, *, platform: Platform = Platform.FACEBOOK
        ) -> UidCheckResult:
            return UidCheckResult(
                uid=uid, outcome=self.outcomes.get((platform, uid), CheckOutcome.LIVE)
            )

        async def verify_live(
            self, uid: str, *, platform: Platform = Platform.FACEBOOK
        ) -> UidCheckResult:
            return await self.check(uid, platform=platform)

        async def fetch_profile_info(
            self, uid: str, *, platform: Platform = Platform.FACEBOOK
        ) -> tuple[str | None, str | None]:
            return "User", None

        async def fetch_avatar_bytes(self, url: str) -> bytes | None:
            return None

        async def resolve_uid_from_url(self, url: str) -> str | None:
            return None

        async def close(self) -> None:
            return None

    checker = _IsoChecker()
    svc = WatchService(repo=repo, checker=checker)

    fb_item = await svc.add_watch(100, 1, "1000999 | fb | 0")
    tt_item = await svc.add_watch(100, 1, "tt:1000999 | tt | 0")
    assert fb_item.id != tt_item.id
    assert fb_item.platform == Platform.FACEBOOK
    assert tt_item.platform == Platform.TIKTOK

    with pytest.raises(DuplicateWatchError):
        await svc.add_watch(100, 1, "tt:1000999 | dup | 0")

    await svc.mark_status(100, fb_item.id, WatchStatus.DONE)
    assert (await svc.get_watch(100, fb_item.id)).status == WatchStatus.DONE

    chat2_tt = await svc.add_watch(200, 2, "tt:1000999 | c2 | 0")
    checker.outcomes[(Platform.FACEBOOK, "1000999")] = CheckOutcome.DIE
    checker.outcomes[(Platform.TIKTOK, "1000999")] = CheckOutcome.DIE

    class _PartialFailNotifier(_StubNotifier):
        async def notify_die(self, item: WatchItem) -> None:
            if item.chat_id == 100:
                raise RuntimeError("transient telegram error")
            await super().notify_die(item)

    notifier = _PartialFailNotifier()
    scanner = WatcherScanService(repo=repo, checker=checker, lock=lock, notifier=notifier)
    changed = await scanner.scan_once()
    assert changed == 1
    assert (await svc.get_watch(100, fb_item.id)).status == WatchStatus.DONE
    assert (await svc.get_watch(100, tt_item.id)).status == WatchStatus.LIVE
    assert (await svc.get_watch(200, chat2_tt.id)).status == WatchStatus.DIE

    resumed = await svc.resume_watch(100, fb_item.id)
    assert resumed.status == WatchStatus.DIE
    await redis.aclose()


@pytest.mark.asyncio
async def test_watch_wizard_callbacks_skip_keep_edit_cancel_and_expired_session() -> None:
    from aiogram.fsm.context import FSMContext
    from aiogram.fsm.storage.base import StorageKey
    from aiogram.fsm.storage.memory import MemoryStorage

    from src.modules.watch.ui import WizardCallback

    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    repo = RedisWatchRepository(redis, prefix="wzcb")
    checker = _StubChecker({"100055": CheckOutcome.DIE})
    svc = WatchService(repo=repo, checker=checker)
    router = create_watch_router(svc)
    cb_handlers = {h.callback.__name__: h.callback for h in router.callback_query.handlers}
    cb_wizard = cb_handlers["cb_wizard"]

    storage = MemoryStorage()
    state = FSMContext(storage=storage, key=StorageKey(bot_id=1, chat_id=50, user_id=50))

    def _make_query() -> MagicMock:
        q = MagicMock()
        q.from_user = MagicMock(id=50)
        q.message = MagicMock(spec=Message)
        q.message.chat = MagicMock(id=50, type="private")
        q.message.message_id = 10
        q.message.photo = None
        q.message.edit_text = AsyncMock()
        q.message.edit_caption = AsyncMock()
        q.message.answer = AsyncMock(return_value=MagicMock(message_id=10))
        q.answer = AsyncMock()
        return q

    q_expired = _make_query()
    await cb_wizard(q_expired, WizardCallback(action="pick_price", value="50k"), state)
    assert q_expired.answer.call_args.kwargs.get("show_alert") is True

    q_unknown = _make_query()
    await state.update_data(wizard_draft=DealDraft(uid="100055").model_dump())
    await cb_wizard(q_unknown, WizardCallback(action="noop"), state)
    q_unknown.answer.assert_awaited_once()

    q_skip = _make_query()
    await cb_wizard(q_skip, WizardCallback(action="skip_note"), state)
    data = await state.get_data()
    assert data["wizard_draft"]["note"] == "Theo dõi nhanh"

    q_keep = _make_query()
    await cb_wizard(q_keep, WizardCallback(action="keep_price"), state)
    assert (await state.get_data())["wizard_draft"]["price"] == "0"

    q_faq = _make_query()
    await cb_wizard(q_faq, WizardCallback(action="pick_faq", value="282"), state)
    created = await svc.find_by_uid(50, "100055")
    assert created is not None
    assert created.faq == "282"

    q_cancel_new = _make_query()
    await state.update_data(wizard_draft=DealDraft(uid="100055").model_dump())
    await cb_wizard(q_cancel_new, WizardCallback(action="cancel"), state)
    assert "Đã hủy lên kèo" in q_cancel_new.message.edit_text.call_args.args[0]

    q_cancel_edit = _make_query()
    await state.update_data(
        wizard_draft=DealDraft(uid="100055", edit_watch_id=created.id, orig_note="old").model_dump()
    )
    await cb_wizard(q_cancel_edit, WizardCallback(action="cancel"), state)
    assert "100055" in q_cancel_edit.message.edit_text.call_args.args[0]

    q_cancel_missing = _make_query()
    await state.update_data(wizard_draft=DealDraft(uid="100055", edit_watch_id=99999).model_dump())
    await cb_wizard(q_cancel_missing, WizardCallback(action="cancel"), state)
    assert "Đã hủy sửa kèo" in q_cancel_missing.message.edit_text.call_args.args[0]

    await redis.aclose()
