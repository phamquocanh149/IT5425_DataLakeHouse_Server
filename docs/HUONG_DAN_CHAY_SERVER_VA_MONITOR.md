# Hướng dẫn chạy Server & nối Monitor Dashboard

Tài liệu hướng dẫn từng bước để chạy **DataLakeHouse Server** (1 file `compose.yaml`, 1 đường API `/api/*`) và kết nối giao diện **Monitor Dashboard (`monitor-ui`)** trên máy mới hoặc server khác.

---

## 1. Yêu cầu môi trường

- **Docker & Docker Compose** (`>= 2.24.4`).
- **Python 3.11+** (chỉ cần khi chạy script serve UI local hoặc chạy test/lint).
- Kết nối mạng để pull 2 image MinIO đã pin trong `compose.yaml` (`noname12346767/my-minio` và `noname12346767/mc-allos`).

---

## 2. Các file / thư mục cần chuẩn bị thêm (không có trên Git)

Khi clone repo về máy mới, có **3 thứ** nằm ngoài Git bạn cần chuẩn bị tùy nhu cầu:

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
# Mặc định dùng OUTLIER khi chưa có dữ liệu crawl thật; để rỗng nếu chỉ chạy dữ liệu thật
MONITOR_DEMO_FALLBACK=OUTLIER
```

### 2.2. Thư mục `test-data/` (Tùy chọn — dùng cho fallback `OUTLIER`)

`test-data/` (~155 MB) không commit lên Git.

- **Nếu muốn hiển thị sẵn bộ dữ liệu `OUTLIER` khi chưa crawl dữ liệu thật:** copy thư mục `test-data/` vào ngay thư mục gốc repo (`./test-data/`). Tối thiểu cần 2 nhánh:
  - `test-data/artifacts/isolated/OUTLIER/incident/serving/` (catalog, feeds, nldas, usdm)
  - `test-data/artifacts/source/grid_catalog.json` (tọa độ `lon`/`lat`/`state` cho bản đồ)
- **Nếu không có `test-data/`:** server vẫn khởi động bình thường (không lỗi) và đợi dữ liệu crawl thật được ghi vào volume `serving` (`/storage/data_lake/serving`).

### 2.3. Thư mục giao diện `monitor-ui` (Nằm ở repo riêng)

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

Mở trình duyệt tại:

```text
http://127.0.0.1:8765/?api=http://127.0.0.1:8000
```

- Khi có `?api=...`, `monitor-ui` tự chuyển sang `HttpDataSource` (góc trên hiện **API**) và gọi toàn bộ endpoint trên 1 đường `/api/*` duy nhất.
- Khi chưa có dữ liệu crawl thật + có `./test-data/` + `MONITOR_DEMO_FALLBACK=OUTLIER` → `/api/*` trả bộ `OUTLIER`.
- Ngay khi có file Parquet crawl thật trong `data_lake/serving` → `/api/*` tự chuyển sang 100% dữ liệu crawl thật (vẫn tự phát hiện outliers) mà không cần đổi URL.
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
