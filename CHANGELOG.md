# Changelog

Ghi nhận các mốc thay đổi chính của **CheckLiveBot** (mới nhất ở trên).

## [2.0.0] — 2026-11-29 (`e498749` → hiện tại)
- **Nâng cấp đa nền tảng Facebook · Instagram · TikTok (1 phương án tối ưu/nền tảng, không cần cookie/đăng nhập):**
  - Thêm `Platform` (`FACEBOOK`, `INSTAGRAM`, `TIKTOK`) và `canonical_target_key` trong `src/core/ports.py`; hỗ trợ tự động nhận diện link & prefix (`ig:...`, `tt:...`) trên cả Check nhanh, Bulk Check, Wizard 4 bước, `/add` và `ThrottlingMiddleware` trong group.
  - **Instagram (`_ig_check`):** 1 request trực tiếp `instagram.com/{username}/` (`impersonate="chrome"`) lấy đồng thời `LIVE/DIE`, tên hiển thị, avatar và `profile_id`; login wall / `429` trả `ERROR`.
  - **TikTok (`_tt_check`):** UID số qua `/share/user/{uid}` (`allow_redirects=False`, ~`48 B`, miễn nhiễm đổi username) và username qua `/@{username}` (`UA: WhatsApp/2.23.20.0`) lấy tên, avatar và TikTok UID.
- **Theo dõi kèo liên tục 2 chiều (`DIE ↔ LIVE` tới khi bấm `Done`, `Hủy kèo` hoặc `Xóa kèo`):**
  - Chuyển sang chỉ mục `watches:active` trong `RedisWatchRepository`, hỗ trợ quét nền và thông báo cả 2 chiều `DIE → LIVE` và `LIVE → DIE` kèm xác minh kép 2 lớp độc lập.
  - Bổ sung `src/core/telegram.py` (`is_actor_authorized`) kiểm tra quyền tương tác nút inline, tinh gọn bố cục thẻ kèo và bảng điều khiển chào mừng đa nền tảng.
- **Bảo mật & độ tin cậy (P0/P2 Hardening):**
  - Thêm `REDIS_SSL_VERIFY` (mặc định `true`) xác thực chứng chỉ TLS cho `rediss://`.
  - Nâng cấp `RedisLock` dùng `owner_token` theo từng task + Lua script giải phóng khóa nguyên tử, ngăn giải phóng nhầm khóa giữa các task song song.
  - Bổ sung kiểm tra SSRF allowlist chặt (`_is_allowed_fb_url`) và che thông tin xác thực proxy trong log (`_redact_proxy_auth`).
- **Tái cấu trúc & tinh gọn mã nguồn:**
  - Chuẩn hóa bố cục toàn dự án theo trình tự `hàm tiện ích → hàm chính`; tái cấu trúc `src/core/checker.py` thành 1 hàm chính duy nhất cho mỗi nền tảng (`_fb_check`, `_ig_check`, `_tt_check`), dùng `secrets.randbelow` cho jitter backoff và xóa sạch toàn bộ comment thừa.
  - Mở rộng bộ kiểm thử từ 65 → **92 unit tests** (`ruff check`, `ruff format --check`, `pyright` strict đều đạt `0` lỗi / `0` cảnh báo).

## [1.3.0] — 2026-11-25 15:59–16:18 (`4e9ba6f` → `0cc6013`)
- **Fix lấy tên & ảnh công khai trên IP server:** Tách `_profile_session` sạch (`WhatsApp/2.23.20.0`, `default_headers=False`) gọi thẳng OpenGraph SSR, bỏ cache `(None, None)`, dừng đọc sớm khi đủ `og:title` + `og:image` (tối đa `256 KB`), lọc tiêu đề login tiếng Việt/Anh.
- **Loại bỏ fallback chồng chéo:** Chỉ gọi 1 URL duy nhất (`www.facebook.com/profile.php?id={uid}`), bỏ `m.facebook.com` và `twitter:*`; gửi ảnh Telegram trực tiếp bằng `BufferedInputFile` (hoặc tái dùng `avatar_file_id`), gộp helper `_resolve_watch_photo`; nút `🔄 Check lại` tự nâng cấp tin nhắn lên có ảnh.
- **Tăng cường test:** 49 → **65 unit tests** (độ phủ **97%**), bao phủ vòng đời `run_bot`, cache eviction, hủy task đang bay và các nhánh biên bulk/watch.

## [1.2.0] — 2026-11-25 00:18–11:57 (`fad0da6` → `3429a2d`)
- Thêm chính sách **TTL phân tầng Redis** (`WatchTtlPolicy`: DIE 90d, LIVE 60d, DONE 30d, CANCELLED 14d, pref 365d, seq vĩnh viễn) và lệnh `--sync-ttl` trong `test/test_redis.py`.
- Tinh gọn UI/handlers cho module `watch` và `bulk`.

## [1.1.0] — 2026-11-24 00:44–22:16 (`e312e08` → `e72303f`)
- Thêm lấy tên & avatar công khai, lưu `avatar_file_id` tái sử dụng.
- Thêm **Health-aware `ProxyPool`** (cooldown `15s → 60s`), **Singleflight** gộp request trùng UID, adaptive backoff `429` và **xác minh kép 2 lớp** (`check` + `verify_live`).
- Tối ưu Redis bằng `pipeline`/`MGET` (giảm 2–3× round-trip với Upstash) và mở rộng bộ unit tests.

## [1.0.1] — 2026-11-23 00:02–21:01 (`e23a9ae` → `3c2af8e`)
- Hoàn thiện `CurlCffiFacebookChecker`, **Bulk Check** tối đa 50.000 UID (`UID/s`, `ETA`, nút dừng job, xuất `result_<job_id>.txt`).
- Hoàn thiện **Wizard 4 bước** (`UID → Ghi chú → Giá → FAQ`), lọc/phân trang danh sách, spoiler ẩn thông tin và `🔄 Quét lại DIE`.
- Thêm CLI quản trị & sao lưu Upstash Redis (`test/test_redis.py`), cập nhật `Procfile` sang `worker: python main.py`.

## [1.0.0] — 2026-11-22 17:31–23:55 (`cd90d40` → `eaa11f0`)
- Khởi tạo **CheckLiveBot** theo kiến trúc **Modular Clean Architecture** (`src/core/`, `src/modules/bulk/`, `src/modules/watch/`).
- Thêm `ThrottlingMiddleware`, `RedisLock`, Docker/Compose/Heroku deploy và bộ QA (`ruff`, `pyright` strict, `pytest`).
