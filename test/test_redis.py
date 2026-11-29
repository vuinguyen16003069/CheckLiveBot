from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import sys
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import fakeredis.aioredis
import pytest
from redis.asyncio import Redis

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.core.config import Settings  # noqa: E402
from src.core.redis import create_redis_client  # noqa: E402
from src.modules.watch.domain import WatchItem, WatchStatus  # noqa: E402
from src.modules.watch.service import WatchTtlPolicy  # noqa: E402


async def ainput(prompt: str = "") -> str:
    return await asyncio.to_thread(input, prompt)


async def confirm(message: str, word: str = "y") -> bool:
    answer = await ainput(f"{message} (gõ '{word}' để xác nhận): ")
    return answer.strip().lower() == word


def title(text: str) -> None:
    print(f"\n=== {text} ===\n")


async def get_all_keys(r: Redis, pattern: str = "*") -> list[str]:
    iterator = cast(AsyncIterator[str], r.scan_iter(match=pattern, count=500))
    return sorted([k async for k in iterator])


async def get_value_by_type(r: Redis, key: str, key_type: str) -> Any:
    if key_type == "string":
        raw = await r.get(key)
        if isinstance(raw, str):
            with contextlib.suppress(ValueError):
                return json.loads(raw)
        return raw
    if key_type == "hash":
        return await r.hgetall(key)
    if key_type == "list":
        return await r.lrange(key, 0, -1)
    if key_type == "set":
        return sorted(cast(set[str], await r.smembers(key)))
    if key_type == "zset":
        return await r.zrange(key, 0, -1, withscores=True)
    return f"({key_type})"


async def get_key_snapshot(r: Redis, key: str) -> dict[str, Any]:
    key_type = str(await r.type(key))
    return {
        "type": key_type,
        "ttl": await r.ttl(key),
        "value": await get_value_by_type(r, key, key_type),
    }


async def fetch_dump_dict(r: Redis, pattern: str = "*") -> dict[str, Any]:
    return {k: await get_key_snapshot(r, k) for k in await get_all_keys(r, pattern)}


def build_key_groups(keys: list[str], prefix: str = "checklivebot") -> dict[str, list[str]]:
    groups: dict[str, list[str]] = {}
    for k in keys:
        parts = k.split(":")
        grp = f"{parts[0]}:{parts[1]}" if len(parts) >= 2 and parts[0] == prefix else parts[0]
        groups.setdefault(grp, []).append(k)
    return groups


def render_tree(groups: dict[str, list[str]]) -> str:
    lines: list[str] = []
    for grp in sorted(groups):
        keys = groups[grp]
        lines.append(f"{grp} ({len(keys)} keys)")
        for i, key in enumerate(keys):
            is_last = i == len(keys) - 1
            lines.append(f"{'└──' if is_last else '├──'} {key.removeprefix(grp + ':')}")
    return "\n".join(lines)


def _percent_line(label: str, used: float, total: float, unit_free: str) -> str:
    pct = used / total * 100
    return f"  {label:<18}{pct:.4f}% (còn trống: {unit_free})"


async def show_db_capacity(r: Redis, prefix: str) -> None:
    title("DUNG LƯỢNG REDIS")
    try:
        info: dict[str, Any] = await r.info()
        keys = await get_all_keys(r)
    except Exception as exc:
        print(f"Lỗi khi lấy thông tin Redis: {exc}\n")
        return

    na = "N/A"
    print(f"  {'Tổng số key:':<18}{len(keys)}")
    print(f"  {'RAM đã dùng:':<18}{info.get('used_memory_human', na)}")
    print(f"  {'RAM tối đa:':<18}{info.get('maxmemory_human', na)}")

    used_mem = float(info.get("used_memory") or 0)
    max_mem = float(info.get("maxmemory") or 0)
    if max_mem > 0:
        free_mb = max(0.0, (max_mem - used_mem) / (1024 * 1024))
        print(_percent_line("Tỷ lệ RAM:", used_mem, max_mem, f"{free_mb:.2f} MB"))

    if info.get("total_data_size_human"):
        print(f"  {'Data size đã dùng:':<18}{info['total_data_size_human']}")
        print(f"  {'Data size tối đa:':<18}{info.get('max_data_size_human', na)}")
    with contextlib.suppress(ValueError, TypeError):
        used = float(info["total_data_size"])
        total = float(info["max_data_size"])
        if total > 0:
            print(
                _percent_line("Tỷ lệ data size:", used, total, f"{100 - used / total * 100:.4f}%")
            )

    print(f"  {'Phiên bản Redis:':<18}{info.get('redis_version', na)}")
    print(f"  {'Uptime:':<18}{info.get('uptime_in_days', 0)} ngày")

    groups = build_key_groups(keys, prefix=prefix)
    if groups:
        print("\nCây key:\n")
        print(render_tree(groups))
    print()


async def show_json_dump(r: Redis, pattern: str = "*") -> dict[str, Any]:
    title(f"JSON DUMP (pattern: {pattern})")
    dump = await fetch_dump_dict(r, pattern=pattern)
    print(json.dumps(dump, indent=2, ensure_ascii=False))
    print(f"\nĐã lấy {len(dump)} key.\n")
    return dump


def save_dump_file(filename: str, data: dict[str, Any]) -> str:
    target = Path(filename).resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    return str(target)


async def export_to_json(
    r: Redis,
    pattern: str = "*",
    filename: str | None = None,
    label: str = "dump",
) -> str:
    if not filename:
        filename = f"redis_{label}_{datetime.now(UTC).strftime('%Y%m%d_%H%M%S')}.json"
    elif not filename.endswith(".json"):
        filename += ".json"

    print("Đang tải dữ liệu từ Redis...")
    dump = await fetch_dump_dict(r, pattern=pattern)
    path = await asyncio.to_thread(save_dump_file, filename, dump)
    print(f"Đã xuất {len(dump)} key ra: {path}\n")
    return path


async def delete_key_by_name(r: Redis, key_name: str) -> None:
    if await r.delete(key_name):
        print(f"Đã xóa key '{key_name}'.\n")
    else:
        print(f"Không tìm thấy key '{key_name}'.\n")


async def delete_group_keys(r: Redis, group_name: str) -> None:
    keys = await get_all_keys(r, f"{group_name}:*")
    if not keys:
        print(f"Không có key nào trong nhóm '{group_name}:*'.\n")
        return
    deleted = await r.delete(*keys)
    print(f"Đã xóa {deleted} key trong nhóm '{group_name}:*'.\n")


async def flush_all_database(r: Redis) -> None:
    await r.flushdb()
    print("Đã xóa sạch toàn bộ Redis DB.\n")


async def _set_ttl(r: Redis, key: str, seconds: int) -> None:
    if seconds == 0:
        await r.persist(key)
    else:
        await r.expire(key, seconds)


async def _prune_stale_uids(r: Redis, key: str, prefix: str) -> int:
    mapping = cast(dict[str, str], await r.hgetall(key))
    if not mapping:
        return 0
    uids = list(mapping)
    raws = await r.mget([f"{prefix}:watch:{mapping[u]}" for u in uids])
    stale = [u for u, raw in zip(uids, raws, strict=True) if not raw]
    if stale:
        await r.hdel(key, *stale)
    return len(stale)


async def sync_existing_ttls(
    r: Redis,
    prefix: str = "checklivebot",
    policy: WatchTtlPolicy | None = None,
) -> dict[str, int]:
    policy = policy or WatchTtlPolicy()
    summary = {"seq": 0, "pref": 0, "watch": 0, "index": 0, "stale_uids_pruned": 0}
    now = datetime.now(UTC)

    seq_key = f"{prefix}:seq:watch_id"
    die_key = f"{prefix}:watches:die"
    pref_prefix = f"{prefix}:pref:hidden:"
    watch_prefix = f"{prefix}:watch:"
    chat_watches_prefix = f"{prefix}:watches:chat:"
    chat_uid_prefix = f"{prefix}:chat_uid:"

    for key in await get_all_keys(r, f"{prefix}:*"):
        if key == seq_key:
            await _set_ttl(r, key, policy.seq_ttl_seconds)
            summary["seq"] += 1

        elif key.startswith(pref_prefix):
            await r.expire(key, policy.pref_ttl_seconds)
            summary["pref"] += 1

        elif key.startswith(watch_prefix):
            raw = await r.get(key)
            if isinstance(raw, str):
                with contextlib.suppress(ValueError):
                    item = WatchItem.model_validate_json(raw)
                    await r.expire(key, policy.remaining_ttl(item, now=now))
                    summary["watch"] += 1

        elif key == die_key:
            await r.expire(key, policy.die_ttl_seconds)
            summary["index"] += 1

        elif key.startswith(chat_watches_prefix):
            if ":status:" in key:
                with contextlib.suppress(ValueError):
                    status = WatchStatus(key.rsplit(":status:", 1)[-1])
                    await r.expire(key, policy.seconds_for_status(status))
                    summary["index"] += 1
            else:
                await r.expire(key, policy.max_watch_ttl_seconds)
                summary["index"] += 1

        elif key.startswith(chat_uid_prefix):
            await r.expire(key, policy.max_watch_ttl_seconds)
            summary["stale_uids_pruned"] += await _prune_stale_uids(r, key, prefix)
            summary["index"] += 1

    return summary


async def show_group_details(r: Redis, group_name: str) -> None:
    pattern = f"{group_name}:*"
    dump = await show_json_dump(r, pattern=pattern)

    action = (
        (await ainput("[e] Xuất JSON nhóm này | [d] Xóa nhóm | [Enter] Bỏ qua: ")).strip().lower()
    )
    if action == "e":
        await export_to_json(r, pattern=pattern, label=group_name.replace(":", "_"))
    elif action == "d" and await confirm(f"Xóa {len(dump)} key trong nhóm '{pattern}'?"):
        await delete_group_keys(r, group_name)


MENU_FIXED = (
    "1. Xem dung lượng & cây key",
    "2. Xuất toàn bộ DB ra file JSON",
    "3. Xem JSON dump toàn bộ",
    "4. Xóa key theo tên",
    "5. Xóa toàn bộ DB",
)
GROUP_START = len(MENU_FIXED) + 1


def print_menu(groups: dict[str, list[str]]) -> None:
    print("\n--- CHECKLIVEBOT: REDIS MANAGER ---")
    for line in MENU_FIXED:
        print(f"  {line}")
    for i, grp in enumerate(sorted(groups)):
        print(f"  {GROUP_START + i}. Xem nhóm {grp}:* ({len(groups[grp])} keys)")
    print("  0. Thoát")


async def run_interactive_menu(r: Redis, prefix: str) -> None:
    try:
        if not await r.ping():
            print("Không kết nối được Redis. Kiểm tra REDIS_URL trong .env")
            return
    except Exception as exc:
        print(f"Lỗi kết nối Redis: {exc}")
        return

    while True:
        groups = build_key_groups(await get_all_keys(r), prefix=prefix)
        group_names = sorted(groups)
        print_menu(groups)

        try:
            choice = (await ainput("\nNhập lựa chọn: ")).strip().lower()
        except (KeyboardInterrupt, EOFError):
            break

        if choice in ("0", "q", "exit", "quit"):
            break
        if choice == "1":
            await show_db_capacity(r, prefix)
        elif choice == "2":
            name = (await ainput("Tên file (Enter = tự đặt theo ngày giờ): ")).strip()
            await export_to_json(r, filename=name or None)
        elif choice == "3":
            await show_json_dump(r)
        elif choice == "4":
            key = (await ainput("Tên key cần xóa: ")).strip()
            if key and await confirm(f"Xóa '{key}'?"):
                await delete_key_by_name(r, key)
        elif choice == "5":
            if await confirm("XÓA TOÀN BỘ DB?", word="flush"):
                await flush_all_database(r)
        elif choice.isdigit() and 0 <= int(choice) - GROUP_START < len(group_names):
            await show_group_details(r, group_names[int(choice) - GROUP_START])
        else:
            print("Lựa chọn không hợp lệ.")

    print("Tạm biệt!")


def build_ttl_policy(settings: Settings) -> WatchTtlPolicy:
    return WatchTtlPolicy(
        die_days=settings.ttl_die_days,
        live_days=settings.ttl_live_days,
        done_days=settings.ttl_done_days,
        cancelled_days=settings.ttl_cancelled_days,
        pref_days=settings.ttl_pref_days,
        seq_days=settings.ttl_seq_days,
    )


async def main() -> None:
    parser = argparse.ArgumentParser(description="CheckLiveBot Upstash Redis Manager")
    parser.add_argument("--info", action="store_true", help="Xem dung lượng và cây key")
    parser.add_argument("--dump", action="store_true", help="In JSON dump toàn bộ Redis")
    parser.add_argument("--export", nargs="?", const="", help="Xuất Redis ra file JSON")
    parser.add_argument("--sync-ttl", action="store_true", help="Đồng bộ lại TTL chuẩn")
    parser.add_argument("--pattern", default="*", help="Pattern lọc khi dump/export")
    args = parser.parse_args()

    settings = Settings()
    r = create_redis_client(settings.redis_url)
    try:
        if args.info:
            await show_db_capacity(r, settings.redis_key_prefix)
        elif args.dump:
            await show_json_dump(r, pattern=args.pattern)
        elif args.export is not None:
            await export_to_json(r, pattern=args.pattern, filename=args.export or None)
        elif args.sync_ttl:
            summary = await sync_existing_ttls(
                r, settings.redis_key_prefix, build_ttl_policy(settings)
            )
            print(f"Đã đồng bộ TTL: {summary}\n")
        else:
            await run_interactive_menu(r, settings.redis_key_prefix)
    finally:
        await r.aclose()


@pytest.mark.asyncio
async def test_redis_manager_helpers_offline(tmp_path: Path) -> None:
    r = fakeredis.aioredis.FakeRedis(decode_responses=True)
    await r.set(
        "checklivebot:watch:1",
        json.dumps({"id": 1, "uid": "100099", "status": "DIE"}),
        ex=3600,
    )
    await r.set("checklivebot:raw:long", "x" * 250)
    await r.hset("checklivebot:chat_uid:100", "100099", "1")
    await r.rpush("checklivebot:list:1", "a", "b")
    await r.sadd("checklivebot:watches:die", "2", "1")
    await r.zadd("checklivebot:watches:chat:100", {"1": 1234.5})

    keys = await get_all_keys(r)
    assert len(keys) == 6

    groups = build_key_groups(keys, prefix="checklivebot")
    assert "checklivebot:watch" in groups
    assert "checklivebot:chat_uid" in groups
    assert "checklivebot:watches" in groups

    tree = render_tree(groups)
    assert "checklivebot:watches (2 keys)" in tree
    assert "├── chat:100" in tree
    assert "└── die" in tree
    assert "└── 1" in tree

    full_snap = await get_key_snapshot(r, "checklivebot:raw:long")
    assert full_snap["value"] == "x" * 250

    dump = await fetch_dump_dict(r)
    assert dump["checklivebot:watch:1"]["type"] == "string"
    assert dump["checklivebot:watch:1"]["value"]["uid"] == "100099"
    assert dump["checklivebot:chat_uid:100"]["value"] == {"100099": "1"}
    assert dump["checklivebot:list:1"]["value"] == ["a", "b"]
    assert dump["checklivebot:watches:die"]["value"] == ["1", "2"]
    assert dump["checklivebot:watches:chat:100"]["value"] == [("1", 1234.5)]

    out_file = await asyncio.to_thread(save_dump_file, str(tmp_path / "backup.json"), dump)
    saved_text = await asyncio.to_thread(Path(out_file).read_text, "utf-8")
    assert json.loads(saved_text)["checklivebot:watch:1"]["value"]["uid"] == "100099"

    await delete_key_by_name(r, "checklivebot:raw:long")
    assert await r.exists("checklivebot:raw:long") == 0
    await delete_group_keys(r, "checklivebot:watches")
    assert await get_all_keys(r, "checklivebot:watches:*") == []

    await flush_all_database(r)
    assert await get_all_keys(r) == []

    now = datetime.now(UTC)
    item_cancelled = WatchItem(
        id=10,
        chat_id=100,
        owner_user_id=1,
        uid="100010",
        note="Cancelled",
        price="0",
        status=WatchStatus.CANCELLED,
        created_at=now,
        last_checked_at=now,
        completed_at=now,
    )
    await r.set("checklivebot:seq:watch_id", "10", ex=90 * 86400)
    await r.set("checklivebot:pref:hidden:100", "1", ex=90 * 86400)
    await r.set("checklivebot:watch:10", item_cancelled.model_dump_json(), ex=90 * 86400)
    await r.zadd("checklivebot:watches:chat:100", {"10": now.timestamp()})
    await r.zadd("checklivebot:watches:chat:100:status:CANCELLED", {"10": now.timestamp()})
    await r.hset("checklivebot:chat_uid:100", "100010", "10")
    await r.hset("checklivebot:chat_uid:100", "999999", "999")

    summary = await sync_existing_ttls(r, "checklivebot", WatchTtlPolicy())
    assert summary == {"seq": 1, "pref": 1, "watch": 1, "index": 3, "stale_uids_pruned": 1}
    assert await r.ttl("checklivebot:seq:watch_id") == -1
    assert 364 * 86400 < await r.ttl("checklivebot:pref:hidden:100") <= 365 * 86400
    assert 13 * 86400 < await r.ttl("checklivebot:watch:10") <= 14 * 86400
    assert 13 * 86400 < await r.ttl("checklivebot:watches:chat:100:status:CANCELLED") <= 14 * 86400
    assert 89 * 86400 < await r.ttl("checklivebot:watches:chat:100") <= 90 * 86400
    assert await r.hgetall("checklivebot:chat_uid:100") == {"100010": "10"}
    await r.aclose()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, EOFError):
        print("\nTạm biệt!")
