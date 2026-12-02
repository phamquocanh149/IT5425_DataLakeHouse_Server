Đã review xong toàn bộ `src/climate_platform` (~14.8k LOC / 196 file) bằng 4 subagent song song + tự verify từng chỗ trước khi sửa. Dưới đây là kết quả.

## ⚠️ Lưu ý: workspace đang bị một session khác sửa song song
Lúc bắt đầu `git status` sạch, nhưng trong lúc tôi làm, các file **không phải tôi sửa** xuất hiện thay đổi (feature phân trang `/uploads` + nới rate-limit dev): `config.py`, `compose.yaml`, `ingestion/service.py`, `catalog/service.py`, `catalog_repository.py`, `control_repository.py`, `portal/config.py`, `portal/request_policy.py`, `tests/api/test_server.py`, `tests/portal/test_portal.py`, docs. **Tôi không đụng và không revert** các thay đổi đó. Riêng `controller.py` hai bên đã hoà vào nhau (dòng `normalized` của tôi nằm trong bản pagination của họ). Bạn nên kiểm tra lại phiên còn lại trước khi commit.

## ✅ Đã sửa (và đã verify)
| # | Vị trí | Vấn đề |
|---|--------|--------|
| 1 | `modules/ingestion/controller.py:80` | `?source=USDM` bị 403 oan do so sánh case-sensitive; normalize lowercase, giữ nguyên contract 403 |
| 2 | `modules/authorization/services/policy.py:23` | `readable_grants(layer=None)` bỏ qua kiểm tra `action` → lỗ hổng tiềm ẩn; giờ enforce action trên mọi layer đọc được |
| 3 | `modules/portal/services/download.py:39` | rò rỉ file-descriptor khi verify hash/size lỗi; đóng stream trong `except` |
| 4 | `modules/portal/services/download.py:79` | tên file tải về hardcode `USDM_` cho mọi dataset; dùng `obs["source"]` (fallback `usdm`) |
| 5 | `modules/portal/workers/reader.py:28` | `json.loads` không bắt lỗi → worker chết/thiếu stdout gây 500/503 khó hiểu; giờ map về `READER_UNAVAILABLE` |
| 6 | `datasets/usdm/bronze.py:72` | `storage.client.close()` giả định backend S3 → `AttributeError` với local; guard `getattr` |
| 7 | `datasets/noaa/publish.py:84` | thiếu `publish.lock` (NLDAS/USDM đều có) → 2 publisher đua nhau ghi `bronze/`; thêm lock bao toàn bộ run |
| 8 | `datasets/usgs/daily.py:62` | literal `"ft3/s"` lặp trong set đơn vị (typo) |
| 9 | `datasets/nldas/bronze.py` | xoá `missing_hours()` — dead code không ai gọi |

Tôi cũng thử bỏ alias `safe_archive_parts as safe_archive_parts` nhưng **đã revert**: đó là marker re-export để ruff không báo F401 cho `auto_publish.safe_archive_parts` (nhiều module dùng). Bài học: verify trước khi xoá.

## 🐞 Phát hiện còn lại (tôi chưa sửa — cần bạn quyết vì đụng contract/migration)

**High/Medium (nên xử lý):**
- `datasets/usgs/publish.py` — nhánh fallback (zip) build `Config` **thiếu `regions`** → crawl theo subset region sẽ fail scope check; nhánh fallback còn **thiếu `publish.lock`** và dùng layout artifact key khác nhánh bundle → không nhất quán.
- `datasets/usgs/store.py:44` — các stage "read-only" (`validate/export/preprocess/silver`) vẫn mở `checkpoint.sqlite` quyền ghi, chạy `CREATE TABLE`/`INSERT` → **sửa Bronze "immutable"**, fail trên media read-only.
- `medallion/transport/restore.py` — swap `rmtree(target)` + `rename` **không atomic, không lock**; crash giữa chừng mất cache, reader đồng thời thấy thư mục biến mất.
- `medallion/io.py` `outputs_complete` chỉ so `size_bytes`, **bỏ qua `sha256`** đã lưu trong marker → output hỏng cùng size vẫn được coi là xong.
- `datasets/nldas/publish.py` + NOAA/USDM — chọn manifest bundle **không lọc theo `s3_bucket`** (USGS có lọc) → có thể chọn nhầm record ở bucket khác.
- `s3/object_repository.py` Protocol khai báo `bucket/publish/verify/get_object/objects` nhưng `LocalObjectRepository` không implement → maintenance với `STORAGE_BACKEND=local` sẽ `AttributeError`.
- `modules/portal/middleware.py:48` — gộp `KeyError/ValueError` thành `503 STORAGE_UNAVAILABLE`, che giấu bug lập trình (đúng ca vừa nãy test download lộ ra).
- `datasets/noaa/publish.py` `_calendar_path` lấy mặc định từ **NLDAS**, lệch với `noaa/paths.default_week_dates_csv` → auto-flow và CLI đọc lịch ở 2 nơi khác nhau.
- `nldas/silver.py` yêu cầu header `week_dates.csv` **đúng 1 cột**, trong khi `bronze.load_week_dates` chấp nhận cột thừa → qua gate rồi fail lúc build.
- `datasets/usdm/science.py` `drop(columns=["processed_at"])` phụ thuộc cứng vào cleaner byte-pinned (chưa verify).

**Dead code / thừa:**
- `noaa/gate.py::SnapshotGate` không dùng; `common/interceptors.py` rỗng (chỉ docstring); `require_role`/`require_grant` + `authorization/module.py` không được gọi; `repositories/database.py::transaction/backup_database` và `s3/layers.py::list/exists` không caller; logger thừa ở 3 `*/processor.py`. (Một số nằm trong REFACTOR.MD như placeholder kiến trúc nên tôi **không xoá** để tránh lệch tài liệu.)

## 🧪 Kiểm chứng
- Baseline: **226 passed, 9 skipped**.
- Sau khi sửa: **227 passed, 5 skipped** (≈ toàn bộ suite trừ integration/e2e).
- `ruff check .` → **All checks passed**. 9 file tôi sửa đều `ruff format` sạch.
- **Chưa chạy:** `tests/integration/test_loopback.py` (cần `CLIENT_REPO_PATH` + sibling Client) và `tests/e2e/*` (cần MinIO/env). `ruff format --check .` đang fail ở `tests/api/test_server.py` — file đang sửa dở của session kia, tôi cố ý không format đè.
- Chưa commit (theo quy ước repo).

Muốn tôi xử lý tiếp nhóm High/Medium ở trên không? Cụ thể tôi đề xuất ưu tiên: (1) `usgs/publish.py` regions + lock, (2) `usgs/store.py` không ghi checkpoint ở stage read-only, (3) `restore.py` swap atomic, (4) `outputs_complete` verify sha256.
## Cập nhật 2026-12-01 — đã xử lý (MinIO-only + hardening)

**Đã sửa trong lần này**
- Xóa hoàn toàn backend local: `s3/local_repository.py`, `STORAGE_BACKEND`, nhánh
  `register_local`, local reconcile. Object store duy nhất là MinIO/S3; test offline dùng
  `tests/support/fake_s3.py` (in-memory, không phải backend prod).
- Bảo mật: `/api/*` yêu cầu API key hoặc Portal session (`modules/monitor/auth.py`,
  `MONITOR_AUTH_REQUIRED`); `require_role` gắn router-level cho admin; `require_grant` gắn
  các route `{did}`; chặn Admin cuối (`LAST_ADMIN`) và tự-grant; siết default rate/quota và
  Portal concurrency; thêm `/metrics`.
- Correctness: `restore.py` swap bằng rename có rollback; `outputs_complete` verify sha256;
  USGS fallback có `publish.lock` chung + `regions`; USGS store `read_only=True` cho
  validate/export/preprocess/silver; lọc manifest publish theo `s3_bucket` (NLDAS/NOAA/USDM);
  Portal middleware trả 500 cho KeyError/ValueError thay vì 503; NOAA calendar dùng
  `noaa.paths`; NLDAS silver chấp nhận calendar có cột thừa.
- Catalog: index `received_at`; migrate unique/partial-unique cho DB legacy (fail-closed nếu
  có duplicate); `content_blobs` được ghi cả nhánh S3.
- Ops: `deploy/nginx.conf`; compose defaults 600/phút và 20 GiB.
- Bằng chứng: `ruff check .` PASS; `ruff format --check .` PASS; offline suite
  **252 passed, 7 skipped** (GIS skip; integration/e2e cần Client/Docker chưa chạy).

**Còn mở (không thuộc lần sửa này)**
- Serving/Portal vẫn đọc release/cache từ local disk (`serving_path`,
  `PortalConfig.storage_root`) trước khi publish/đọc; cần chuyển read-path sang MinIO nếu
  muốn "chỉ đọc qua MinIO" tuyệt đối.
- USGS fallback vẫn dùng artifact key layout khác nhánh bundle (chưa thống nhất).
- `REQUIRE_SSE_KMS`/`REQUIRE_OBJECT_LOCK` mặc định TẮT; bật sau khi bucket được provision.
- `usdm/science.py` giữ nguyên bytes vì byte-pinned; bug `processed_at` không sửa để không
  phá hash lịch sử.
- Smoke `package_smoke`/`gis_smoke`/`s3_assertions` nay cần MinIO thật (không còn local).
