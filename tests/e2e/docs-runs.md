# Chạy E2E USGS Bronze → Gold

## Trước khi chạy: kiểm tra Bronze đầu vào

Đường dẫn hiện tại là:

```text
.agents/temp/bronze_data_USGS
```

Kiểm tra trong workspace cho thấy thư mục hiện chỉ có `catalog.json` và `csv/`. Đây là bản CSV export, **chưa phải workspace Bronze mà pipeline USGS cần**. Chạy E2E ngay sẽ dừng ở bước xác thực Bronze; không thể tạo Gold chỉ từ các CSV đó.

Workspace cần có tối thiểu:

```text
catalog.json
checkpoint.sqlite
grid_huc_inputs/grid.csv
grid_huc_inputs/wbd/WBDHU8.gpkg
raw/...
normalized/region=*/year=*/*.parquet
reports/workflow_status.json
reports/quality.json
reports/raw_audit.json
```

Các report phải xác nhận crawl hoàn tất, chất lượng đạt và raw audit pass. Hãy trỏ `USGS_E2E_BRONZE_ROOT` tới workspace đầy đủ được tạo bởi luồng crawl/processing USGS; không trỏ tới thư mục chỉ có CSV export. Client checkout hiện tại chưa triển khai USGS collector tự tạo workspace đầy đủ.

## API key cần dùng

- Upload `POST /upload`: dùng **collector key** từ `COLLECTOR_API_KEY`, gán cho biến `SERVER_API_KEY` khi chạy test. Key này cần quyền upload source `usgs`.
- Không dùng `ADMIN_API_KEY` cho upload.
- Không dùng `MINIO_ROOT_PASSWORD`, `S3_SECRET_KEY` hoặc `MEDALLION_S3_SECRET_KEY` làm `SERVER_API_KEY`.
- Test đọc Gold bằng `MEDALLION_S3_ACCESS_KEY` và `MEDALLION_S3_SECRET_KEY` từ `.env`; publisher chạy trong Compose cũng dùng identity này. `S3_ACCESS_KEY`/`S3_SECRET_KEY` là identity ingest của API, không thay thế collector API key.

Giữ nguyên các giá trị secret trong `.env`; không chép chúng vào lệnh lưu trữ, tài liệu hoặc Git. Các lệnh dưới đây nạp `.env` vào shell hiện tại để tạo alias `SERVER_API_KEY` từ collector key mà không in giá trị ra terminal.

## Chạy trên macOS/Linux (zsh/bash)

Từ root Server:

```sh
set -a
. ./.env
set +a
export SERVER_API_KEY="$COLLECTOR_API_KEY"
export SERVER_BASE_URL="http://127.0.0.1:8000"
export RUN_USGS_E2E=1
export USGS_E2E_BRONZE_ROOT="$PWD/.agents/temp/bronze_data_USGS/bronze/data"
```

Kiểm tra service và readiness trước. Nếu các service chưa chạy, khởi động mà không xóa volume:

```sh
docker compose ps
curl -fsS http://127.0.0.1:8000/readyz
docker compose up -d --wait --wait-timeout 180
```

Chạy E2E:

```sh
.venv/bin/python -m pytest -v -s tests/e2e/test_usgs_bronze_to_gold.py
```

Test sẽ export workspace thành bundle trong `.agents/temp/`, upload bundle qua HTTP API bằng collector key, gọi publisher một lượt trong container `dagster-daemon`, sau đó tìm Gold manifest và kiểm tra SHA-256 của một Parquet Gold với manifest.

Mặc định test đợi tối đa 1 giờ cho worker và poll Gold mỗi 15 giây. Có thể thay bằng `USGS_E2E_TIMEOUT_SECONDS` và `USGS_E2E_POLL_SECONDS`. Test chỉ chạy khi có đủ `RUN_USGS_E2E=1`, `USGS_E2E_BRONZE_ROOT` và `SERVER_API_KEY`.

## Nếu upload bị ngắt

Test tạo bundle tạm và dọn nó khi kết thúc. Muốn resume upload thủ công, dùng script persistent bundle:

```sh
.venv/bin/python .agents/temp/upload_usgs_workspace.py export \
  --bronze-root "$USGS_E2E_BRONZE_ROOT" \
  --source-date "$(date +%F)" \
  --output .agents/temp/scratch/usgs-e2e-bundle

.venv/bin/python .agents/temp/upload_usgs_workspace.py upload \
  --output .agents/temp/scratch/usgs-e2e-bundle \
  --base-url "$SERVER_BASE_URL"
```

Lệnh `upload` tiếp tục từ marker đã ghi. Giữ nguyên bundle cho tới khi upload xong. Sau upload, có thể chạy publisher một lượt rồi kiểm tra Gold:

```sh
docker compose exec -T dagster-daemon climate-medallion-publish --once --source usgs
```

## Kết quả hiện tại của Bronze đã chỉ

Với nội dung hiện có (`catalog.json` + `csv/`), **chưa chạy được Bronze → Gold E2E**: thiếu checkpoint, dữ liệu raw/normalized dạng Parquet, lưới/WBD và report gate. Hãy bổ sung workspace đầy đủ trước; không thay các thiếu hụt này bằng CSV upload vì publisher USGS sẽ không có đủ đầu vào để dựng Silver/Weekly/Gold.
