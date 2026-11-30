# Chạy E2E Bronze → Gold cho NOAA, NLDAS, USDM

Bộ test này kiểm tra luồng thật **Client/HTTP → Server API → minio (Bronze) → publisher → Silver/Gold**
cho ba nguồn `noaa`, `nldas`, `usdm`. Mỗi file test tương ứng một nguồn và làm đúng các bước của
script tham khảo trong `.agents/temp/` nhưng **tự chứa** (không import repo Client):

| Nguồn | File test | Script tham khảo |
| --- | --- | --- |
| NOAA/CPC | `tests/e2e/test_noaa_bronze_to_gold.py` | `.agents/temp/upload_noaa_snapshot.py` |
| NLDAS | `tests/e2e/test_nldas_bronze_to_gold.py` | `.agents/temp/upload_nldas_week.py` |
| USDM | `tests/e2e/test_usdm_bronze_to_gold.py` | `.agents/temp/upload_usdm_week.py` |

E2E USGS tương ứng đã có ở [docs-runs.md](docs-runs.md).

## Luồng chung của mỗi test

1. Kiểm tra fixture Bronze đầu vào đủ file (fail sớm với thông báo rõ nếu thiếu).
2. Upload file qua `POST /upload` (header `X-API-Key`, multipart) và assert HTTP 200 +
   `status ∈ {VERIFIED, DUPLICATE}` + `metadata.sha256` khớp hash local.
3. Gọi publisher một lượt trong container `dagster-daemon`:
   `climate-medallion-publish --once --source <noaa|nldas|usdm>`.
4. Assert publisher trả `ready=true`, `failures={}`, `gold_objects > 0`.
5. Đọc bucket Gold bằng `LayerStore` (identity `MEDALLION_S3_*`) và assert object Gold kỳ vọng.

Gateway (`SERVER_BASE_URL`) mặc định `http://127.0.0.1:8000`; publisher đọc Bronze từ MinIO và ghi
Silver/Gold vào MinIO theo `compose.yaml`.

## Điều kiện trước khi chạy

- Docker Desktop đang chạy (Linux containers) và stack đã lên, KHÔNG dùng `docker compose down -v`:

  ```sh
  docker compose ps
  curl -fsS http://127.0.0.1:8000/readyz
  docker compose up -d --wait --wait-timeout 180
  ```

- Có collector API key (quyền upload cả `usdm, noaa, nldas, usgs`). Không dùng `ADMIN_API_KEY`
  hay mật khẩu MinIO/S3 làm API key.
- `.env` có `MEDALLION_S3_ACCESS_KEY`/`MEDALLION_S3_SECRET_KEY` và `S3_ENDPOINT` trỏ tới MinIO mà
  host truy cập được (ví dụ `http://127.0.0.1:9000`). Test đọc Gold bằng đúng identity publisher.
- Chạy từ **root Server**; dùng `python -m pytest` của `.venv` để đọc đúng package và `.env`.

Nạp key vào shell mà không in ra terminal:

```sh
set -a
. ./.env
set +a
export SERVER_API_KEY="$COLLECTOR_API_KEY"
export SERVER_BASE_URL="http://127.0.0.1:8000"
```

## 1. NOAA — `test_noaa_bronze_to_gold.py`

Fixture mặc định: `.agents/temp/bronze_data_NOAA` (4 file CPC bắt buộc, có thể kèm calendar).
Test tự sinh `_manifest.json` staging trong `.agents/temp/` (không sửa thư mục nguồn) để Bronze có
một snapshot hoàn chỉnh; snapshot được chọn theo `NOAA_E2E_SOURCE_DATE`.

| Biến | Mặc định | Ý nghĩa |
| --- | --- | --- |
| `RUN_NOAA_E2E` | — | Bật test (`1`) |
| `NOAA_E2E_BRONZE_ROOT` | `.agents/temp/bronze_data_NOAA` | Thư mục chứa 4 file CPC |
| `NOAA_E2E_SOURCE_DATE` | `2021-06-22` | `ingest_date`/`source_date` của snapshot |
| `NOAA_E2E_TIMEOUT_SECONDS` | `1800` | Timeout publisher |

```sh
export RUN_NOAA_E2E=1
.venv/bin/python -m pytest -v -s tests/e2e/test_noaa_bronze_to_gold.py
```

Gold kỳ vọng: `source=noaa/climate_weekly.parquet` và `source=noaa/climate_weekly.csv`.
NOAA dùng calendar tuần đóng gói sẵn (`datasets/nldas/resources/week_dates.csv`) nên không cần
upload `usdmfinal.csv`; nếu calendar thiếu, publisher báo Gold bị skip.

## 2. NLDAS — `test_nldas_bronze_to_gold.py`

Fixture **phải chỉ định** bằng `NLDAS_E2E_BRONZE_ROOT` — cây NetCDF theo giờ do crawler tạo, dạng
`FORA/<YYYY-MM>/nldas_fora0125_h.aYYYYMMDD.HHMM.020_processed.nc` và `NOAH/...`. Test chọn đúng **168
giờ** kết thúc tại Thứ Ba `NLDAS_E2E_WEEK_END` cho cả hai product (336 file) và upload từng file.

| Biến | Mặc định | Ý nghĩa |
| --- | --- | --- |
| `RUN_NLDAS_E2E` | — | Bật test (`1`) |
| `NLDAS_E2E_BRONZE_ROOT` | — (bắt buộc) | Thư mục gốc Bronze NLDAS (`FORA/`, `NOAH/`) |
| `NLDAS_E2E_WEEK_END` | `2021-06-22` | Thứ Ba kết thúc tuần 168 giờ |
| `NLDAS_E2E_TIMEOUT_SECONDS` | `3600` | Timeout publisher |

```sh
export RUN_NLDAS_E2E=1
export NLDAS_E2E_BRONZE_ROOT="/duong/dan/toi/bronze/data"
.venv/bin/python -m pytest -v -s tests/e2e/test_nldas_bronze_to_gold.py
```

Test tự chọn file theo tên (`nldas_<product>0125_h.aYYYYMMDD.HHMM...nc`); nếu thiếu giờ nào trong
tuần, nó fail và liệt kê các giờ thiếu (không tự bịa dữ liệu). Upload ~336 file nên có thể mất vài
phút. Gold kỳ vọng cho từng product: `source=nldas/product=<FORA|NOAH>/year=<YYYY>/data.parquet` và
`source=nldas/product=<...>/schema_metadata.json`.

## 3. USDM — `test_usdm_bronze_to_gold.py`

Fixture mặc định: `.agents/temp/bronze_data_USDM/shp` chứa các thư mục `USDM_YYYYMMDD_M` (sidecar
`.shp/.shx/.dbf/.prj`). Test đóng gói **một tuần** thành ZIP deterministic bằng chính
`climate_platform.datasets.usdm.bronze.package_raw`, upload với
`source=usdm`, `source_date=<Thứ Ba>`, `dataset_key=usdm/gis/CONUS/M/weekly` (nếu không upload,
publisher dùng grid đóng gói sẵn `usdm/resources/grid_reference.csv`).

| Biến | Mặc định | Ý nghĩa |
| --- | --- | --- |
| `RUN_USDM_E2E` | — | Bật test (`1`) |
| `USDM_E2E_BRONZE_ROOT` | `.agents/temp/bronze_data_USDM/shp` | Thư mục chứa `USDM_*_M` |
| `USDM_E2E_WEEK` | tuần đầu tiên tìm thấy | Chỉ định tuần `YYYY-MM-DD` (Thứ Ba) |
| `USDM_E2E_TIMEOUT_SECONDS` | `3600` | Timeout publisher |

```sh
export RUN_USDM_E2E=1
.venv/bin/python -m pytest -v -s tests/e2e/test_usdm_bronze_to_gold.py
```

Gold kỳ vọng: ít nhất một CSV dưới `source=usdm/week_date=<Thứ Ba>/build=<hash>/`. USDM chạy GIS
worker trong `dagster-daemon` (image medallion-worker có sẵn `USDM_GIS_PYTHON=/usr/local/bin/python`).

## Chạy cả ba (và USGS)

```sh
export RUN_NOAA_E2E=1 RUN_NLDAS_E2E=1 RUN_USDM_E2E=1
export NLDAS_E2E_BRONZE_ROOT="/duong/dan/toi/bronze/data"
export RUN_USGS_E2E=1 USGS_E2E_BRONZE_ROOT="$PWD/.agents/temp/bronze_data_USGS/bronze/data"
.venv/bin/python -m pytest -v -s tests/e2e
```

Test tự động **skip** khi thiếu cờ/`SERVER_API_KEY`/root, nên `pytest` toàn repo vẫn chạy bình
thường mà không cần stack. Test có tính idempotent: upload lại cùng nội dung trả `DUPLICATE`, chạy
publisher lại vẫn ra cùng Gold.

## Chạy publisher thủ công (debug)

```sh
docker compose exec -T dagster-daemon climate-medallion-publish --once --source noaa
docker compose exec -T dagster-daemon climate-medallion-publish --once --source nldas
docker compose exec -T dagster-daemon climate-medallion-publish --once --source usdm
```

Dòng JSON cuối của stdout chứa `results[]` (mỗi source có `ready`, `gold_objects`, `failures`,
`details`). Kiểm tra object Gold trong MinIO bằng `mc` (xem `docs/MINIO_OPERATIONS.md`) hoặc MinIO
Console ở `http://127.0.0.1:9001`.

## Xử lý sự cố

- **HTTP 401/403 khi upload**: sai `SERVER_API_KEY` hoặc key không có quyền source đó; dùng collector
  key (`COLLECTOR_API_KEY`), không dùng admin/MinIO secret.
- **`DUPLICATE` là bình thường**: file trùng nội dung + cùng `dataset_key`/`source_date`; Bronze đã có.
- **`ready=false`, Gold bị skip**: thường do thiếu input — NOAA thiếu `_manifest.json`/4 file hoặc
  calendar; NLDAS thiếu giờ trong tuần; USDM thiếu grid/sidecar. Xem `reason` trong kết quả publisher.
- **`no Gold objects`**: publisher ghi vào MinIO nhưng test đọc với `MEDALLION_S3_*` — kiểm tra
  `S3_ENDPOINT`/credentials trong `.env` và bucket `S3_BUCKET_GOLD`.
- **Timeout NLDAS**: tăng `NLDAS_E2E_TIMEOUT_SECONDS`; upload 336 file + build Silver/Gold lâu hơn các
  nguồn khác.
- Không sửa assertion để che lỗi; nếu fixture không đủ, bổ sung dữ liệu thật thay vì mock.

## Ghi chú bằng chứng

Khi báo cáo, ghi command + ngày + test count + phần mock vs real + đường dẫn artifact/log (ví dụ log
pytest trong `.test-runs/`). Đây là test live (real HTTP, real MinIO, real publisher), không phải
unit test mock — chỉ chạy local, không dựa vào CI/CD.