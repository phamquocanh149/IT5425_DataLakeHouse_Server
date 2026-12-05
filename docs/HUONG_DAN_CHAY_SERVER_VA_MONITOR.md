# Hướng dẫn chạy Server & nối Monitor Dashboard

Tài liệu hướng dẫn từng bước để chạy **DataLakeHouse Server** (1 file `compose.yaml`, 1 đường API `/api/*`) và kết nối giao diện **Monitor Dashboard (`monitor-ui`)** trên máy mới hoặc server khác.

---

## 1. Yêu cầu môi trường

- **Docker & Docker Compose** (`>= 2.24.4`).
- **Python 3.11+** (chỉ cần khi chạy script serve UI local hoặc chạy test/lint).
- Kết nối mạng để pull 2 image MinIO đã pin trong `compose.yaml` (`noname12346767/my-minio` và `noname12346767/mc-allos`).

---

## 2. Các file / thư mục cần chuẩn bị thêm (không có trên Git)

Khi clone repo về máy mới, có **4 thứ** nằm ngoài Git bạn cần chuẩn bị tùy nhu cầu:

### 2.1. File `.env` (Bắt buộc)

Tạo từ file mẫu ở thư mục gốc repo:

```bash
cp .env.example .env
```

Mở `.env` và điền đầy đủ các biến bắt buộc của `compose.yaml`:

```dotenv
# MinIO / S3 (bắt buộc)
MINIO_ROOT_USER=minioadmin
MINIO_ROOT_PASSWORD=<mat-khau-manh>
S3_ACCESS_KEY=climate-api
S3_SECRET_KEY=<mat-khau-manh>
MEDALLION_S3_ACCESS_KEY=climate-worker
MEDALLION_S3_SECRET_KEY=<mat-khau-manh>

# API Keys (tùy chọn cho ingestion/admin)
COLLECTOR_API_KEY=<collector-key>
ADMIN_API_KEY=<admin-key>

# Monitor Dashboard (/api/*)
ENABLE_MONITOR=true
# Local demo: false | Deploy mạng ngoài: true
MONITOR_AUTH_REQUIRED=false
# Mặc định dùng OUTLIER kết hợp dữ liệu crawl thật (merge); đặt MONITOR_DEMO_FALLBACK= rỗng nếu chỉ chạy dữ liệu thật
MONITOR_DEMO_FALLBACK=OUTLIER
MONITOR_DEMO_MODE=merge
# Dịch mốc cuối của test-data OUTLIER về cuối tháng 3/2020 (để trống nếu giữ nguyên năm 2023)
MONITOR_DEMO_ANCHOR_DATE=2020-03-31
```

### 2.2. Thư mục `test-data/` (Tùy chọn — dùng cho fallback `OUTLIER`)

`test-data/` (~155 MB) không commit lên Git.

- **Nếu muốn hiển thị sẵn bộ dữ liệu `OUTLIER` khi chưa crawl dữ liệu thật:** copy thư mục `test-data/` vào ngay thư mục gốc repo (`./test-data/`). Tối thiểu cần 2 nhánh:
  - `test-data/artifacts/isolated/OUTLIER/incident/serving/` (catalog, feeds, nldas, usdm)
  - `test-data/artifacts/source/grid_catalog.json` (tọa độ `lon`/`lat`/`state` cho bản đồ)
- **Nếu không có `test-data/`:** server vẫn khởi động bình thường (không lỗi) và đợi dữ liệu crawl thật được ghi vào volume `serving` (`/storage/data_lake/serving`).

### 2.3. Checkpoint Random Forest dự báo hạn hán (`models/drought_rf/model_checkpoint.joblib`)

Server **chỉ chạy inference từ checkpoint có sẵn** (không train model). Đặt file checkpoint đã huấn luyện (`~367 MB`, được ignore bởi Git) vào đúng đường dẫn:

```text
./models/drought_rf/model_checkpoint.joblib
```

- `compose.yaml` tự động mount `./models:/models:ro` vào worker Dagster (`ML_MODEL_DIR=/models`) để asset `drought_rf_forecast` nạp checkpoint và ghi dự báo `t+7 ngày` vào serving layer.
- Nếu chưa đặt file checkpoint, server và Dagster vẫn chạy bình thường (asset `drought_rf_forecast` trả `WAITING`).
- Chạy dự báo thủ công bằng CLI:
  ```bash
  .venv/bin/python -m climate_platform.ml.cli --warehouse <duong-dan-warehouse> --checkpoint models/drought_rf/model_checkpoint.joblib
  ```

### 2.4. Thư mục giao diện `monitor-ui` (Nằm ở repo riêng)

Repo Server này chỉ chứa backend. Giao diện `monitor-ui` nằm ở repo frontend riêng (ví dụ `../G7-QLDL/BTL/monitor-ui`). Clone repo chứa `monitor-ui` về máy để mở giao diện.

---

## 3. Khởi động Server (1 file `compose.yaml`)

Từ thư mục gốc repo:

```bash
docker compose up -d --build
```

Các service và cổng mặc định (bind loopback `127.0.0.1`):

| Service | Địa chỉ | Chức năng |
|---|---|---|
| `api` | `http://127.0.0.1:8000` | Ingestion API + Monitor API (`/api/*`) |
| `dagster-webserver` | `http://127.0.0.1:3000` | Dagster UI quản lý pipeline Medallion / Serving / ML |
| `minio` (API / Console) | `http://127.0.0.1:9000` / `:9001` | Object Storage S3 (`climate-bronze/silver/gold/warehouse`) |

Kiểm tra nhanh server đã sẵn sàng:

```bash
curl -s http://127.0.0.1:8000/readyz
curl -s http://127.0.0.1:8000/api/status
```

> **Lưu ý quan trọng:** Khi cần dừng stack, dùng `docker compose down` — **không chạy `docker compose down -v`** vì sẽ xóa sạch volume dữ liệu (`bronze`, `serving`, `registry`, `minio-data`).

---

## 4. Mở Monitor Dashboard và nối vào `/api/*`

### Cách A: Chạy local không cần sửa code `monitor-ui` (khuyến nghị)

Chạy script serve tĩnh read-only đi kèm repo (truyền đúng đường dẫn tới thư mục `monitor-ui`):

```bash
# macOS / Linux
.venv/bin/python scripts/ops/serve_monitor_ui.py --ui-dir ../G7-QLDL/BTL/monitor-ui --port 8765

# Windows (PowerShell)
.\.venv\Scripts\python.exe scripts\ops\serve_monitor_ui.py --ui-dir ..\G7-QLDL\BTL\monitor-ui --port 8765
```

Mở trình duyệt trực tiếp tại:

```text
http://127.0.0.1:8765
```

- `monitor-ui` chỉ còn **1 bản duy nhất kết nối API** (đã gỡ bỏ chế độ mock/giả lập cũ), mặc định nối thẳng tới `http://127.0.0.1:8000` (góc trên hiện `API · TEST-DATA` hoặc `API · MERGE`). Muốn trỏ tới server khác dùng `--api http://<host>:<port>` hoặc `?api=...`.
- Với `MONITOR_DEMO_FALLBACK=OUTLIER` và `MONITOR_DEMO_MODE=merge` (mặc định trong `compose.yaml`):
  - Lúc chưa có dữ liệu crawl thật: `/api/*` trả toàn bộ bộ `OUTLIER` từ `./test-data/`.
  - Khi crawl thêm dữ liệu thật vào `data_lake/serving`: `/api/*` **giữ nguyên `test-data`** và **tự nối thêm** các lô crawl thật (`batches`, `outliers`, `alerts`, `spatial`, `status`) — đồng thời SSE tự gửi sự kiện cập nhật để trình duyệt nạp dữ liệu mới mà không cần đổi URL.
  - Trên **Feature monitor**, mỗi nguồn chưa crawl vẫn giữ hiển thị `test-data` bình thường (không báo mất lô giả), nguồn đã crawl hiện nhãn `test+crawl`, và trong chi tiết feature có tùy chọn **Toàn bộ (gộp)** để xem liền mạch cả `test-data` lẫn dữ liệu crawl.
  - Nếu muốn tắt `test-data` ngay khi có dữ liệu crawl thật, đặt `MONITOR_DEMO_MODE=fallback` (hoặc bỏ trống `MONITOR_DEMO_FALLBACK=`).
- **Xem thêm feature trên Feature monitor:** mặc định panel tick sẵn `apcp`, `soilm`, `percFlow7day`, `pna`, `enso28`, `d2plus`. Để xem thêm `ssrun`, `snod` (có `OUTLIER`) hoặc `enso84`, bấm **＋ Chọn** trên Feature monitor và tick feature tương ứng.

### Cách B: Mở trực tiếp `monitor-ui` không cần gõ `?api=...`

Nếu muốn mở trang lên là tự gọi API luôn, sửa đúng 1 dòng trong `monitor-ui/js/api.js` (ở repo `monitor-ui`):

```js
App.createDataSource = function () {
  const api = new URLSearchParams(location.search).get("api") || "http://127.0.0.1:8000";
  return new HttpDataSource(api);
};
```

*(Thay `"http://127.0.0.1:8000"` bằng URL server thật khi deploy, hoặc `location.origin` nếu UI và API đi chung domain qua Nginx.)*

---

## 5. Lưu ý khi triển khai trên server khác (truy cập qua mạng)

1. **Reverse Proxy & TLS:** `compose.yaml` bind `127.0.0.1:8000:8000`. Đặt Nginx phía trước (tham khảo `deploy/nginx.conf`) để forward `https://<domain>/api/*` → `http://127.0.0.1:8000`.
2. **CORS:** Mặc định `MONITOR_CORS_ORIGIN_REGEX` chỉ cho `localhost` và `127.0.0.1`. Nếu FE host ở domain khác, thêm domain FE vào biến `MONITOR_CORS_ORIGIN_REGEX` (và truyền biến đó vào `environment` của service `api` trong `compose.yaml`).
3. **Bảo mật:** Trên mạng ngoài, đặt trong `.env`:
   - `MONITOR_AUTH_REQUIRED=true`
   - `MONITOR_DEMO_FALLBACK=` (để rỗng nếu chỉ phục vụ dữ liệu thật)

---

## 6. Kiểm tra API, Lint & Unit Test

```bash
# 1. Kiểm tra nhanh các endpoint chính
curl -s http://127.0.0.1:8000/api/catalog | head -c 200
curl -s "http://127.0.0.1:8000/api/outliers?feedId=nldas_hourly" | head -c 300
curl -s http://127.0.0.1:8000/api/alerts | head -c 300

# 2. Chạy lint & format check (macOS/Linux)
.venv/bin/python -m ruff check --no-cache .
.venv/bin/python -m ruff format --check --no-cache .

# 3. Chạy test monitor & ML
.venv/bin/python -m pytest -q tests/monitor/ tests/ml/

# 4. Chạy full test suite (cần sibling repo ../climate-collector hoặc biến CLIENT_REPO_PATH)
.venv/bin/python -m pytest -q
```
