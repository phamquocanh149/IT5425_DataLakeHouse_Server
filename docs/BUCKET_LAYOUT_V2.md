# Hướng dẫn chuyển sang Bucket Layout v2 (climate-serving)

> **DEPRECATED (2026-12-02):** bucket S3 `climate-serving` đã được gỡ bỏ. Tầng serving chỉ còn
> tồn tại ở volume local `settings.serving_path` (API + Dagster worker dùng chung); không còn
> `S3_BUCKET_SERVING`, `minio-init` chỉ tạo 4 bucket medallion, và `build_serving.py` không còn
> subcommand `publish`. Các mục nói về bucket serving/publish bên dưới chỉ còn giá trị lịch sử;
> phần layout key và tầng NLDAS hourly vẫn đúng.

Tài liệu này hướng dẫn thành viên trong nhóm chuyển từ layout bucket cũ (v1) sang layout
đã thiết kế trong `.agents/plans/BUCKET_DESIGN.MD`, gồm: **layout key theo thời gian + product**,
**tầng NLDAS hourly**, và **Monitoring API `/api/*`** phục vụ dashboard `monitor-ui`.

> Phạm vi: môi trường **dev/test tái tạo được từ nguồn**. Cách chuyển là **reset sạch**
> (xóa volume → dựng lại → ingest/build lại), **không migration/backfill**, đúng như
> "Quyết định triển khai" trong `BUCKET_DESIGN.MD`. Không áp dụng cho dữ liệu không tái tạo được.

Ngày: 2026-12-01 (Asia/Saigon).

---

## 1. Có gì mới so với v1

| Hạng mục | v1 (trước) | v2 (bản này) |
|---|---|---|
| Bucket | bronze, silver, gold, warehouse | **+ `climate-serving`** (đọc tối ưu cho dashboard) |
| Key layout | `dataset=<sha256>` content-addressed cho Bronze raw | Grammar đọc được: `<source>/<dataset>/<product=/date=/hour=...>/<object>` cho **artifact Silver/Gold/Serving**; raw ingestion giữ `object_key` v1 để không phá contract `/upload` |
| NLDAS | Silver/Gold theo **tuần** | **+ `nldas/hourly`** (mỗi giờ × 3259 ô) |
| Serving | không có | `serving/catalog`, `serving/grid`, `serving/feeds/*`, `serving/nldas/hourly`, `serving/usdm/history` |
| API | ingestion + Portal | **Monitoring API `/api/catalog|batches|status|spatial|usdm/history|regions/{id}/outlook|alerts|stream`** |
| Registry | schema cũ | + cột `product`, `observation_time`, `slot`, `rows`, `expected_rows`, `region_rows_json` (additive, nullable) |
| Alert | không có | ledger `metadata/monitor.sqlite3` (không nằm trong bucket) |

Nguyên tắc: **bucket = layer**, nguồn/dataset nằm ở prefix; state vận hành (alerts/status/stream)
nằm ở SQLite/event, **không** phải object.

---

## 2. Grammar key mới

Code: `src/climate_platform/s3/grammar.py` (hàm thuần, có test ở `tests/serving/test_grammar.py`).

```text
<bucket>/<source>/<dataset>/<partition...>/<object>
```

Ví dụ điển hình:

```text
# NLDAS raw giờ (Bronze)
climate-bronze/nldas/hourly/product=noah/date=2022-05-02/hour=09/nldas_noah0125_h.a20220502.0900.020_processed.nc

# NLDAS Silver giờ (mới)
climate-silver/nldas/hourly/product=fora/date=2022-05-02/hour=09/data.parquet

# Serving spatial cells
climate-serving/nldas/hourly/date=2022-05-02/hour=09/cells.parquet

# Batch summary / feature / zone
climate-serving/feeds/nldas_hourly/slots/year=2022/data.parquet
climate-serving/feeds/nldas_hourly/features/year=2022/data.parquet
climate-serving/feeds/nldas_hourly/zones/year=2022/data.parquet

# USDM history (order theo cells[] canonical)
climate-serving/usdm/history/year=2022/data.parquet

# Catalog + grid
climate-serving/catalog/v1/catalog.json
climate-serving/grid/reference.parquet
climate-serving/grid/adjacency.parquet
```

Quy ước partition: `product=fora|noah`, `date=YYYY-MM-DD`, `hour=HH` (UTC), `week_date=YYYY-MM-DD`,
`snapshot=YYYY-MM-DD`, `month=YYYY-MM`. Manifest: `<source>/_manifests/snapshot=<date>/manifest.json`.

> **Lưu ý quan trọng (khác biệt so với BUCKET_DESIGN mục 10.1):** raw upload qua `/upload` **vẫn**
> dùng `s3.keys.object_key` (`dataset=<sha256>`) vì đó là contract ingestion hiện có (Client +
> registry + test). Grammar v2 áp dụng cho **artifact đi ra** (Silver/Gold/Serving) và cho các key
> Bronze do medallion/serving builder sinh. Nếu nhóm muốn đổi cả raw ingestion key, làm thành một
> thay đổi contract riêng có cập nhật Client — không nằm trong bản này.

---

## 3. Cấu hình mới

### 3.1 `src/climate_platform/config.py`

- `S3_BUCKET_SERVING` (mặc định `climate-serving`).
- `ENABLE_MONITOR` (mặc định `True`) — bật/tắt router `/api/*`.
- `MONITOR_CADENCE_SECONDS` (mặc định 30) — nhịp SSE/heartbeat.
- Property `serving_path` → `<LOCAL_DATA_DIR>/serving` (mirror key serving).

### 3.2 `compose.yaml`

- `x-medallion-environment`, `api`, `minio-init` đã có `S3_BUCKET_SERVING`.
- API có `ENABLE_MONITOR`.
- Volume `serving:/storage/data_lake/serving` mount cho `api` (đọc) và `dagster-code`/
  `dagster-daemon` (ghi) để builder và monitor dùng chung cây serving local.

### 3.3 `.env`

Bucket/limit là default trong code, nên `.env` **không bắt buộc** thêm gì. Nếu muốn tắt monitor:

```bash
ENABLE_MONITOR=false
# hoặc đổi bucket:
S3_BUCKET_SERVING=climate-serving
```

### 3.4 `scripts/ops/minio-init.sh`

- Tạo thêm bucket `climate-serving` (private + versioning).
- Policy `climate-medallion-publish-v2` được cấp `GetObject/PutObject` trên
  `$S3_BUCKET_SERVING/*`. Chạy lại `minio-init` sau khi cập nhật để reconcile.

---

## 4. Chuyển môi trường: reset sạch (dev/test)

> Chỉ dùng cho dữ liệu tái tạo được. Không chạy cách này trên dữ liệu thật.

```bash
# 1) Dừng stack (KHÔNG dùng -v ở bước này để tránh xóa nhầm ngoài ý muốn)
docker compose down

# 2) Xóa đúng các volume của stack (MinIO data + registry + serving + cache)
docker volume rm \
  climate-platform_minio-data \
  climate-platform_registry \
  climate-platform_serving \
  climate-platform_medallion-cache \
  climate-platform_bronze

# 3) Dựng lại + tạo bucket/policy/versioning (minio-init)
docker compose up -d --build
docker compose logs minio-init    # phải thấy: Five private versioned buckets ... ready
```

> Tên volume có prefix project (mặc định `climate-platform_`). Kiểm tra bằng
> `docker volume ls | grep climate`. Không dùng `docker compose down -v` theo quy ước repo.

Nếu chạy local (không Docker): xóa `data_lake/{bronze,silver,gold,serving}`, `metadata/*.sqlite3`,
`warehouse/` rồi ingest lại.

---

## 5. Build lại dữ liệu (Bronze → Silver → Gold → Serving)

### 5.1 Ingest / crawl từ nguồn (Client hoặc script repo nguồn)

Dùng đúng script hiện có của từng nguồn (`scripts/process_data/*`, hoặc repo nguồn tương ứng:
`duy-nldas-script`, `USDM_PQA_draftrepo`, `USGS_PDT`, `NOAA_KienNT`) để đổ Bronze.

### 5.2 Medallion weekly (giữ nguyên hành vi khoa học)

```bash
# NLDAS weekly Silver+Gold (R25 drop ở Gold)
python scripts/process_data/nldas/run_bronze_to_gold.py
# NOAA / USGS / USDM
python scripts/process_data/noaa/run_noaa_bronze_to_gold.py
python scripts/process_data/usgs/run_usgs_bronze_to_gold.py
python scripts/process_data/usdm/run_usdm.py --source-root <src> --output-root <out>
```

### 5.3 NLDAS hourly (mới)

Hàm: `datasets/nldas/hourly.py::build_hourly_silver` (dùng lại `silver.read_hour`, **không** chia 168).
Chạy trong môi trường có `requirements-nldas.txt`:

```python
from climate_platform.datasets.nldas import hourly, paths
hourly.build_hourly_silver(
    "NOAH",
    bronze_root=paths.default_bronze_root(),
    references_dir=paths.default_references(),
    silver_root=paths.default_silver_root(),
    start=None, end=None,          # hoặc lọc date
)
```

Kết quả: `silver/nldas/hourly/product=noah/date=/hour=/data.parquet` (cột `grid_id, lon, lat,
slot`, các biến, hậu tố `_coverage`).

Qua CLI (cần `requirements-nldas.txt` → netCDF4/xarray):

```bash
python scripts/process_data/serving/build_serving.py hourly-silver \
  --product both --start 2022-05-02 --end 2022-06-28
```

### 5.4 Serving layer

Script mới: `scripts/process_data/serving/build_serving.py`.

```bash
# 1) Catalog JSON (mirror config.js) — chỉ cần Python thuần
python scripts/process_data/serving/build_serving.py catalog

# 2) Grid reference + adjacency (từ NLDAS grid + USDM A.csv nếu có)
python scripts/process_data/serving/build_serving.py grid \
  --adjacency ../USDM_PQA_draftrepo/gold/data/A.csv

# 3) USDM history từ usdmfinal.csv
python scripts/process_data/serving/build_serving.py usdm \
  --usdmfinal ../USDM_PQA_draftrepo/gold/data/usdmfinal.csv

# 4) NLDAS hourly cells (join FORA+NOAH + grid + USDM level)
python scripts/process_data/serving/build_serving.py nldas-hourly \
  --silver data_lake/silver/nldas --start 2022-05-02 --end 2022-06-28

# 5) Feed tables (slots/features/zones) cho 5 feed — đọc Silver/Gold đã build
python scripts/process_data/serving/build_serving.py feeds \
  --usgs-gold data_lake/gold/usgs --noaa-gold data_lake/gold/noaa

# 6) Chạy alert engine 14 luật trên serving/feeds vừa build (ledger metadata/monitor.sqlite3)
python scripts/process_data/serving/build_serving.py alerts

# 7) Build tất cả + publish lên climate-serving (chạy bằng identity medallion)
python scripts/process_data/serving/build_serving.py all \
  --usdmfinal ../USDM_PQA_draftrepo/gold/data/usdmfinal.csv \
  --adjacency ../USDM_PQA_draftrepo/gold/data/A.csv \
  --usgs-gold data_lake/gold/usgs --noaa-gold data_lake/gold/noaa \
  --publish
```

`feeds/*` (slots/features/zones) được sinh bởi `serving/feeds.py::build_feed_tables` từ
observations dài `(slot, feature_id, cell_id, value)` (xem `serving/observations.py`) + grid
(+ levels USDM). Đây là engine aggregate dùng chung cho 5 feed của dashboard, đã nối vào CLI
(`feeds`) và `all`; mỗi feed có `manifest.json`. `alerts` chạy 14 luật và ghi ledger.

Grid canonical: truyền `--states-geojson` trỏ tới `TQH-An-Visualize/G7-QLDL/BTL/eda/geo/
us-states.json` để gán `state/region/corn` chuẩn dashboard (cần `shapely`, `requirements-gis.txt`).
Không có GeoJSON thì region là nearest-centroid placeholder và `state=None` (đã ghi rõ).

---

## 6. Monitoring API `/api/*`

Router: `src/climate_platform/modules/monitor/` (mount trong `app.py` khi `ENABLE_MONITOR`).

| Endpoint | Nguồn |
|---|---|
| `GET /api/catalog` | `serving/catalog/v1/catalog.json` (fallback default nếu chưa build) |
| `GET /api/batches?feedId=&from=&to=` | `serving/feeds/<feed>/slots|features|zones` |
| `GET /api/status` | latest slot mỗi feed + cadence |
| `GET /api/spatial?at=` | `serving/nldas/hourly/date=/hour=/cells.parquet` (+ usgs stations) |
| `GET /api/usdm/history?weeks=` | `serving/usdm/history/year=*` (levels theo `order`) |
| `GET /api/regions/{id}/outlook` | dẫn xuất từ serving cells |
| `GET /api/alerts?status=` / `POST /api/alerts/{id}/ack|resolve` | `metadata/monitor.sqlite3` |
| `GET /api/stream` | SSE tick + open alerts |

Kiểm tra nhanh:

```bash
curl -s http://127.0.0.1:8000/api/catalog | head
curl -s "http://127.0.0.1:8000/api/status" | python -m json.tool
curl -s "http://127.0.0.1:8000/api/usdm/history?weeks=4" | python -m json.tool
```

Trên dashboard: mở `monitor-ui/index.html?api=http://127.0.0.1:8000` (thay URL theo môi trường).
API đã bật CORS cho origin loopback (`MONITOR_CORS_ORIGIN_REGEX`, mặc định
`http(s)://localhost|127.0.0.1` mọi cổng); set biến này rỗng để tắt, hoặc chỉnh regex khi chạy
sau reverse proxy. Portal vẫn ở `/api/portal/v1`, ingestion ở `/upload`.

> **Môi trường API:** đọc Parquet cần `pyarrow`/`pandas`. Image API (`Dockerfile`) cài
> `requirements-serving.txt` nên các endpoint dữ liệu chạy được. Nếu chạy host thiếu stack này, các
> endpoint dữ liệu trả `503` (không crash), còn `/api/catalog` và `/api/alerts` vẫn chạy.

---

## 6.1 Serving có version + tự động refresh (zero-downtime)

Từ bản này serving chạy theo **snapshot bất biến + con trỏ `current`** thay vì ghi đè cây
API đang đọc:

```text
<serving_root>/versions/<build_id>/...   # một snapshot đầy đủ (feeds/, nldas/, usdm/, catalog/, grid/…)
<serving_root>/current -> versions/<id>  # symlink, đổi bằng os.replace (atomic)
<serving_root>/_build_state.json          # build_id gần nhất + fingerprint input theo source
```

- `serving/paths.py::serving_root()` resolve `current`; **chưa có `current` thì dùng layout
  phẳng cũ** nên môi trường hiện tại không cần migrate.
- API resolve `current` **một lần/request** (`modules/monitor/service.py`), nên một response
  luôn nhất quán một version kể cả khi swap xảy ra giữa request. File trong version ghi atomic
  (`.tmp` + `os.replace`), nên không đọc file dở.
- Build mới ghi vào `versions/<id>` mới; nếu verify fail (rỗng, còn `.tmp`, feed thiếu
  `manifest.json`) thì **không swap**, `current` cũ giữ nguyên. Swap xong mới prune theo
  `SERVING_VERSION_RETENTION` (mặc định 3, không bao giờ xoá version đang active).

### Tự động khi có data mới

Trigger nằm ngay trong publisher (`serving/trigger.py::maybe_refresh`), chạy cùng job
medallion nên **Dagster schedule medallion 5 phút cũng kích hoạt nó**; thêm vào đó schedule
`serving_publish_all` (cũng 5 phút) chạy lại serving như backstop (xem mục Dagster bên dưới):

- `NOAA`: sau khi Silver+Gold complete → `refresh_noaa` (versioned).
- `USGS`: sau khi pipeline Silver/Weekly/Gold complete → rebuild `feeds/usgs_daily` +
  `serving/usgs/stations` (lớp "Trạm đo") từ run paths trong `report.details`.
- `USDM`: sau khi publish xong → rebuild `usdm/history` + `feeds/usdm_weekly` từ `usdmfinal.csv`.
- `NLDAS hourly`: **không** tự chạy trong publisher tuần; cần bước `hourly-silver`
  (`requirements-nldas.txt`) rồi `build_serving.py nldas-hourly` vì phụ thuộc netCDF/xarray.

`maybe_refresh` fingerprint input (path, size, mtime-ns) và so với `_build_state.json`; input
không đổi thì **skip**, không swap. Lỗi serving là best-effort: không làm hỏng medallion publish,
và `current` vẫn là snapshot cũ.

### Orchestration Dagster (asset/job/schedule)

Ngoài hook publisher, serving còn có một lớp Dagster riêng
(`src/climate_platform/orchestration/serving.py`), là **backstop/reconciler** downstream của
medallion:

- **Quyết định input: A — đọc cache local.** Asset đọc Silver/Gold từ
  `MEDALLION_PUBLISH_CACHE_ROOT` (Compose: `/worker-cache`, volume `medallion-cache`), cùng
  input với publisher fast path; không tải lại từ bucket, không đọc raw Bronze ở request time.
  Layout theo source: `noaa/{silver,gold}`, `nldas/silver`, `usdm/source/gold/data/usdmfinal.csv`,
  `usgs/{silver,gold}` (legacy) hoặc `usgs/bundles/<sha>/{silver,gold}`.
- **Chế độ: hybrid.** Hook publisher vẫn là fast path; Dagster asset gọi cùng
  `maybe_refresh`/`refresh_source` (một nguồn sự thật, không nhân đôi logic build). Đặt
  `SERVING_AUTO_REFRESH=false` để chạy **Dagster-only** (asset là đường duy nhất).
- **Assets**: `serving_catalog`, `serving_grid` (prerequisite dùng chung, không phụ thuộc
  medallion); `serving_feeds_{nldas,noaa,usdm,usgs}` phụ thuộc `{source}_silver` +
  `{source}_gold` + grid + catalog. Dependency dùng non-data `deps=` nên job serving-only
  **không** chạy lại medallion.
- **Jobs/schedule**: `serving_publish_all` (schedule `2-59/30 * * * *`, chỉ serving, skip khi input
  không đổi), `serving_publish_<source>` (chạy tay theo nguồn), `serving_backfill_all`
  (medallion + serving cho backfill thủ công; đặt `config.force=true` để bỏ qua fingerprint).
- **Idempotent**: fingerprint `(path, size, mtime-ns)` so với `_build_state.json` theo source;
  không đổi thì skip, **không swap**. Catalog/grid ghi fingerprint dưới key `catalog`/`grid`.
- **Lock**: `versioned_build` giữ `.serving-build.lock` suốt build+swap (một builder tại một
  thời điểm). Lock medallion (`cache/<source>/publish.lock`, `medallion.lock`,
  `.pipeline.lock`) là độc lập; thứ tự luôn medallion → serving, và asset serving-only chỉ giữ
  lock serving nên không deadlock (chỉ chờ, không giữ lock medallion).
- **Zero-downtime**: asset ghi `versions/<id>` rồi swap `current` bằng `os.replace`; API resolve
  `current` một lần/request nên `/api/*` không thấy cây nửa vời.

> **NLDAS hourly**: `serving_feeds_nldas` chỉ build feed `nldas_hourly` khi cache đã có
> `silver/nldas/hourly/...`. Bảng `nldas/hourly/.../cells.parquet` (spatial) và bước
> `hourly-silver` (Bronze `.nc` → Silver, cần `xarray`/`netCDF4`) **ngoài phạm vi** lớp Dagster
> này; chạy bằng `build_serving.py hourly-silver` trên worker có `requirements-nldas.txt`.

### Warehouse (Gold → `climate-warehouse`)

Asset `warehouse_gold` (`orchestration/warehouse.py`) ghép 4 Gold thành bảng tuần
`(week_date, grid_id)` bằng package `climate_platform.datamart`, ghi
`gold_merged.{csv,parquet,manifest.json}` rồi upload snapshot lên bucket `climate-warehouse`:

- **Input**: cache local `MEDALLION_PUBLISH_CACHE_ROOT` (cùng nguồn serving). Resolver
  `datamart/cache.py` ánh xạ `nldas/gold`, `noaa/gold`, `usdm/products`, bundle USGS mới nhất
  sang `GoldRoots`; không tải từ S3.
- **Điều kiện**: chỉ build khi cả 4 nguồn có mặt và phủ cùng các tuần thứ Ba (`strict`). Thiếu
  dữ liệu → asset trả `WAITING` (không fail schedule); input không đổi → `SKIPPED` theo
  fingerprint `(path, size, mtime-ns)` lưu ở `_warehouse_build_state.json`.
- **Output key**: `snapshots/gold_merged/build=<utc>/{csv,parquet,manifest.json}` (data trước,
  manifest sau) + pointer `snapshots/gold_merged/current.json`; upload qua `LayerStore` nên
  checksum/size được verify. Ghi local tại `WAREHOUSE_OUTPUT_DIR` (Compose:
  `/worker-cache/warehouse`).
- **Jobs/schedule**: `warehouse_publish_all` (schedule phút `4-59/30`, chỉ warehouse),
  `warehouse_backfill_all` (medallion + serving + warehouse cho backfill tay). Lock build là
  `.warehouse-build.lock` (non-blocking; run trùng trả `BUSY`).
- **Quyền**: user medallion cần Get/Put trên `climate-warehouse`
  (`scripts/ops/minio-init.sh`); CLI local là `climate-datamart-build`.

### Lệnh thủ công

```bash
# Build versioned (mặc định) + tự swap; --no-versioned để ghi thẳng layout cũ
python scripts/process_data/serving/build_serving.py all --usdmfinal ... --usgs-gold ...
python scripts/process_data/serving/build_serving.py feeds --usgs-gold <gold_run>   # chỉ feed USGS

# Publish snapshot đang active lên bucket climate-serving
python scripts/process_data/serving/build_serving.py publish

# Warehouse: merge Gold -> tuần; --allow-missing-weeks để lấy phần giao thay vì chờ đủ 4 nguồn
climate-datamart-build --json
climate-datamart-build --allow-missing-weeks --overwrite

# Dagster: rebuild serving (backstop) hoặc backfill medallion+serving+warehouse
dagster job launch -j serving_publish_all
dagster job launch -j serving_backfill_all     # kèm run config ops.*.config.force=true nếu cần
dagster job launch -j warehouse_publish_all
dagster job launch -j warehouse_backfill_all
```

### Rollback / retention

```bash
# Liệt kê version và trỏ lại bản trước (không downtime)
ls data_lake/serving/versions
ln -sfn versions/<build_id_cu> data_lake/serving/.current.tmp && \
  mv -T data_lake/serving/.current.tmp data_lake/serving/current   # Linux
```

Trên macOS `mv -T` không có; dùng Python:
`os.replace('.current.tmp', 'current')` sau khi `os.symlink('versions/<id>', '.current.tmp')`.
Set `SERVING_VERSIONING=false` để quay lại ghi đè phẳng, hoặc `SERVING_VERSION_RETENTION` để
giữ nhiều/ít bản hơn.

> Bucket `climate-serving` do `scripts/ops/minio-init.sh` tạo cùng 4 bucket còn lại. API đọc
> bản local (`LOCAL_DATA_DIR/serving`) nên vẫn chạy nếu bucket chưa có; `publish` mới cần bucket.

## 7. Ảnh hưởng phía Client

- **Ingestion `/upload` không đổi**: path/header/multipart, `metadata.status`, `VERIFIED`/`DUPLICATE`,
  `dataset_key`/`sha256`/`revision` giữ nguyên. Client không cần sửa để continue gửi dữ liệu.
- Thay đổi chỉ ở **artifact đọc**: Silver/Gold/Serving dùng grammar v2 (đọc-mostly).
- Nếu Client có đường dẫn cứng tới object key Silver/Gold cũ, cập nhật theo mục 2. Dependency
  duy nhất của dashboard là **Monitoring API**, không đọc thẳng bucket.

---

## 8. Kiểm tra trước khi coi là xong

```bash
# Lint/format/test local (không dùng CI — xem AGENTS.md)
.venv/bin/python -m ruff check --no-cache .
.venv/bin/python -m ruff format --check --no-cache .
.venv/bin/python -m pytest -q            # cần sibling Client / CLIENT_REPO_PATH

# Riêng phần mới (không cần dữ liệu thật)
.venv/bin/python -m pytest -q tests/serving tests/monitor
```

Checklist:

- [ ] `minio-init` tạo `climate-serving` và policy có `PutObject` vào `$S3_BUCKET_SERVING/*`.
- [ ] `catalog/v1/catalog.json` tồn tại và có `checksum` 64 hex.
- [ ] `grid/reference.parquet` có cột `cell_id,lon,lat,region,dir,state,corn`.
- [ ] `usdm/history/year=*/data.parquet` có `week_date,cell_id,level,order`.
- [ ] `nldas/hourly/date=/hour=/cells.parquet` có 12 biến + `usdm_level`, `nldas_coverage`.
- [ ] `GET /api/catalog`, `/api/status`, `/api/usdm/history` trả JSON hợp lệ.
- [ ] `POST /api/alerts/{id}/ack|resolve` cập nhật đúng `status`.
- [ ] `data_lake/serving/current` là symlink tới `versions/<id>` và `_build_state.json` có fingerprint.
- [ ] Build lần 2 khi input không đổi → `[serving-trigger] <source> unchanged; skip` (không swap).
- [ ] Build lỗi/verify fail → `current` không đổi, version hỏng bị xoá.

---

## 9. Phạm vi đã triển khai & phần còn lại

**Đã có trong bản này**

- Grammar key v2 (`s3/grammar.py`) + test.
- `S3_BUCKET_SERVING`, `ENABLE_MONITOR`, `serving_path`; `minio-init` + compose.
- NLDAS **hourly Silver** (`datasets/nldas/hourly.py`) + CLI `hourly-silver`.
- Serving builders: `catalog` (mirror `config.js`), `grid` (+adjacency, state/region/corn từ
  US-states GeoJSON khi có `--states-geojson`), `feeds` (slots/features/zones + manifest),
  `observations` (NLDAS/USDM/USGS/NOAA → long), `usdm history` (order theo grid canonical),
  `nldas hourly cells` (+manifest), `publish`, `manifest`.
- Monitoring API `/api/*` đọc serving + ledger; cell/gage/outlook map camelCase đúng contract;
  SSE phát `data: {type: tick|alert|alertUpdate}`; image API có pandas/pyarrow
  (`requirements-serving.txt`).
- Alert engine 14 luật (`modules/monitor/rules.py`) + CLI `alerts`, ledger gộp cảnh báo.
- Registry cột batch-lookup (`product/observation_time/slot`) được suy ra ngay lúc ingest
  (`common/batch_fields.py`), không đổi contract `/upload`.
- Script build `scripts/process_data/serving/build_serving.py`: `catalog`, `grid`,
  `hourly-silver`, `usdm`, `nldas-hourly`, `feeds`, `alerts`, `publish`, `all`.
- Serving **versioned**: `serving/publish_version.py` (build immutable snapshot, verify, atomic
  `current` swap, retention, `_build_state.json`); read path resolves `current` once/request with
  legacy flat-tree fallback.
- Serving **tự động**: `serving/trigger.py::maybe_refresh` (fingerprint + skip) gọi từ publisher
  NOAA/USGS/USDM; `serving/usgs_stations.py` dựng `serving/usgs/stations` cho lớp "Trạm đo".
- Docs + test (`tests/serving`, `tests/monitor`, `tests/common`).

**Bằng chứng local (2026-12-02, macOS host, venv dev + `requirements-serving.txt`)**

- `ruff check --no-cache .` → All checks passed; `ruff format --check` trên các file đổi → đã format.
- `pytest -q tests/serving tests/monitor tests/datasets` → **119 passed**, 4 fail **có sẵn** ở
  `test_observations.py` / `test_serving_builders.py` (module không đổi: `usdm`/`feeds`/`grid`) —
  không do thay đổi này.
- Test mới: `tests/serving/test_paths_versioning.py`, `test_publish_version.py`, `test_refresh.py`,
  `test_usgs_stations.py`, `test_trigger.py`, `test_version_race.py` (race chạy 30/30 pass).
- Chưa chạy: Docker/compose smoke và build trong image (image API/worker còn code cũ, cần rebuild
  để hưởng thay đổi); `nldas_hourly` auto-refresh cần stack netCDF nên không kiểm trong lượt này.

**Còn lại (môi trường / cần chốt, không phải code thiếu)**

- **Reset sạch + build lại**: xóa volume dev rồi `docker compose up --build`, crawl/ingest lại
  nguồn, rồi chạy `build_serving.py all` (mục 4–5). Không làm trên dữ liệu thật.
- **Baseline climatology `mu/sd`**: hiện leak-safe trong-window (expanding prior slots) + cờ
  `baseline_window` trong catalog. Nếu cần đúng EDA `≤2014`, crawl mở rộng và truyền `baseline`
  frame vào `build_feed_tables`.
- **Region/state polygons**: dùng `--states-geojson` với GeoJSON dashboard để có `rg:`/`corn`
  chính xác; nếu không, grid giữ placeholder nearest-centroid (đã ghi rõ trong catalog).
- **Raw Bronze key grammar v2** cho `/upload` (nếu muốn) — thay đổi contract Client riêng; hiện
  giữ `s3.keys.object_key` để không phá Client.
- **SSE `batch` xuyên tiến trình**: bus hiện là in-process (alert/tick/alertUpdate). Batch mới do
  worker build không tự đẩy sang API process; UI vẫn thấy qua polling `/api/batches`. Cần broker
  dùng chung nếu muốn SSE `batch` real-time.

---

## 10. Rollback

Vì là reset sạch, rollback = quay lại image/commit trước và dựng lại volume cũ (dữ liệu dev
tái tạo được). Không có migration ngược cần chạy. Nếu đã bật `ENABLE_MONITOR` mà gặp sự cố, tắt
bằng `ENABLE_MONITOR=false` rồi `docker compose up -d` — ingestion/Portal không bị ảnh hưởng.

---

## 11. Troubleshooting

| Triệu chứng | Nguyên nhân / xử lý |
|---|---|
| `503 Parquet support requires ...` | Host API thiếu pandas/pyarrow → cài `requirements-serving.txt` (image API đã cài) |
| `Invalid bucket name` khi `minio-init` | Thiếu `S3_BUCKET_SERVING` trong env; script đã default, kiểm tra compose env |
| `/api/batches` rỗng | Chưa build `serving/feeds/*` hoặc sai `feedId`; kiểm tra `serving/feeds/<feed>/slots` |
| `/api/spatial` rỗng | Chưa build NLDAS hourly cells; chạy `build_serving.py nldas-hourly` |
| `alert 404` | `alert_id` không tồn tại trong `metadata/monitor.sqlite3` |
| `usdm history` sai thứ tự `levels` | `order` phải theo canonical `cells[]`; build lại từ `usdmfinal.csv` |