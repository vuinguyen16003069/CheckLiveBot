# CheckLiveBot

[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![aiogram 3](https://img.shields.io/badge/aiogram-3.x-26A5E4?logo=telegram&logoColor=white)](https://docs.aiogram.dev/)
[![Redis](https://img.shields.io/badge/Redis-Tiered%20TTL-DC382D?logo=redis&logoColor=white)](https://redis.io/)
[![Ruff](https://img.shields.io/badge/Code%20Style-Ruff-D7FF64?logo=ruff&logoColor=black)](https://docs.astral.sh/ruff/)
[![Pyright Strict](https://img.shields.io/badge/Types-Pyright%20Strict-3178C6?logo=typescript&logoColor=white)](https://github.com/microsoft/pyright)
[![Deploy](https://img.shields.io/badge/Deploy-Docker%20%26%20Heroku-430098?logo=docker&logoColor=white)](https://www.docker.com/)

Telegram Bot kiểm tra trạng thái **LIVE / DIE đa nền tảng (Facebook · Instagram · TikTok)** tốc độ cao và **theo dõi kèo liên tục 2 chiều (`DIE ↔ LIVE` cho tới khi bấm `Done`, `Hủy kèo` hoặc `Xóa kèo`)**, thiết kế theo kiến trúc **Single-Process Asyncio Modular Clean Architecture** tối giản phụ thuộc thư viện, dùng **Redis** lưu kèo với **TTL phân tầng tự dọn rác** (`DIE` 90d, `LIVE` 60d, `DONE` 30d, `CANCELLED` 14d, `pref` 365d, `seq` vĩnh viễn) và **`curl_cffi`** giả lập TLS trình duyệt Chrome.

---

## Mục lục

- [Tính năng nổi bật](#tính-năng-nổi-bật)
- [Tech Stack (Tối giản phụ thuộc)](#tech-stack-tối-giản-phụ-thuộc)
- [Kiến trúc Modular Clean Architecture](#kiến-trúc-modular-clean-architecture)
- [Luồng hoạt động chi tiết](#luồng-hoạt-động-chi-tiết)
  - [1. Tổng quan hệ thống & vòng đời khởi chạy](#1-tổng-quan-hệ-thống--vòng-đời-khởi-chạy)
  - [2. Luồng Check đa nền tảng (FB / IG / TikTok), Singleflight & ProxyPool](#2-luồng-check-đa-nền-tảng-fb--ig--tiktok-singleflight--proxypool)
  - [3. Luồng Bulk Check 10.000 – 50.000 mục tiêu](#3-luồng-bulk-check-10000--50000-mục-tiêu)
  - [4. Luồng theo dõi kèo liên tục `DIE ↔ LIVE` (xác minh 2 lớp)](#4-luồng-theo-dõi-kèo-liên-tục-die--live-xác-minh-2-lớp)
- [Bộ lệnh & Nút bấm Telegram](#bộ-lệnh--nút-bấm-telegram)
- [Lấy Redis miễn phí từ Upstash](#lấy-redis-miễn-phí-từ-upstash)
- [Hướng dẫn cấu hình `.env` chuẩn](#hướng-dẫn-cấu-hình-env-chuẩn)
- [Chạy Local, Docker Compose & Heroku](#chạy-local-docker-compose--heroku)
- [Quản trị Redis & Kiểm thử](#quản-trị-redis--kiểm-thử)

---

## Tính năng nổi bật

- **Đa nền tảng `Facebook · Instagram · TikTok` (1 phương án tối ưu/nền tảng, không cần đăng nhập/cookie):**
  - **Facebook:** Graph Picture API + OpenGraph SSR (`UA: WhatsApp/2.23.20.0`, dừng đọc sớm `<head>` tối đa `256 KB`) + tự động resolve UID từ link FB (bảo vệ SSRF allowlist `facebook.com`, `fb.com`, `fb.watch`).
  - **Instagram:** 1 request trực tiếp `instagram.com/{username}/` (`impersonate="chrome"`) lấy đồng thời trạng thái `LIVE/DIE`, tên hiển thị, avatar và `profile_id`; nhận diện login wall / `429` trả `ERROR`.
  - **TikTok:** UID số qua `/share/user/{uid}` (`allow_redirects=False`, ~`48 B`, miễn nhiễm đổi username) và username qua `/@{username}` (`UA: WhatsApp/2.23.20.0`) lấy tên, avatar và TikTok UID.
- **Dùng ngay cho chat riêng & group:** Dữ liệu cô lập tuyệt đối theo `chat_id`, kèm `ThrottlingMiddleware` chống spam theo cửa sổ trượt trong RAM (`0` lệnh Redis) và `is_actor_authorized` bảo vệ thao tác nút inline.
- **Check nhanh & Check hàng loạt tối đa `50.000` mục tiêu:**
  - Dán thẳng **UID / link Facebook, Instagram (`ig:...`), TikTok (`tt:...`)** hoặc `/check <mục tiêu>` để kiểm tra tức thì — tự động lấy **tên & ảnh đại diện công khai**, gửi trực tiếp `BufferedInputFile`, cache `avatar_file_id` trên Telegram, bấm **`🔄 Check lại`** tự cập nhật ảnh khi tài khoản về `LIVE`.
  - Dán **nhiều dòng** hoặc gửi file `.txt` (tối đa `10 MB`) → parse & lọc trùng siêu nhanh (đẩy sang worker thread với file lớn) → quét song song trong RAM (`0` overhead Redis) → cập nhật thanh tiến độ kèm tốc độ, `ETA` và nút **`🛑 Dừng check`** → xuất gọn **1 file** `result_<job_id>.txt`.
- **Độ chính xác cao & Chống chặn (Anti-Ban):**
  - `curl_cffi` giả lập Chrome TLS JA3/JA4, chế độ **stateless** (`discard_cookies=True`), split timeout `(connect, read)` để fail-fast khi proxy treo.
  - **Health-aware `ProxyPool`**: tự động đưa proxy lỗi/`429` vào cooldown (`15s → 60s`), ưu tiên xoay vòng qua proxy khỏe.
  - **Singleflight & TTL Cache ngắn**: gộp các request trùng `(platform, uid)` đang bay thành 1 HTTP request duy nhất; phân loại chuẩn **3 trạng thái `LIVE` / `DIE` / `ERROR`** — lỗi tạm thời tự retry đổi proxy và trả `ERROR`, **tuyệt đối không báo nhầm `DIE`**.
- **Theo dõi kèo tự động 2 chiều `DIE ↔ LIVE`:**
  - Lên kèo bằng **Wizard 4 bước** (`UID/Link → Ghi chú → Giá → FAQ`) hoặc lệnh `/add <UID/Link> | ghi chú | giá | FAQ`.
  - Vòng quét nền độ trễ thấp (`15s`) trên tập `watches:active`, gom trùng theo `(platform, uid)` giữa nhiều chat, **xác minh kép 2 lớp độc lập (`check` + `verify_live`)**, báo tức thì cả **`DIE → LIVE`** lẫn **`LIVE → DIE`** cho đến khi người dùng bấm **`✅ Done kèo`**, **`❌ Hủy kèo`** hoặc **`🗑 Xóa`**.
  - Khóa `RedisLock` theo token từng task (Lua script giải phóng nguyên tử) chống gửi đúp; tối ưu `pipeline`/`MGET` giảm 2–3× round-trip với Upstash.

---

## Tech Stack (Tối giản phụ thuộc)

Dự án chỉ giữ lại đúng **4 thư viện runtime cốt lõi** (+ `pydantic` đi kèm sẵn bởi `aiogram`):

| Thành phần | Công nghệ | Vai trò |
|---|---|---|
| **Runtime & Packaging** | Python `3.12+`, `uv`, `uvloop` *(Linux)* | Quản lý lockfile `uv.lock`; `uvloop` tăng tốc I/O 2–4× trên Linux/Docker/Heroku |
| **Telegram Bot** | `aiogram 3.x` | Async 100%, Long Polling, FSM `MemoryStorage` có khôi phục draft từ tin nhắn |
| **HTTP & Anti-Ban** | `curl_cffi` | Giả lập Chrome TLS JA3/JA4, HTTP/2, stateless cookie, HTTP/SOCKS5 proxy |
| **Lưu trữ & Khóa** | `redis` (`redis.asyncio`) | Lưu kèo (`String`/`Hash`/`Set`/`ZSet`, TTL phân tầng) & `RedisLock` (`SET NX EX` + Lua token) |
| **Config & Logging** | `pydantic` + Python stdlib (`logging`, `pathlib`) | Validate `.env` ngay khi khởi động; formatter `console` (dev) & `json` (prod) |
| **Quality Assurance** *(dev)* | `ruff`, `pyright` (strict), `pytest`, `pytest-cov`, `fakeredis` | Lint, format, kiểm tra kiểu nghiêm ngặt (`0` lỗi) và **92 unit tests** chạy offline |

---

## Kiến trúc Modular Clean Architecture

Mã nguồn tách rõ **hạ tầng lõi dùng chung (`src/core/`)** và **các feature module độc lập (`src/modules/`)**. Mọi module đều tuân thủ chiều phụ thuộc một chiều: **`handlers → service → domain / core.ports`**.

```text
CheckLiveBot/
├── main.py                         # Entrypoint duy nhất: uvloop + Settings + logging + run_bot()
├── src/
│   ├── core/                       # Hạ tầng lõi & Port dùng chung
│   │   ├── config.py               # Settings (.env stdlib + Pydantic, REDIS_SSL_VERIFY) & logging
│   │   ├── ports.py                # Platform (FB/IG/TT), CheckOutcome, UidCheckResult & Protocols
│   │   ├── redis.py                # Redis client (TLS rediss:// xác thực mặc định) & RedisLock (Lua token)
│   │   ├── checker.py              # CurlCffiFacebookChecker + ProxyPool + 3 hàm chính (_fb_check, _ig_check, _tt_check)
│   │   ├── middleware.py           # ThrottlingMiddleware (RAM sliding window, nhận diện FB/IG/TT trong group)
│   │   ├── telegram.py             # Kiểm tra quyền tương tác callback/group (is_actor_authorized)
│   │   └── runtime.py              # Khởi chạy aiogram Dispatcher polling + vòng quét watcher nền
│   └── modules/                    # Feature modules độc lập
│       ├── watch/                  # Module 1: Theo dõi kèo liên tục DIE <-> LIVE
│       │   ├── domain.py           # WatchItem, WatchStats, parser đa nền tảng & format thẻ HTML/thông báo
│       │   ├── service.py          # WatchService, WatcherScanService & RedisWatchRepository (watches:active)
│       │   ├── ui.py               # Reply/Inline keyboards, Wizard FSM 4 bước & CallbackData
│       │   └── handlers.py         # /start, /help, /add, /list, /stats, /cancel & callbacks
│       └── bulk/                   # Module 2: Check nhanh & Bulk file .txt (tối đa 50k mục tiêu)
│           ├── domain.py           # BulkSummary, parser FB/IG/TT, progress (tốc độ, ETA) & file kết quả
│           ├── service.py          # BulkCheckService (iter worker pool, progress task, hủy job)
│           └── handlers.py         # /check, smart plain-text, nhận file .txt & TelegramBulkNotifier
├── test/
│   ├── test_core.py                # Config, checker FB/IG/TT, SSRF allowlist, ProxyPool, Singleflight, RedisLock
│   ├── test_watch.py               # Watch domain/UI/service, theo dõi 2 chiều DIE<->LIVE, lock, TTL & filters
│   ├── test_bulk.py                # Parse 10k+ mục tiêu, BulkCheckService, hủy job & flood cooldown
│   └── test_redis.py               # Công cụ CLI quản trị/sao lưu Redis + unit test offline
├── Dockerfile                      # Multi-stage build siêu gọn bằng uv (--no-dev)
├── docker-compose.yml              # bot + redis 7 (AOF)
├── Procfile                        # Heroku: worker (python main.py)
├── .python-version                 # Ghim Python 3.12
├── .env.example
├── pyproject.toml                  # Dependencies tối giản + cấu hình ruff, pyright (strict), pytest
└── uv.lock                         # Chốt phiên bản & SHA256 toàn bộ cây phụ thuộc
```

---

## Luồng hoạt động chi tiết

### 1. Tổng quan hệ thống & vòng đời khởi chạy

Khi chạy `python main.py`:
1. Kích hoạt `uvloop` (nếu chạy trên Linux/Docker/Heroku), nạp `.env` + `os.environ` qua `Settings`, khởi tạo `logging`.
2. Kết nối Redis (bật xác thực TLS mặc định cho `rediss://`) và kiểm tra `PING` (nếu lỗi sẽ tự đóng kết nối sạch trước khi thoát).
3. Khởi tạo các thành phần dùng chung (`CurlCffiFacebookChecker`, `RedisLock`, `RedisWatchRepository`) và bơm vào `WatchService`, `BulkCheckService`, `WatcherScanService`.
4. Đăng ký `ThrottlingMiddleware`, gắn `watch_router` và `bulk_router` vào `Dispatcher`, khởi chạy song song **Telegram Long Polling** và **vòng quét nền `watcher-loop`** trong cùng 1 event loop.
5. Khi nhận tín hiệu dừng (`SIGINT`/`SIGTERM`), tắt tuần tự `watcher-loop` → hủy các job bulk đang chạy → đóng `AsyncSession`, `Bot`, `Redis`.

```mermaid
flowchart LR
    U["Telegram User / Group"] --> MW["ThrottlingMiddleware (RAM Sliding Window)"]
    MW --> WR["watch/handlers.py"]
    MW --> BR["bulk/handlers.py"]

    WR --> WS["WatchService"]
    BR --> BS["BulkCheckService (In-Memory Pool)"]
    LOOP["watcher-loop (mỗi 15s)"] --> SCAN["WatcherScanService"]

    WS --> REPO["RedisWatchRepository + RedisLock"]
    SCAN --> REPO
    REPO --> REDIS[("Redis / Upstash (Tiered TTL)")]

    WS --> CHK["CurlCffiFacebookChecker (Singleflight + ProxyPool)"]
    BS --> CHK
    SCAN --> CHK
    CHK --> EXT["Facebook / Instagram / TikTok"]

    SCAN -->|"Báo kèo DIE ↔ LIVE (xác minh 2 lớp)"| U
    BS -->|"Progress (tốc độ, ETA) + result.txt"| U
```

### 2. Luồng Check đa nền tảng (FB / IG / TikTok), Singleflight & ProxyPool

Mỗi yêu cầu `check(uid, platform=...)` đi qua 4 lớp bảo vệ để vừa đạt tốc độ tối đa vừa không báo sai:

```mermaid
flowchart TD
    IN["check(uid, platform)"] --> CACHE{"Còn trong TTL Cache\nhoặc đang có request bay?"}
    CACHE -- Có --> WAIT["Trả cache / asyncio.shield(task)\nGộp request trùng"]
    CACHE -- Không --> POOL["Health-aware ProxyPool\nChọn proxy khỏe (né proxy cooldown)"]
    POOL --> DISP{"Nền tảng"}

    DISP -- "Facebook" --> FB["_fb_check\nGraph Picture API + Retry jitter"]
    DISP -- "Instagram" --> IG["_ig_check\ninstagram.com/{user}/ (Chrome TLS)"]
    DISP -- "TikTok" --> TT["_tt_check\nUID: /share/user/{uid} (48 B)\nUser: /@{user} (WhatsApp UA)"]

    FB --> RES{"Phân loại kết quả"}
    IG --> RES
    TT --> RES

    RES -- "Timeout / 403 / 429 / 5xx / Login wall / Transient" --> ERR["report_proxy(ok=False)\nCheckOutcome.ERROR (Không báo nhầm DIE)"]
    RES -- "404 / Silhouette / Redirect /404 / Not found" --> DIE["report_proxy(ok=True)\nCheckOutcome.DIE"]
    RES -- "Hợp lệ (+ cache profile IG/TT)" --> LIVE["report_proxy(ok=True)\nCheckOutcome.LIVE"]
```

> **Lưu ý về xác minh kép:** Hàm `verify_live(uid, platform=...)` chờ `VERIFY_DELAY_SECONDS` (`0.5s`) rồi gọi thẳng kiểm tra nền tảng (**bỏ qua Singleflight & cache**) để đảm bảo lần kiểm tra thứ 2 luôn là một HTTP request độc lập thực sự.

### 3. Luồng Bulk Check 10.000 – 50.000 mục tiêu

```mermaid
sequenceDiagram
    participant U as User / Group
    participant H as bulk/handlers.py
    participant S as BulkCheckService
    participant P as Progress Reporter Task
    participant E as FB / IG / TikTok (curl_cffi + ProxyPool)

    U->>H: Dán nhiều dòng UID/Link hoặc gửi file .txt (<= 10 MB)
    H->>H: Kiểm tra is_chat_busy(chat_id)
    alt File > 64 KB
        H->>S: asyncio.to_thread(prepare_bulk_text) (0ms block event loop)
    else Text / File nhỏ
        H->>S: prepare_bulk_text (nhận diện FB/IG/TT & lọc trùng)
    end
    H-->>U: Gửi tin nhắn tiến độ 0% kèm nút "🛑 Dừng check"
    H->>S: start_bulk_targets (chạy nền, khóa 1 job/chat)

    par Worker Pool (tối đa CONCURRENCY)
        loop Từng mục tiêu
            S->>E: check(uid, platform=...)
            E-->>S: LIVE / DIE / ERROR
        end
    and Background Progress Reporter (không chặn worker)
        loop Mỗi PROGRESS_UPDATE_INTERVAL_SECONDS (1.5s)
            P-->>U: editMessageText: [██████░░░░] 60% | ⚡ tốc độ | ETA
            Note over P: Gặp TelegramRetryAfter → tự cooldown, không spam API
        end
    end

    opt Người dùng bấm "🛑 Dừng check"
        U->>H: CancelBulkCallback(job_id)
        H->>S: cancel_bulk_job() → hủy task & nhả khóa chat ngay
    end

    S-->>U: Xóa tin nhắn tiến độ + gửi 1 file result_<job_id>.txt + tóm tắt
```

### 4. Luồng theo dõi kèo liên tục `DIE ↔ LIVE` (xác minh 2 lớp)

```mermaid
flowchart TD
    ADD["/add hoặc Wizard 4 bước"] --> STORE["Lưu Redis (Tiered TTL):\nwatch:{id}, watches:active, watches:chat:{id}, chat_uid:{id}"]
    TICK["watcher-loop (mỗi POLL_INTERVAL_SECONDS)"] --> LIST["SMEMBERS watches:active + MGET\n(tự dọn ID cũ/hết hạn)"]
    LIST --> DEDUPE["Gom nhóm theo (platform, uid)\n(N chat chung 1 tài khoản chỉ check 1 lần)"]
    DEDUPE --> L1["Lớp 1 (trong Semaphore): check(uid, platform)"]
    L1 -- "Không đổi trạng thái hoặc ERROR" --> SKIP["Bỏ qua (0 lệnh ghi Redis)"]
    L1 -- "Đổi trạng thái (DIE→LIVE hoặc LIVE→DIE)" --> L2["Lớp 2 (ngoài Semaphore): verify_live(uid, platform)\nRequest độc lập sau 0.5s"]
    L2 -- "Không khớp xác minh" --> SKIP
    L2 -- "Xác nhận đổi trạng thái" --> LOCK["RedisLock: SET lock:notify:{id} token NX EX 300"]
    LOCK -- "Đã có khóa" --> SKIP
    LOCK -- "Giữ được khóa" --> NOTIFY["Gửi thông báo LIVE / DIE cho chat"]
    NOTIFY -- "Thành công hoặc chat đã chặn/xóa" --> UPD["Cập nhật trạng thái mới trong Redis\n(tiếp tục theo dõi tới khi Done / Hủy / Xóa)"]
    NOTIFY -- "Lỗi mạng tạm thời" --> UNLOCK["release_lock(notify:{id}, token)\nGiữ nguyên trạng thái để chu kỳ sau gửi lại"]
```

---

## Bộ lệnh & Nút bấm Telegram

| Lệnh / Thao tác | Mô tả |
|---|---|
| `/start` | Gắn bàn phím nhanh 2×2 ở đáy màn hình & mở bảng điều khiển tổng quan |
| `/check <UID \| link FB/IG/TT>` | Kiểm tra nhanh 1 tài khoản Facebook, Instagram (`ig:...`) hoặc TikTok (`tt:...`) |
| `/add [UID/Link \| ghi chú \| giá \| FAQ]` | Gõ `/add` để mở Wizard 4 bước, hoặc thêm nhanh 1 dòng |
| `/list` | Danh sách kèo có lọc (`ALL`/`DIE`/`LIVE`/`DONE`/`HỦY`), phân trang & chạm thẳng UID xem chi tiết |
| `/stats` | Thống kê số lượng kèo hiện có theo trạng thái (`Chờ LIVE`, `Chờ DIE`, `Done`, `Hủy`) |
| `/cancel` | Hủy thao tác Wizard đang nhập dở |
| `/help` | Xem hướng dẫn sử dụng chi tiết |
| **Dán thẳng 1 UID / link FB, IG, TikTok** | Tự động kiểm tra nhanh ngay không cần gõ lệnh |
| **Dán nhiều dòng / gửi file `.txt`** | Tự động chạy Bulk Check + tiến độ (tốc độ, `ETA`) + nút `🛑 Dừng check` + trả file kết quả |

**Bộ nút Inline trên thẻ kèo & thông báo trạng thái:**
- `🙈 Ẩn thông tin` / `🐵 Hiện thông tin` *(che mờ bằng spoiler theo từng chat, lưu 1 pipeline)*
- `❌ Hủy kèo` | `✅ Done kèo` | `✏️ Sửa` | `🗑 Xóa` *(có bước xác nhận)*
- `🔄 Tiếp tục theo dõi` | `🔙 Về danh sách`

---

## Lấy Redis miễn phí từ Upstash

Nếu không muốn cài Redis trên máy hoặc dùng add-on trả phí, bạn có thể tạo **Upstash Redis (Free tier)** trong 2 phút:

1. Truy cập [https://console.upstash.com/](https://console.upstash.com/) và đăng nhập.
2. Chọn tab **Redis** → **Create Database**:
   - **Name**: `checklivebot`
   - **Primary Region**: chọn gần nhất (VD: Singapore `ap-southeast-1` cho Việt Nam).
   - Giữ **TLS** bật → bấm **Create**.
3. Trong mục **Connect** → copy chuỗi kết nối:
   ```text
   rediss://default:<PASSWORD>@<ENDPOINT>.upstash.io:6379
   ```
4. Dán vào `REDIS_URL` trong `.env` (Local) hoặc Config Vars (Heroku). *(Nếu lỡ dán `redis://...upstash.io`, bot tự nâng cấp lên `rediss://` TLS.)*

---

## Hướng dẫn cấu hình `.env` chuẩn

Sao chép file mẫu trước khi điền thông tin:

```powershell
# Windows (PowerShell / CMD)
copy .env.example .env

# Linux / macOS
cp .env.example .env
```

> [!WARNING]
> **Bảo mật:** File `.env` chứa `BOT_TOKEN` và mật khẩu Redis, đã được bỏ qua trong `.gitignore`. Không commit hoặc chia sẻ công khai file `.env`.

### 1. Lấy `BOT_TOKEN` từ Telegram (`@BotFather`)

1. Mở Telegram, tìm **[@BotFather](https://t.me/BotFather)** và gửi `/newbot`.
2. Đặt tên hiển thị và username (kết thúc bằng `bot`, VD: `my_checklive_bot`).
3. Copy token dạng `1234567890:ABCdef...` dán vào `BOT_TOKEN`.
4. *(Nếu dùng trong Group để dán thẳng UID/Link)*: vào `@BotFather` → `/mybots` → chọn bot → **Bot Settings** → **Group Privacy** → **Turn off**.

### 2. Bảng tham chiếu biến môi trường

Toàn bộ cấu hình được định nghĩa và kiểm tra hợp lệ tại [`src/core/config.py`](src/core/config.py):

| Biến | Bắt buộc | Mặc định | Giới hạn | Mô tả |
|---|---|---|---|---|
| `BOT_TOKEN` | **Có** | `""` | Không rỗng | Token bot lấy từ `@BotFather` |
| `REDIS_URL` | **Có** | `redis://localhost:6379/0` | URL Redis | Chuỗi kết nối Redis local (`redis://...`) hoặc Upstash TLS (`rediss://...`) |
| `REDIS_SSL_VERIFY` | Không | `true` | `true \| false` | Bật/tắt xác thực chứng chỉ TLS khi kết nối `rediss://` |
| `REDIS_KEY_PREFIX` | Không | `checklivebot` | Chuỗi | Tiền tố key Redis khi chạy nhiều bot chung 1 DB |
| `PROXY_LIST` | Không | `""` | Phân tách dấu `,` | Danh sách proxy xoay IP (`http://`, `socks5://`, `socks5h://`) |
| `CONCURRENCY` | Không | `100` | `1 – 500` | Số request check chạy đồng thời tối đa |
| `POLL_INTERVAL_SECONDS` | Không | `15` | `>= 3` | Chu kỳ quét nền các kèo đang theo dõi `watches:active` (giây) |
| `TTL_DIE_DAYS` | Không | `90` | `>= 1` | TTL cho kèo đang theo dõi `DIE` và chỉ mục hoạt động (ngày) |
| `TTL_LIVE_DAYS` | Không | `60` | `>= 1` | TTL cho kèo trạng thái `LIVE` (ngày) |
| `TTL_DONE_DAYS` | Không | `30` | `>= 1` | TTL cho kèo đã `DONE`, tính từ lúc hoàn tất (ngày) |
| `TTL_CANCELLED_DAYS` | Không | `14` | `>= 1` | TTL cho kèo đã `CANCELLED`, tính từ lúc hủy (ngày) |
| `TTL_PREF_DAYS` | Không | `365` | `>= 1` | TTL cho cài đặt ẩn thông tin `pref:hidden:{chat_id}` (ngày) |
| `TTL_SEQ_DAYS` | Không | `0` | `>= 0` | TTL cho bộ đếm ID `seq:watch_id` (`0` = vĩnh viễn, không reset ID) |
| `NOTIFY_LOCK_TTL_SECONDS` | Không | `300` | `>= 30` | TTL khóa chống gửi trùng thông báo đổi trạng thái (giây) |
| `HTTP_TIMEOUT_SECONDS` | Không | `5.0` | `> 0.5` | Timeout tối đa mỗi request HTTP (connect tự động `<= 2.0s`) |
| `MAX_RETRIES` | Không | `2` | `1 – 10` | Số lần retry (đổi proxy khỏe + backoff jitter) khi lỗi mạng / `403` / `429` / `5xx` |
| `VERIFY_DELAY_SECONDS` | Không | `0.5` | `0.0 – 5.0` | Độ trễ giữa lớp kiểm tra 1 và lớp xác minh kép 2 khi phát hiện đổi trạng thái |
| `USER_RATE_LIMIT_PER_MINUTE` | Không | `30` | `>= 0` | Giới hạn thao tác/phút mỗi user trong RAM (`0` để tắt) |
| `MAX_ACTIVE_WATCHES_PER_CHAT` | Không | `100` | `>= 0` | Số kèo đang theo dõi tối đa mỗi chat (`0` để không giới hạn) |
| `MAX_BULK_UIDS` | Không | `50000` | `>= 1` | Số mục tiêu tối đa mỗi lần check hàng loạt |
| `PROGRESS_UPDATE_INTERVAL_SECONDS` | Không | `1.5` | `>= 0.5` | Chu kỳ cập nhật thanh tiến độ Bulk Check (giây) |
| `LOG_LEVEL` | Không | `INFO` | `DEBUG\|INFO\|WARNING\|ERROR\|CRITICAL` | Mức độ chi tiết log |
| `LOG_FORMAT` | Không | `console` | `console \| json` | `console` (dev) hoặc `json` (chuẩn Docker/Cloud) |

### 3. Mẫu `.env` nhanh

**Local cơ bản (dùng Upstash Redis, không cần Docker):**
```env
BOT_TOKEN=1234567890:ABCdefGHIjklMNOpqrSTUvwxYZ
REDIS_URL=rediss://default:<PASSWORD>@<ENDPOINT>.upstash.io:6379
PROXY_LIST=
```

**Local tải lớn có Proxy xoay IP (`http://` / `socks5h://`):**
```env
BOT_TOKEN=1234567890:ABCdefGHIjklMNOpqrSTUvwxYZ
REDIS_URL=rediss://default:<PASSWORD>@<ENDPOINT>.upstash.io:6379
PROXY_LIST=http://user:pass@ip1:8080,socks5h://user:pass@ip2:1080
CONCURRENCY=150
MAX_RETRIES=3
```

**Docker / Production:**
```env
BOT_TOKEN=1234567890:ABCdefGHIjklMNOpqrSTUvwxYZ
REDIS_URL=redis://redis:6379/0
PROXY_LIST=
LOG_LEVEL=INFO
LOG_FORMAT=json
```

---

## Chạy Local, Docker Compose & Heroku

### 1. Chạy Local
```powershell
uv sync
uv run python main.py
```

### 2. Chạy bằng Docker Compose (Bot + Redis 7 AOF)
```powershell
docker compose up -d --build
docker compose logs -f bot
```

### 3. Deploy lên Heroku (Worker Dyno)
Dự án dùng [`Procfile`](Procfile) (`worker: python main.py`):
```bash
heroku create ten-app-cua-ban
heroku config:set BOT_TOKEN="<token>" REDIS_URL="rediss://..." LOG_FORMAT="json"
git push heroku main
heroku ps:scale worker=1
heroku logs --tail
```

---

## Quản trị Redis & Kiểm thử

### Công cụ CLI chẩn đoán & sao lưu Redis
```powershell
# Mở menu tương tác (xem dung lượng, duyệt nhóm key, xóa key, export JSON)
uv run python test/test_redis.py

# Hoặc chạy nhanh theo cờ lệnh
uv run python test/test_redis.py --info
uv run python test/test_redis.py --export backup.json
```

### Kiểm thử, chất lượng mã nguồn & cập nhật thư viện
```powershell
uv run ruff check main.py src test
uv run ruff format --check main.py src test
uv run pyright
uv run pytest -v

# Chạy test kèm báo cáo độ phủ (coverage)
uv run pytest --cov=src --cov-report=term-missing -v

# Cập nhật thư viện lên bản mới nhất
uv sync --upgrade
```
