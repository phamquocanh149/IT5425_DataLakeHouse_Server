# Thiết kế lại bucket phục vụ Dashboard giám sát (G7 · monitor-ui)

> Mục tiêu: từ **cây Bronze + script xử lý thực tế** của 4 nguồn (NLDAS, USDM, USGS, NOAA),
> thiết kế lại layout bucket/layer + tầng **serving** sao cho backend trả được đúng hợp đồng
> `/api/*` của dashboard `TQH-An-Visualize/G7-QLDL/BTL/monitor-ui`, gồm cả **chỉ số NLDAS theo
> giờ** mà hiện tại Server chưa có.
>
> Đây là **tài liệu thiết kế**. Chưa phải thay đổi code.
>
> **Cách triển khai: reset sạch** — xóa hết docker volumes rồi dựng lại và ingest lại từ nguồn,
> **không migration/backup, không giữ legacy** (xem "Quyết định triển khai" ngay dưới). Chỉ cần
> cập nhật contract Client/Server cho layout mới.

Ngày soạn: 2026-12-01 (Asia/Saigon).

---

## Quyết định triển khai: reset sạch, không migration

> **Chốt cách làm cho layout mới:** chạy lại **từ đầu**, không mang dữ liệu cũ theo.
> Triển khai bằng cách **xóa hết docker volumes** (MinIO data + registry SQLite + các volume
> runtime) rồi `docker compose up` dựng lại sạch, sau đó **crawl/ingest + build lại toàn bộ**
> Bronze → Silver → Gold → Serving từ nguồn.
>
> - **Không viết migration/backfill**, **không giữ đường đọc legacy** (`object_key` cũ,
>   registry schema cũ) trong giai đoạn chuyển tiếp.
> - Đây là đổi phạm vi có chủ đích so với phần "Compatibility phải giữ" trong `AGENTS.md`:
>   áp dụng **chỉ cho môi trường dev/test của đồ án này**, vì dữ liệu hiện có là dữ liệu test
>   tái tạo được từ nguồn, không phải dữ liệu người dùng cần bảo toàn.
> - Hệ quả: các mục "migration + backup" / "giữ legacy" ở mục 10 và mục 13 dưới đây **được bỏ**;
>   thay bằng "wipe volumes → rebuild từ nguồn".
> - Vẫn **không** dùng cách này cho dữ liệu thật/dữ liệu không tái tạo được; khi đó quay lại
>   quy tắc backup + migration của `AGENTS.md`.

---

## 0. Tóm tắt điều hành

Dashboard không đọc thẳng bucket. Nó gọi một `DataSource` (`js/api.js`) gồm hai chế độ:
`MockDataSource` (simulator) và `HttpDataSource` (backend thật). Backend thật phải cung cấp
`/api/catalog`, `/api/batches`, `/api/status`, `/api/spatial`, `/api/usdm/history`,
`/api/regions/{id}/outlook`, `/api/alerts`, `/api/stream`.

Vấn đề cốt lõi với layout hiện tại:

1. **Granularity**: dashboard cần **batch theo giờ** cho `nldas_hourly`; Server/Silver hiện chỉ có
   **tuần tham chiếu** (gộp 168 giờ). → thiếu tầng dữ liệu theo giờ.
2. **Truy vấn**: Bronze hiện content-addressed (`dataset=<sha256>`) → không tra cứu theo
   `(nguồn, product, thời điểm)`.
3. **Sản phẩm**: NLDAS tách 2 product FORA/NOAH; dashboard coi là **1 feed 12 biến**.
4. **Thiếu tầng serving** được tối ưu cho đọc (batch summary, feature/zone aggregate, spatial cells,
   USDM history) và **thiếu lớp API** `/api/*`.

Thiết kế mới thêm **`climate-serving`** (tầng dữ liệu precompute cho dashboard), đổi Bronze sang
**time-partitioned + product-aware + manifest**, giữ Silver/Gold khoa học hiện có và thêm
**NLDAS hourly** ở Silver/Serving.

---

## 1. Hợp đồng Dashboard cần (nguồn: `monitor-ui/README.md`, `config.js`)

Mọi thời gian là **epoch ms UTC**.

| Endpoint | Trả về | Nguồn dữ liệu cần |
|---|---|---|
| `GET /api/catalog` | `{datasets, regions, levels, zones}` | file catalog tĩnh (mirror `config.js`) |
| `GET /api/batches?feedId=&from=&to=` | `Batch[]` | batch summary + feature aggregate + zone aggregate |
| `GET /api/alerts?status=` | `Alert[]` | ledger cảnh báo (operational) |
| `GET /api/status` | `{now, running[], nextSlot{}}` | batch slots + lịch cadence |
| `GET /api/spatial` | `{at, usdmSlot, cells[], gages[]}` | spatial snapshot (NLDAS cell + USDM level) |
| `GET /api/usdm/history?weeks=` | `[{slot, levels[]}]` | USDM cell theo tuần (order theo `cells`) |
| `GET /api/regions/{id}/outlook` | outlook vùng | hist/usdm/fc dẫn xuất |
| `POST /api/alerts/{id}/ack|resolve` | `Alert` | ledger (mutable) |
| `GET /api/stream` (SSE) | event `batch|alert|tick` | runtime event bus (không phải bucket) |

Feed & cadence (`config.js:38-130`):

| feedId | dataset | cadence | slot | features |
|---|---|---|---|---|
| `usdm_weekly` | usdm | weekly (Thứ 4 13h, tuần hiệu lực Thứ 3) | đầu tuần USDM | `drought` (0..5), `d2plus` |
| `nldas_hourly` | nldas | **hourly** | đầu giờ | `apcp, evp, pevap, pevpr, soilm, ssrun, tsoil, lai, snod, snom, snowc, weasd` |
| `usgs_daily` | usgs | daily 06h | đầu ngày | `percFlow7day/14day/28day` |
| `noaa_tele` | noaa | daily 12h | đầu ngày | `pna, nao, ao` |
| `noaa_enso` | noaa | weekly (Thứ 2 15h) | đầu tuần | `enso, enso14, enso28, enso84` |

Batch shape (rút gọn, `README.md:75-122`): `id, feedId, datasetId, slot, startedAt, arrivedAt,
latencyMin, rows, expectedRows, regionRows, columns, features{mean,mu,sd,nullRate,z,min,max,byZone,
hotCells}, extra, checksum, duplicate, flags`. `byZone` = `{ "dir:W"|[v,mu,sd], "rg:SW"|..., "lv:3"|... }`.

---

## 2. Hiện trạng dữ liệu thực tế (khảo sát cây thư mục + parquet)

### 2.1 NLDAS — repo `qtri-dlieu-truc-quan-hoa`

```
src/bronze/data/
  FORA/<YYYY-MM>/nldas_fora0125_h.a<YYYYMMDD>.<HHMM>.020_processed.nc   (+ .zip theo tháng)
  NOAH/<YYYY-MM>/nldas_noah0125_h.a<YYYYMMDD>.<HHMM>.020_processed.nc   (+ .zip theo tháng)
src/silver/data/nldas/{FORA,NOAH}/year=<YYYY>/data.parquet   (+ schema_metadata.json, manifest_*.json)
src/gold/data/nldas/{FORA,NOAH}/year=<YYYY>/data.parquet
src/references/{grid_reference.parquet, week_dates.csv, reference_manifest.json}
```

- Phạm vi: **2020-01 → 2022-06**; file giờ, mỗi tháng ~ 674–746 file; FORA ~6.5 GB, NOAH ~23 GB.
- `read_hour` (`silver.py:59`, bản Server) reduce block 4×4 (0.125° → 0.5°): `apcp` = sum block,
  biến khác = mean block, mỗi giờ; grid tham chiếu **3259 ô**.
- Silver weekly giữ **3259 ô** (`*_valid_hours`, `*_min_valid_pixel_fraction`); Gold **bỏ R25** còn **3258 ô**.
- Cột Gold FORA: `grid_id, week_date, lat, lon, apcp, pevap, quality_status, n_source_hours,
  source_manifest_id, processing_version, aggregation_profile`.
- Cột Gold NOAH: `... evp, pevpr, soilm, ssrun, tsoil, lai, snod, snom, snowc, weasd ...`.
- Lịch tuần: **130 Thứ 3**, `2020-01-07 → 2022-06-28` (`reference_manifest.json`).

### 2.2 USDM — repo `USDM_PQA_draftrepo`

```
bronze/data/{impacts,oconus,shp}/USDM_<YYYYMMDD>_{I,O,M}.zip   (M/ giải nén shapefile)
bronze/data/manifest_download.csv
silver/data/drought_polygons/week_date=<YYYY-MM-DD>/data.parquet   (130 tuần, 625 features)
silver/data/{manifests,quality_reports,metadata}/
gold/data/usdmfinal.csv  (130 tuần × 3259 ô = 423.670 dòng: time,grid,lon,lat,drought)
gold/data/A.csv          (ma trận kề 3259×3259)
gold/data/USDMRasterized.rda
```

- Nhãn `drought` 6 mức: `0, D0, D1, D2, D3, D4` (map 0..5).
- Silver schema polygon: `week_date, time_id, dm_value, drought_category, drought_name,
  shape_length, shape_area, geometry, source_file, source_object_id, is_geom_repaired, processed_at`.

### 2.3 USGS — repo `USGS_PDT`

```
bronze/data/{catalog.json, discovery_manifest.json, crawl_manifest.json, checkpoint.sqlite,
             raw/discovery/, raw/daily/<...>.json.gz + .meta.json,
             normalized/region=XX/year=YYYY/USGS-XXXXXXXX.parquet,
             reports/quality.json, reports/unresolved_jobs.json, csv/}
silver/data/medallion/silver/<RUN_ID>/{station_daily/region=XX/year=YYYY/*.parquet,
             station_weekly/year=YYYY/SITE.parquet, stations.parquet, baseline_coverage.parquet,...}
gold/data/medallion/gold/<RUN_ID>/grid_weekly/year=YYYY/YYYYMMDD.parquet
gold/.../filled (p7/p14/p28_filled, fill_method, fill_huc_level)
```

- Gold `grid_weekly`: `grid_id, week_date, p7, p14, p28, n_stations7/14/28,
  mean_huc{8|6|4}_{7|14|28}, idw_huc..., n_donors_huc..., reason_huc...`.
- 156 Thứ 3 (2020–2022), grid lấy từ input (mặc định 3259 ô), NA có cấu trúc ~33.4%.

### 2.4 NOAA — repo `NOAA_KienNT`

```
bronze/data/ingest_date=<YYYY-MM-DD>/{norm.daily.ao.cdas.z1000...csv,
   norm.daily.nao.cdas.z500...csv, norm.daily.pna.cdas.z500...csv, wksst9120.for, _manifest.json}
silver/data/{climate_daily.parquet (1461 ngày: date,ao,nao,pna),
             enso_weekly.parquet (209 tuần: source_week_date,nino34_sst,nino34_ssta)}
gold/data/climate_weekly.parquet (130 tuần: week_date,ao,nao,pna,enso,enso14,enso28,enso84)
```

### 2.5 Dashboard — repo `TQH-An-Visualize/G7-QLDL`

- `monitor-ui/` (UI + contract), `eda/results/*.json` (thống kê), `report/03_du_lieu_va_tien_xu_ly.md`
  (từ điển 45 biến), `report/05_ket_qua_eda.md`.
- Sim grid 1° (819 ô); dataset thật 0.5° (3259 ô). Cell id dùng `grid` (vd `C6`), có `region`, `dir`,
  `state`, `corn`, `level`, `prevLevel`, `soilZ`, `nldasCoverage`.
- Vùng: 9 vùng NOAA (`App.REGIONS`) + 5 hướng (`dir`) + nhóm theo mức USDM (`lv:0..5`) + cả nước.
- EDA chống rò rỉ: climatology chỉ từ **năm huấn luyện ≤ 2014** (`README.md:93`).

---

## 3. Nguyên tắc thiết kế

1. **Layer = bucket**: `climate-bronze`, `climate-silver`, `climate-gold`, **`climate-serving`**
   (mới), `climate-warehouse` (giữ cho tương lai). Nguồn/dataset nằm ở **prefix**, không tách bucket.
2. **Bronze bất biến + tra cứu được**: object key **đọc được** (source/dataset/product/time) + mỗi
   snapshot có `_manifests/<snapshot>/manifest.json` (sha256, bytes, URL gốc). Ghi `IfNoneMatch`,
   versioning bật; không ghi đè.
3. **Silver = chuẩn hoá, giữ đủ ô**; **Gold = ML-ready, đúng policy khoa học** (R25 drop, weekly).
4. **Serving = precompute cho đọc**: bảng dẹt, partition theo `feed/date`, không join nặng lúc query;
   tuyệt đối **không** đọc `.nc` lúc phục vụ dashboard.
5. **Content-addressed + time-index song song**: giữ `sha256` trong metadata để audit, nhưng đường
   dẫn chính **theo thời gian** để `GET`/`LIST` prefix trả lời "9h ngày X" trong 1 lần liệt kê.
   Revision lịch sử nằm trong `versions/` hoặc `_manifests/` để không phá path chính.
6. **Mọi artifact có manifest** (sha256, row count, schema, source manifest id, build timestamp).
7. **Không trộn state vận hành vào bucket**: `alerts`, `status`, `stream` là state runtime
   (control SQLite / event bus), không phải object. Bucket chỉ chứa dữ liệu đọc-mostly.

---

## 4. Grammar bucket/prefix (đề xuất)

```
<bucket>/<source>/<dataset>/<partition...>/<object>
```

- `<source>`: `nldas | usdm | usgs | noaa` (lowercase).
- `<dataset>`: `hourly | weekly | polygons | streamflow | teleconnection | enso | grid | ...`.
- `<partition...>`: Hive-style `k=v` segments, theo thời gian và product.
- `<object>`: tên file gốc (raw) hoặc `data.parquet` (đã xử lý) hoặc `<YYYYMMDD>.parquet`.

Quy ước chung:

| Ý | Quy ước |
|---|---|
| Thời điểm | `date=YYYY-MM-DD`, `hour=HH` (UTC), `week_date=YYYY-MM-DD`, `month=YYYY-MM` |
| Nguồn gốc ảnh hưởng | NLDAS thêm `product=fora|noah` |
| Snapshot crawl | `snapshot=YYYY-MM-DD` (NOAA/USGS) hoặc `ingest_date=YYYY-MM-DD` giữ tương thích NOAA |
| Manifest | `<source>/_manifests/snapshot=<date>/manifest.json` |
| Phiên bản lịch sử | `<source>/_versions/<sha256>/...` (chỉ khi cần giữ raw bị thay revision) |
| Không dùng | `dataset=<sha256>` làm path chính (giữ trong manifest/metadata thay vì path) |

---

## 5. Thiết kế từng tầng & từng nguồn

### 5.1 `climate-bronze` (raw, bất biến, tra cứu theo thời gian)

**NLDAS** (sửa từ `src/bronze/data/{FORA,NOAH}/<YYYY-MM>/`):

```
bronze/nldas/hourly/product=fora/date=2022-05-02/hour=09/
    nldas_fora0125_h.a20220502.0900.020_processed.nc
bronze/nldas/hourly/product=noah/date=2022-05-02/hour=09/
    nldas_noah0125_h.a20220502.0900.020_processed.nc
bronze/nldas/_manifests/snapshot=2022-06-30/manifest.json
```

- `hour=HH` chính là giờ trong tên file (`a<YYYYMMDD>.<HHMM>`), nên liệt kê prefix
  `product=fora/date=2022-05-02/hour=09/` trả đúng 1 object cho "9h ngày đó".
- Optional thêm `month=YYYY-MM/` nếu muốn nhóm theo tháng như pipeline crawl hiện tại; nếu vậy giữ
  **một** kiểu path (khuyến nghị `date=/hour=` để truy vấn giờ).
- Manifest 1 snapshot: liệt kê `product,datetime,path,sha256,bytes,source_url,source_version`.

**NOAA**:

```
bronze/noaa/teleconnection/snapshot=2026-10-17/
    norm.daily.ao.cdas.z1000.19500101_current.csv
    norm.daily.nao.cdas.z500.19500101_current.csv
    norm.daily.pna.cdas.z500.19500101_current.csv
    wksst9120.for
    _manifest.json
```

(Giữ `ingest_date=` như alias nếu muốn tương thích repo NOAA hiện tại.)

**USDM**:

```
bronze/usdm/weekly/week_date=2022-06-28/raw/USDM_20220628_M.zip
bronze/usdm/weekly/week_date=2022-06-28/raw/USDM_20220628_I.zip
bronze/usdm/weekly/week_date=2022-06-28/shp/USDM_20220628_M/...        (giải nén khi cần)
bronze/usdm/_manifests/snapshot=2022-06-28/manifest.json
```

**USGS**:

```
bronze/usgs/streamflow/snapshot=2026-11-24/catalog.json
bronze/usgs/streamflow/snapshot=2026-11-24/checkpoint.sqlite
bronze/usgs/streamflow/snapshot=2026-11-24/station=USGS-01646500/year=2022/
    raw.json.gz + raw.meta.json
bronze/usgs/streamflow/snapshot=2026-11-24/normalized/region=02/year=2022/USGS-01646500.parquet
bronze/usgs/streamflow/snapshot=2026-11-24/reports/quality.json
bronze/usgs/_manifests/snapshot=2026-11-24/manifest.json
```

### 5.2 `climate-silver` (chuẩn hoá)

**NLDAS — thêm tầng GIỜ (mới, bắt buộc cho dashboard):**

```
silver/nldas/hourly/product=fora/date=2022-05-02/hour=09/data.parquet
silver/nldas/hourly/product=noah/date=2022-05-02/hour=09/data.parquet
```

- Mỗi file = 1 giờ × 3259 ô, cột: `grid_id, lon, lat, slot, apcp, pevap` (FORA) hoặc
  `evp, pevpr, soilm, ssrun, tsoil, lai, snod, snom, snowc, weasd` (NOAH) + `*_coverage`.
- Sinh trực tiếp từ `read_hour` (block 4×4 → 0.5°) — **không** chia 168.
- (Tuỳ chọn nén theo ngày: `silver/nldas/hourly/product=noah/date=YYYY-MM-DD/data.parquet`
  gồm 24 giờ, cột thêm `hour`; cân nhắc 1 file/ngày thay vì 1 file/giờ.)

**NLDAS — weekly khoa học (giữ):**

```
silver/nldas/weekly/product=fora|noah/year=2022/data.parquet   (+ schema_metadata.json, manifest_*.json)
```

**USDM**:

```
silver/usdm/polygons/week_date=2022-06-28/data.parquet
silver/usdm/grid/week_date=2022-06-28/data.parquet     (bảng ô: grid_id,lon,lat,level) — suy từ raster
```

**NOAA**:

```
silver/noaa/daily/year=2019/data.parquet ... year=2022/data.parquet   (date,ao,nao,pna)
silver/noaa/enso/year=2019/data.parquet ...                           (source_week_date,nino34_sst,nino34_ssta)
```

**USGS**:

```
silver/usgs/station_daily/region=02/year=2022/*.parquet
silver/usgs/station_weekly/year=2022/SITE.parquet
silver/usgs/stations.parquet
silver/usgs/baseline_coverage.parquet
```

### 5.3 `climate-gold` (ML-ready, policy khoa học)

```
gold/nldas/weekly/product=fora|noah/year=2022/data.parquet   (R25 drop → 3258 ô/tuần)
gold/usdm/grid/usdmfinal/year=2022/data.parquet              (time/grid/lon/lat/drought; 22→26 tuần)
gold/usdm/grid/A.parquet                                      (adjacency 3259×3259 → dạng long: src,dst)
gold/usgs/grid_weekly/year=2022/YYYYMMDD.parquet             (+ filled)
gold/noaa/climate_weekly/year=2022/data.parquet             (week_date + 7 chỉ số)
```

- Gold NLDAS weekly **giữ nguyên** vì là sản phẩm khoa học (weekly), không đổi để phục vụ dashboard.
- USDM `usdmfinal.csv` chuyển sang Parquet partition `year=` (giữ cột gốc) để serving đọc nhanh.

### 5.4 `climate-serving` (mới — tối ưu cho `/api/*`)

Đây là tầng **precompute** để backend trả lời O(1)/small-scan cho dashboard. Không thay thế
Silver/Gold khoa học.

```
serving/catalog/<catalog_version>/catalog.json
serving/grid/reference.parquet                       # cell_id,lon,lat,region,dir,state,corn
serving/grid/adjacency.parquet                       # cell_id, neighbor_id (từ A.csv)

serving/feeds/<feed_id>/slots/year=YYYY/data.parquet        # 1 dòng / slot (batch summary)
serving/feeds/<feed_id>/features/year=YYYY/data.parquet     # long: slot×feature (mean/mu/sd...)
serving/feeds/<feed_id>/zones/year=YYYY/data.parquet        # long: slot×feature×zone (v,mu,sd)

serving/nldas/hourly/date=YYYY-MM-DD/hour=HH/cells.parquet  # spatial cells (12 biến + coverage)
serving/usdm/history/year=YYYY/data.parquet                 # week_date×cell → level (order canonical)
serving/usdm/cells.parquet                                  # prevLevel cache theo tuần (tuỳ chọn)
serving/usgs/stations/date=YYYY-MM-DD/data.parquet          # gages: today/missing30/region
serving/outlook/region=<id>/data.parquet                    # hist/usdm/fc precompute (tuỳ chọn)
```

- `serving/feeds/*` đủ để trả `/api/batches` và `/api/status`.
- `serving/nldas/hourly/.../cells.parquet` + `serving/usdm/history` + `serving/grid` đủ để trả
  `/api/spatial` và `/api/usdm/history`.
- `alerts`, `stream`, `status.now` live → **control DB / event bus**, không lưu bucket.

---

## 6. Schema các bảng serving

### 6.1 `serving/catalog/<v>/catalog.json`
Mirror `App.DATASETS`, `App.REGIONS`, `App.LEVELS`, `App.ZONES` (thêm `what/why` nếu muốn tập trung).
Có `catalog_version` + `sha256`.

### 6.2 `serving/grid/reference.parquet`
| cột | kiểu | ghi chú |
|---|---|---|
| `cell_id` | string | `grid` (vd `C6`) |
| `lon`,`lat` | float | tâm ô 0.5° |
| `region` | string | 9 mã NOAA (gán sẵn) |
| `dir` | string | N/S/E/W/C theo `App.dirOf` |
| `state` | string\|null | bang chứa tâm ô |
| `corn` | bool | vùng ngô proxy (12 bang) |

### 6.3 `serving/feeds/<feed>/slots/year=YYYY/data.parquet` (batch summary)
| cột | kiểu |
|---|---|
| `batch_id` | string (`B<seq>`) |
| `feed_id`,`dataset_id` | string |
| `slot` | int (epoch ms, đầu giờ/ngày/tuần) |
| `started_at`,`arrived_at` | int (ms) |
| `latency_min` | float |
| `rows`,`expected_rows` | int |
| `region_rows` | string (JSON `{region:[got,exp]}`) |
| `columns` | string (JSON list) |
| `checksum` | string (sha256) |
| `duplicate` | bool |
| `status` | string (`complete|missing|late`) |
| `usdm_week` | string\|null (tuần USDM áp dụng) |

### 6.4 `serving/feeds/<feed>/features/year=YYYY/data.parquet` (long)
| cột | kiểu |
|---|---|
| `slot` | int |
| `feature_id` | string |
| `mean`,`mu`,`sd` | float\|null (mu/sd climatology baseline) |
| `null_rate` | float |
| `z` | float\|null |
| `vmin`,`vmax` | float\|null |
| `hot_cells` | string\|null (JSON `[{id,lon,lat,region,state,v}]`) |

### 6.5 `serving/feeds/<feed>/zones/year=YYYY/data.parquet` (long)
| cột | kiểu |
|---|---|
| `slot` | int |
| `feature_id` | string |
| `zone_id` | string (`dir:W`,`rg:SW`,`lv:3`,`all`) |
| `value`,`expected`,`sd` | float\|null |

### 6.6 `serving/nldas/hourly/date=/hour=/cells.parquet` (spatial)
| cột | kiểu |
|---|---|
| `slot` | int |
| `cell_id`,`lon`,`lat`,`region`,`dir`,`state` | như grid |
| `corn` | bool |
| `usdm_level`,`prev_usdm_level` | int (0..5, join tuần USDM hiện hành) |
| `soil_z` | float (z của soilm theo baseline) |
| `nldas_coverage` | float (min coverage 12 biến) |
| `apcp,evp,pevap,pevpr,soilm,ssrun,tsoil,lai,snod,snom,snowc,weasd` | float |
| `valid_mask_*` | bool (tuỳ chọn) |

### 6.7 `serving/usdm/history/year=YYYY/data.parquet`
`week_date (date), cell_id (string), level (int 0..5), order (int)` — `order` theo thứ tự canonical
của `cells[]` để `levels:number[]` khớp index.

### 6.8 `serving/usgs/stations/date=YYYY-MM-DD/data.parquet`
`station_id, lon, lat, region, today(ok|na|offline), missing30, days, p7, p14, p28`.

### 6.9 `serving/outlook/region=<id>/data.parquet` (tuỳ chọn)
`slot, hist_json, usdm_json, fc_json, method` — dẫn xuất từ NLDAS/USDM serving; nếu không precompute
thì backend tính on-the-fly (đã có sẵn dữ liệu cell).

---

## 7. Ánh xạ endpoint → nguồn trong bucket

| Endpoint | Bank đọc |
|---|---|
| `/api/catalog` | `serving/catalog/<v>/catalog.json` |
| `/api/batches` | `serving/feeds/<feed>/slots|features|zones/year=YYYY/data.parquet` (join theo `slot`) |
| `/api/status` | `serving/feeds/*/slots` (latest + cadence) + control DB |
| `/api/spatial` | `serving/nldas/hourly/date=/hour=/cells.parquet` + `serving/usdm/history` + `serving/grid` |
| `/api/usdm/history` | `serving/usdm/history/year=YYYY/data.parquet` |
| `/api/regions/{id}/outlook` | `serving/outlook/...` hoặc tính từ NLDAS/USDM serving |
| `/api/alerts` (GET/POST) | control DB (`alerts`) — không đọc bucket |
| `/api/stream` | event bus (SSE) — không đọc bucket |

---

## 8. Pipeline build tương ứng script thực tế

| Nguồn | Bronze (crawl) | Silver | Gold | Serving |
|---|---|---|---|---|
| NLDAS | `qtri-.../src/crawl-data/` + `src/bronze/scripts/create_bronze_{fora,noah}.py` | `create_silver_{fora,noah}.py` (weekly) **+ mới: hourly** | `create_gold_{fora,noah}.py` (weekly) | build từ `silver/nldas/hourly` + weekly |
| USDM | `bronze/scripts/` crawl zip | `usdm_bronze_to_silver.py` (polygons) | `RasterizeUSDM_2020_2022.R` → `usdmfinal.csv`, `A.csv` | `usdmfinal.csv` → `serving/usdm/history` |
| NOAA | `crawl_noaa_cpc.py` | `noaa_bronze_to_silver.py` | `noaa_silver_to_gold.py` | `climate_weekly.parquet` → `serving/feeds/noaa_enso` |
| USGS | `usgs_pipeline crawl` (`run_crawl.sh`) | silver `medallion.py`/`preprocess.py` | `grid_weekly` + `fill_gold.py` | `grid_weekly`/stations → `serving/feeds/usgs_daily`, `serving/usgs/stations` |

Bước serving (mới, chạy sau khi Gold/serving-source có):

```
# NLDAS hourly serving (minh hoạ; chưa tồn tại — phải viết)
build_hourly_cells   bronze/nldas/hourly/**  -> silver/nldas/hourly/**       (read_hour block 4x4)
build_nldas_serving  silver/nldas/hourly/**  -> serving/nldas/hourly/**, serving/feeds/nldas_hourly/**
build_usdm_serving   gold/usdm/grid/**       -> serving/usdm/history/**, serving/feeds/usdm_weekly/**
build_usgs_serving   gold/usgs/grid_weekly/**-> serving/feeds/usgs_daily/**, serving/usgs/stations/**
build_noaa_serving   gold/noaa/**            -> serving/feeds/noaa_tele|noaa_enso/**
build_catalog_grid   references/**           -> serving/catalog/**, serving/grid/**
```

- Tái dùng logic Server: `datasets/nldas/silver.py:read_hour` cho hourly cells; `spec.VARIABLES`
  cho map biến; `references.load_references_grid` cho grid.
- Climatology `mu/sd`: baseline phải khai báo rõ; xem mục 11.2.

---

## 9. Manifest / lineage / versioning

Mỗi snapshot/artifact có manifest:

```json
{
  "manifest_version": 2,
  "layer": "bronze|silver|gold|serving",
  "source": "nldas",
  "dataset": "hourly",
  "snapshot": "2022-06-30",
  "created_at": "2026-12-01T00:00:00Z",
  "source_manifest_ids": ["<sha256>"],
  "files": [{"path": "product=fora/date=2022-05-02/hour=09/...nc",
             "sha256": "...", "bytes": 344000, "source_url": "..."}],
  "rows": 84708,
  "schema": [{"name": "grid_id", "type": "string", "nullable": false}],
  "checksum": "<sha256 của manifest>"
}
```

- Immutability: PUT `IfNoneMatch=*`; bucket versioning bật; revision mới → object mới trong
  `_versions/<sha256>/`, path chính chỉ trỏ bản current (hoặc tuyệt đối không ghi đè cứng).
- Lineage: `serving/*` manifest ghi `source_manifest_ids` trỏ Bronze/Silver/Gold tương ứng.

---

## 10. Thay đổi phía Server (khi triển khai)

1. **`s3/keys.py`**: thay `object_key` content-addressed bằng key grammar mục 4. Vì reset sạch,
   **không cần** giữ `object_key` cũ hay thêm nhánh legacy — thay trực tiếp. `dataset_key`
   vẫn giữ cho logical identity/registry.
2. **`scripts/ops/minio-init.sh`**: thêm bucket `S3_BUCKET_SERVING=climate-serving`; policy ingestion
   PutObject mở đúng prefix `source=<src>|bronze/...`; policy medallion đọc Bronze + ghi Silver/Gold/
   Serving.
3. **`config.py`**: thêm `S3_BUCKET_SERVING`, các prefix serving; giữ `S3_BUCKET_*` hiện có.
4. **Registry (`entity/registry.py`)**: thêm cột phục vụ tra cứu batch: `product`, `observation_time`
   (int ms, giờ/ngày của slot), `slot`, `rows`, `expected_rows`, `region_rows_json`; index
   `(source, product, observation_time)` và `(feed_id, slot)`. Đây là schema change nhưng **không
   cần migration**: registry cũ bị xóa cùng volume và tạo lại từ đầu.
5. **Module mới `modules/monitor/`**: cung cấp `/api/catalog|batches|status|spatial|usdm/history|
   regions/{id}/outlook|alerts|stream` đọc từ `climate-serving` + control DB. `app.py` mount router
   này (giữ Portal ở `/api/portal/v1`, ingestion ở `/upload`).
6. **Alert engine**: 14 luật (`README.md:160-179`) chạy trên batch slot vừa ghi; lưu `alerts` (control
   DB) + phát SSE event.
7. **`datasets/nldas`**: thêm `hourly` builder dùng `read_hour`; pipeline weekly giữ nguyên.

Compatibility: đổi object-key layout + registry schema là **breaking**, nhưng theo quyết định
"reset sạch" ở đầu tài liệu thì **không cần migration/backfill hay đường đọc legacy** — xóa volumes,
dựng lại và ingest lại từ nguồn. Chỉ cần cập nhật contract Client/Server cho layout mới. Không đổi
`dataset_key`/`revision`/`sha256` semantics hiện có.

---

## 11. Giới hạn dữ liệu & lưu ý bắt buộc ghi rõ

### 11.1 Phạm vi thời gian
- Dữ liệu thực: **2020-01-01 → 2022-06-28/30**. Lịch tham chiếu tuần **130 Thứ 3** kết thúc
  `2022-06-28`. Dashboard sim `2022-05-02 → 2022-06-28` nằm trong phạm vi → phục vụ được dạng
  "replay" theo giờ trong cửa sổ này.
- "Giờ này/ngày mai" theo thời gian thực (2026+) **không có dữ liệu** trừ khi crawl mở rộng.
  Nếu cần real-time: mở rộng `START/END` crawl (NLDAS/NOAA/USDM/USGS) và cập nhật
  `week_dates.csv` + `grid_reference.parquet` + `reference_manifest.json` (regenerate, có kiểm hash).

### 11.2 Climatology cho `mu/sd`
- Dashboard ghi "chỉ tính từ năm huấn luyện ≤ 2014", nhưng bộ dữ liệu hiện tại chỉ 2020–2022.
- Hai lựa chọn, phải chốt và ghi vào `catalog`/manifest:
  a) Mở rộng crawl NLDAS về 2000–2014 để tính baseline đúng EDA; hoặc
  b) Dùng baseline 2020–2022 (hoặc năm train do nhóm chốt) và **trả cờ** `baseline_window` để UI
     không hiểu nhầm là ≤2014.
- Chống rò rỉ: với mỗi slot, `mu/sd` chỉ tính từ năm **trước** cửa sổ đánh giá (train-end cấu hình).

### 11.3 Quy ước khoa học phải giữ
- `apcp` trong dataset Hepler là **tổng 16 điểm ảnh** (÷16 ≈ mm/tuần) — không phải mm. Hourly serving
  dùng giá trị giờ (block sum) và **ghi rõ đơn vị** trong catalog/schema.
- `evp/pevap/pevpr` có giá trị âm; `evp/pevap` là trung bình theo giờ, không phải tổng tuần.
- Gold NLDAS **bỏ R25** (3258 ô); Silver giữ 3259; serving/spatial phải khớp **một** grid canonical
  (khuyến nghị 3259 ô của `grid_reference.parquet`, xử lý R25 hiển thị như ô không hạn).
- USDM nhãn `0,D0..D4` map `0..5`; tuần hiệu lực là **Thứ 3**, công bố **Thứ 5**.
- USGS NA có cấu trúc ~33.4% — không thay bằng 0; hiển thị NA/offline đúng.

### 11.4 Quy mô serving hourly
- ~21.9k slot × 3259 ô × 12 biến ≈ **71M dòng** nếu full 2020–2022. Parquet + ZSTD partition theo
  `date/hour` chấp nhận được (vài GB). Nếu giới hạn tài nguyên: chỉ materialize cửa sổ demo
  (`2022-05-02 → 2022-06-28`, ~1.4k slot) và build phần còn lại theo nhu cầu.

---

## 12. Phụ lục — ví dụ key & truy vấn

### 12.1 Ví dụ object key
```
# NLDAS raw giờ
climate-bronze/nldas/hourly/product=noah/date=2022-05-02/hour=09/nldas_noah0125_h.a20220502.0900.020_processed.nc
# NLDAS silver giờ
climate-silver/nldas/hourly/product=fora/date=2022-05-02/hour=09/data.parquet
# Serving spatial
climate-serving/nldas/hourly/date=2022-05-02/hour=09/cells.parquet
# Batch summary
climate-serving/feeds/nldas_hourly/slots/year=2022/data.parquet
# USDM history
climate-serving/usdm/history/year=2022/data.parquet
# NOAA weekly serving
climate-serving/feeds/noaa_enso/slots/year=2022/data.parquet
# USGS daily serving
climate-serving/feeds/usgs_daily/slots/year=2022/data.parquet
```

### 12.2 Truy vấn mẫu (DuckDB/pyarrow, minh hoạ)
```sql
-- Batch của NLDAS trong 2022-05-02
SELECT * FROM 'climate-serving/feeds/nldas_hourly/slots/year=2022/data.parquet'
WHERE slot BETWEEN 1651449600000 AND 1651536000000;

-- Feature/zone cho 1 slot
SELECT f.feature_id, f.mean, f.mu, f.sd, z.zone_id, z.value
FROM 'climate-serving/feeds/nldas_hourly/features/year=2022/data.parquet' f
LEFT JOIN 'climate-serving/feeds/nldas_hourly/zones/year=2022/data.parquet' z
  USING (slot, feature_id)
WHERE f.slot = 1651510800000;

-- Spatial cells cho 9h 2022-05-02
SELECT cell_id, lon, lat, region, soilm, usdm_level, nldas_coverage
FROM 'climate-serving/nldas/hourly/date=2022-05-02/hour=09/cells.parquet';
```

### 12.3 "9h ngày X" trả lời thế nào
- **NLDAS**: prefix `climate-serving/nldas/hourly/date=X/hour=09/cells.parquet` (đã materialize) —
  1 lần đọc, không đọc `.nc`.
- **Batches**: lọc `serving/feeds/nldas_hourly/slots/year=<Y>` theo `slot` (epoch ms).
- **Fallback** (nếu chưa materialize giờ đó): đọc Bronze đúng prefix `product=/date=/hour=` →
  `read_hour` (chậm, chỉ dùng khi cần) → ghi lại serving.

---

## 13. Việc cần làm (checklist khi triển khai)

> **Trạng thái (2026-12-01, lần 3):** toàn bộ hạng mục **code** của layout v2 đã hoàn tất và có
> test (`tests/serving`, `tests/monitor`, `tests/common`). Việc còn lại là **môi trường**: reset
> volume dev + crawl/ingest lại nguồn rồi chạy `build_serving.py`. Hướng dẫn: `docs/BUCKET_LAYOUT_V2.md`.

- [x] Grammar key v2 (`s3/grammar.py`) — time-partitioned + product-aware + manifest key.
- [x] Thêm bucket `climate-serving` + policy `minio-init.sh` + config (`S3_BUCKET_SERVING`).
- [x] Viết `build_hourly_silver` (Bronze `.nc` → Silver hourly) tái dùng `read_hour`
      (`datasets/nldas/hourly.py`) + CLI `hourly-silver`.
- [x] Viết build serving: catalog (mirror `config.js`), grid(+adjacency), feeds(slots/features/zones),
      usdm history, nldas hourly cells, publish, manifest (`src/climate_platform/serving/`).
- [x] Module `modules/monitor/` + router `/api/*` + SSE + alert ledger
      (`metadata/monitor.sqlite3`).
- [x] Thêm registry cột `product/observation_time/slot/rows/...` (additive, nullable; không đổi
      `user_version`); điền `product/observation_time/slot` ở ingest (`common/batch_fields.py`).
- [x] Chốt baseline `mu/sd`: in-window leak-safe + cờ `baseline_window` trong catalog (mục 11.2).
- [x] Chốt grid canonical serving (3259 ô; grid builder nhận US-states GeoJSON để gán state/region/
      corn; R25 hiển thị 0-hạn) — mục 11.3.
- [x] Nối `build_feed_tables` vào CLI (`feeds`, `all`) sinh `serving/feeds/*` từ observations thật
      (`serving/observations.py` cho NLDAS/USDM/USGS/NOAA).
- [x] Alert engine 14 luật chạy trên batch slot + SSE (`modules/monitor/rules.py`, CLI `alerts`).
- [x] Region/state polygons chuẩn dashboard qua `--states-geojson` (fallback nearest-centroid).
- [ ] **Reset sạch** (môi trường): xóa docker volumes rồi `docker compose up` dựng lại; ingest/build
      lại từ đầu (không migration/backfill) — xem `docs/BUCKET_LAYOUT_V2.md` mục 4.
- [ ] Crawl/ingest lại toàn bộ nguồn và build lại Bronze → Silver → Gold → Serving từ đầu (môi trường).
- [x] Cập nhật contract Client/Server (`docs/API_CONTRACT.md` block `/api/*`), test `pytest -q`,
      smoke HTTP, và endpoint dashboard qua `index.html?api=http://localhost:8000`.

**Khác biệt có chủ đích:** raw upload `/upload` vẫn dùng `s3.keys.object_key` (`dataset=<sha256>`)
để giữ contract ingestion/Client; grammar v2 áp dụng cho artifact Silver/Gold/Serving và key Bronze
do medallion/serving builder sinh (xem `docs/BUCKET_LAYOUT_V2.md` mục 2).

---

## 14. Bổ sung sau khi đọc code Server (khảo sát 2026-12-01)

> Mục này trả lời trực tiếp hai câu hỏi: **(a)** có phải sửa API upload để khớp tình trạng mới
> không; **(b)** ngoài nội dung mục 10/13 còn phải sửa những gì trong code Server. Nó được viết
> sau khi đọc `src/climate_platform/**`, `scripts/**`, `tests/**` ở working tree hiện tại.
>
> **Lưu ý quan trọng:** working tree lúc khảo sát **đã có sẵn một phần lớn thiết kế** (nhiều file
> mới chưa track/staged). Vì vậy "còn phải sửa gì" phải đọc theo hai lớp: (1) phần thiết kế đã
> có code nhưng **chưa nối vào pipeline/chưa khớp tài liệu**, (2) phần **thực sự chưa có**. Mục
> 14.1 liệt kê hiện trạng; 14.2–14.8 liệt kê phần còn thiếu/không khớp.

### 14.0 Trả lời ngắn: API upload có cần sửa không?

- **Để hợp đồng dashboard `/api/*` chạy được: KHÔNG bắt buộc sửa `POST /upload`.**
  Dashboard chỉ đọc tầng `climate-serving`; serving được build từ Silver/Gold cục bộ; còn medallion
  đọc Bronze qua `s3_object_key` (là một chuỗi key bất kỳ, **không phụ thuộc layout**). Xem
  `modules/processing/auto_publish.py:201-206` (download theo `record.s3_object_key`).
- **`POST /upload` CHỈ cần sửa** nếu muốn một trong hai điều:
  1. Giữ đúng "Bronze đọc được theo `(source, product, time)`" của mục 5.1/12.3 (một `LIST` trả về
     "9h ngày X"); hoặc
  2. Đổ `product`/`observation_time`/`slot` vào registry **ngay lúc ingest** thay vì suy ra ở tầng
     serving.
- **Khuyến nghị (ít rủi ro nhất, không breaking Client):** **giữ nguyên HTTP contract**
  (`file`/`source`/`source_date`/`dataset_key`); **suy ra** `product`, `observation_time`, `slot`
  phía Server từ `source` + `filename`/`source_date`; giữ Bronze content-addressed cho
  dedup/identity. Bronze "đọc được theo giờ" (nếu vẫn cần) làm ở **một bước re-layout của worker**,
  không nhét vào đường upload đồng bộ.
- Chỉ chọn "sửa upload sang layout đọc được" nếu chấp nhận **breaking contract** + đổi S3 policy
  (xem 14.2/14.3). Với quyết định "reset sạch" ở đầu tài liệu thì breaking là chấp nhận được,
  nhưng Client (`../climate-collector`) **vẫn phải gửi thêm field** hoặc Server phải parse tên file.

### 14.1 Hiện trạng code đã có (đối chiếu mục 10)

| Hạng mục thiết kế | Trạng thái code | Bằng chứng |
|---|---|---|
| Grammar key đọc được | **Đã viết nhưng là dead code** (không nơi nào gọi) | `src/climate_platform/s3/grammar.py:56` `bronze_key`, `:108` `silver_nldas_hourly_key`, `:120` `serving_nldas_hourly_key`; `rg` chỉ thấy trong chính file này |
| Bucket `climate-serving` + config | **Đã có** | `config.py:97` `S3_BUCKET_SERVING`, `:225-227` `serving_path`, `:268` tạo thư mục; `scripts/ops/minio-init.sh:26,38-42` tạo + versioning; `compose.yaml:12,53,114,230` |
| Registry cột batch | **Đã thêm schema + index, nhưng KHÔNG ai ghi** | `entity/registry.py:44-49,73-74`; `repositories/catalog_repository.py:65-88` (ALTER additive); không có code nào set `product/observation_time/slot/rows/expected_rows/region_rows_json` (đã `rg`, ngoài entity/repository) |
| `modules/monitor/*` + mount `/api/*` | **Đã có** (đọc serving cục bộ + alerts) | `app.py:89-92`; `modules/monitor/controller.py`; `modules/monitor/service.py` |
| Serving builders (catalog/grid/usdm/nldas-hourly) | **Đã có package + script rời** | `serving/{catalog,grid,usdm,nldas_hourly,feeds,publish,paths,parquet_io,manifest}.py`; `scripts/process_data/serving/build_serving.py` |
| NLDAS Silver hourly builder | **Đã viết nhưng chưa nối** | `datasets/nldas/hourly.py:32` `build_hourly_silver` (không có CLI/asset nào gọi) |
| Alert ledger (control DB) | **Đã có bảng + CRUD + SSE tick** | `entity/monitor.py`; `modules/monitor/alerts.py`; `controller.py:61-105` |
| `Middleware` chặn auth | **`/api/*` KHÔNG bị chặn** (chỉ `/upload`,`/uploads`) | `common/middleware.py:24` `PROTECTED_PATHS` |

> Hệ quả: nhiều mục mục 10 ("thêm X") **không còn là việc viết mới**; việc còn lại chủ yếu là
> **nối dây + khớp layout + điền dữ liệu**, liệt kê ở 14.2–14.8.

### 14.2 Nếu chọn sửa upload sang layout Bronze đọc được — phải sửa gì

Đường upload hiện tại (content-addressed) và nơi cần đổi nếu chuyển sang grammar mục 4:

1. `POST /upload` hiện chỉ có 4 field `file, source, source_date, dataset_key`
   (`modules/ingestion/controller.py:33-52`) — **thiếu `product` và `hour`**. Grammar cần
   `product=fora|noah` và `hour=HH`. Phải làm một trong hai:
   - **Suy ra Server-side** (khuyến nghị, không đổi Client): NLDAS parse
     `nldas_(fora|noah)0125_h.a<YYYYMMDD>.<HHMM>` từ `filename` (mẫu đã có ở
     `datasets/nldas/publish.py:23`); các nguồn khác `product=None`, `observation_time` từ
     `source_date`. Hoặc
   - **Đổi contract**: thêm `product` (optional) và `observation_time`/`hour` (optional) vào
     multipart → phải cập nhật cả Client và `docs/API_CONTRACT.md:16-27`.
2. `s3/keys.py:11` `object_key` (đang là `source=<src>/year=/date=/dataset=<sha256>/revision=/sha256=/raw.ext`)
   → thay bằng `grammar.bronze_key(...)` **hoặc** thêm hàm mới. Nơi gọi duy nhất là
   `modules/catalog/service.py:112`.
3. Giữ nguyên **identity/dedup**: unique constraints `observations_identity_sha256` /
   `observations_identity_revision` và `one_current_revision`
   (`entity/registry.py:54-71`) **không** phụ thuộc layout; `dataset_key` vẫn là logical identity.
   Nếu bỏ `revision=/sha256=` khỏi path thì phải đặt revision/sha vào `_versions/<sha256>/` để
   không ghi đè (mục 9). `s3_object_key` lưu key mới là đủ cho medallion/portal đọc lại.
4. **S3 policy phải đổi theo** (xem 14.3) — đây là chỗ dễ vỡ nhất.
5. Cập nhật `tests` đang giả định key cũ (ví dụ `tests/datasets/test_nldas_publish.py:47` dùng
   `source=nldas/...`) và `docs/API_CONTRACT.md`.

> Kết luận 14.2: sửa upload là **khả thi nhưng lan rộng** (contract + key builder + policy +
> docs + tests). Nếu mục tiêu chỉ là dashboard thì **không nên** sửa; hãy làm bước re-layout ở
> worker (mục 14.2 "cách B"): worker copy `s3_object_key` → `grammar.bronze_key` sau khi verify,
> có manifest; upload giữ nguyên. Cách B tốn thêm dung lượng nhưng cô lập rủi ro.

### 14.3 Xung đột prefix `source=` (grammar) vs `source=<src>/` (toàn hệ thống) — LỖI THỰC TẾ

Đây là điểm **không có trong tài liệu gốc** và sẽ làm hỏng quyền S3 nếu triển khai thẳng grammar:

- `grammar.build_key` tạo key **không** có tiền tố `source=`: `nldas/hourly/product=fora/...`
  (`s3/grammar.py:49-89`, ví dụ `:110-122`).
- Nhưng mọi layout đang chạy dùng `source=<src>/...`:
  - Upload Bronze: `source=<src>/year=...` (`s3/keys.py:24-27`).
  - Silver/Gold medallion: `source=nldas/product=FORA/...` (`datasets/nldas/publish.py:61,73`);
    `source=usdm/week_date=...` (`tests/datasets/test_usdm_publish.py:177-193`);
    `product_path` (`medallion/publisher.py:41-49`).
- Policy hiện tại (`scripts/ops/minio-init.sh`):
  - Ingestion `PutObject` **chỉ** `source=usdm/*`, `source=noaa/*`, `source=usgs/*`, `source=nldas/*`
    (`:46`).
  - Medallion `GetObject` **chỉ** `source=*/*` (`:52`), `PutObject` Bronze chỉ `source=usdm/*` (`:53`).

⇒ Nếu upload/medallion ghi key grammar `<source>/...` (không `source=`), **cả ingestion lẫn
medallion bị AccessDenied**. Phải chọn **một** quy ước và sửa đồng bộ:

- **Cách 1 (khuyến nghị):** đổi grammar thêm tiền tố `source=` (`source=<src>/<dataset>/...`) để
  khớp key cũ + policy; sửa `s3/grammar.py` và các hàm `bronze_key/serving_*`.
- **Cách 2:** giữ grammar không tiền tố, nhưng phải sửa `minio-init.sh` cho cả hai identity
  (`<source>/*` lẫn `source=*/*`) và cập nhật mọi `key_prefix`/`tree_artifacts` cho khớp.

Ngoài ra `serving_feed_key` (`s3/grammar.py:125`) tạo `feeds/<id>/...` **không** có tiền tố
`serving/`; trong khi layout local serving là `serving/feeds/...` và `publish.publish_tree` upload
đường dẫn **tương đối** từ `settings.serving_path` (tức `feeds/...`, không có `serving/`)
(`serving/publish.py:42-48`). Cần chốt: serving key **không** có `serving/` (đúng với bucket
`climate-serving`) — khi đó `grammar.serving_key`/`serving_feed_key` phải bỏ tiền tố `serving`
để không tạo `serving/serving/...`.

### 14.4 Serving layer: đã có code nhưng CHƯA nối vào pipeline

Đây là khoảng trống lớn nhất giữa "đã viết" và "chạy được":

1. **`build_hourly_silver` không được gọi** (`datasets/nldas/hourly.py:32`). Không có CLI/asset
   nào tạo `silver/nldas/hourly/**`, nên `build_serving.py nldas-hourly` đọc Silver rỗng.
   → Cần thêm bước Bronze→Silver hourly (dùng lại `read_hour`) vào script/worker.
2. **`build_feed_tables` không được gọi** (`serving/feeds.py:142`). Không nơi nào sinh
   `serving/feeds/<feed>/{slots,features,zones}` ⇒ `/api/batches` và `/api/status` **luôn rỗng**
   (`modules/monitor/service.py:93-129` chỉ đọc bảng đó).
3. **Thiếu serving cho USGS/NOAA**: `build_serving.py` chỉ có `catalog/grid/usdm/nldas-hourly/
   publish` (`scripts/process_data/serving/build_serving.py:117-121`). Không có
   `build_usgs_serving` / `build_noaa_serving`, cũng không có `serving/usgs/stations` —
   `/api/spatial` gages và `/api/batches` cho `usgs_daily/noaa_tele/noaa_enso/usdm_weekly` rỗng.
4. **`publish_worker`/Dagster không có serving**: store chỉ `bronze/silver/gold`
   (`modules/processing/publish_worker.py:40-44`, `orchestration/definitions.py:41-45`). Serving
   chỉ publish qua script tay `build_serving.py publish` → **không tự chạy theo lịch**.
5. **Handoff serving → API chưa định nghĩa**: `monitor/service.py:21-34` đọc **filesystem cục bộ**
   `settings.serving_path`, còn `publish.publish_tree` đẩy lên **MinIO** (`serving/publish.py:37`).
   Trong Compose, `api` và `dagster-*` cùng mount volume `serving:/storage/data_lake/serving`
   (`compose.yaml:61,139,209`), nhưng builder ghi vào `args.output`/`MEDALLION_PUBLISH_CACHE_ROOT`
   chứ không chắc là `serving_path`. Phải chốt **một** cách: (a) build thẳng vào volume `serving`
   dùng chung, hoặc (b) thêm bước sync `climate-serving` (S3) → `serving_path` cho API, hoặc
   (c) cho `monitor.service` đọc trực tiếp từ S3 có cache.

### 14.5 Monitor API còn thiếu so với hợp đồng

- **Alert engine 14 luật chưa có**: `controller.py:61-105` chỉ có CRUD + SSE lặp `alerts`; không
  có engine chạy khi có batch slot mới, không phát event `batch`. SSE hiện chỉ phát `alert`/`tick`
  (`controller.py:87-105`), thiếu event `batch` như mục 1.
- **`/api/status` không có `running[]` thật**: `service.py:129` hard-code `running: []`; `nextSlot`
  suy từ `latest + cadence` — cần nguồn "đang chạy" thực (worker/queue) nếu UI cần.
- **`/api/spatial`/`/api/regions/{id}/outlook` phụ thuộc USDM history + cells**: nếu 14.4 chưa
  build xong thì trả rỗng/`at=null`. `outlook` hiện tính `soilm` on-the-fly từ cells
  (`service.py:191-209`), chưa đọc `serving/outlook/**` (tuỳ chọn mục 6.9).
- **Bảo mật/giới hạn**: `/api/*` **công khai** (middleware chỉ chặn `/upload`,`/uploads` —
  `common/middleware.py:24`). Với binding loopback (`SERVER_HOST`/compose `127.0.0.1`) thì ổn; nếu
  expose ra ngoài phải thêm rate-limit/auth hoặc đặt sau edge. `batches` mặc định `limit=2000` và
  đọc toàn bộ glob mỗi request (`service.py:93-102`) — cần cache/giới hạn khi dữ liệu lớn.
- **Route collision**: monitor mount `/api` sau Portal `/api/portal/v1` (`app.py:76-92`). Hiện
  không đè vì path đầy đủ khác nhau, nhưng khi thêm route mới phải giữ thứ tự và test
  `/api/portal/v1` vẫn sống.

### 14.6 Registry: cột batch đã thêm nhưng chưa ai ghi

`product/observation_time/slot/rows/expected_rows/region_rows_json`
(`entity/registry.py:44-49`) là **schema-only**; comment nói "populated by the medallion/batch
publishers" nhưng **không có publisher nào làm việc đó** (đã `rg` toàn `src/`). Hai lựa chọn:

- **(a)** Điền ngay lúc ingest (suy ra từ filename/source_date — xem 14.2) để `/api/batches` có thể
  đọc thẳng registry; hoặc
- **(b)** Không dùng registry cho batch; build `serving/feeds/*` từ Silver rồi bỏ các cột này (hoặc
  để trống). Nếu chọn (b), cân nhắc **không** thêm cột để tránh schema "chết".

Lưu ý `initialize()` dùng `ALTER TABLE ... ADD COLUMN` (additive) và `PRAGMA user_version` chỉ nhận
0/1 rồi set 1 (`catalog_repository.py:57-89`). Với quyết định "reset sạch" điều này vô hại, nhưng
nếu giữ DB cũ thì việc thêm cột mới **không** bump version — chấp nhận được vì mỗi lần start đều
kiểm tra `PRAGMA table_info` và thêm cột còn thiếu.

### 14.7 Contract / docs / tests phải cập nhật

- `docs/API_CONTRACT.md`: **chưa có mục `/api/*`** (catalog/batches/status/spatial/usdm/history/
  regions/outlook/alerts/stream) và chưa mô tả serving layout. Nếu đổi key upload (14.2) thì mục
  `POST /upload`/`GET /uploads` (`:16-65`) cũng phải sửa.
- Client `../climate-collector`: chỉ phải sửa nếu **thêm field** upload (14.2 cách "đổi contract").
- `docs/AGENT_MODULES.md`, `docs/MINIO_OPERATIONS.md`, `docs/BRONZE_WORKSPACE_TRANSPORT.md`: thêm
  bucket `climate-serving`, vòng đời build/publish serving, và (nếu có) quy ước re-layout Bronze.
- `serving/catalog.py:6` đang trỏ tới `docs/BUCKET_LAYOUT_V2.md` **không tồn tại** → sửa tham chiếu
  hoặc tạo file (có thể trỏ về chính tài liệu này).
- Tests: cần test cho `serving/*` (grid/cells/usdm/feeds) và `/api/*`; `compose_smoke.py` cần thêm
  `S3_BUCKET_SERVING`; các test giả định key cũ (`tests/datasets/test_nldas_publish.py:47`) phải
  cập nhật **nếu** đổi layout Bronze; `tests/api/test_server.py` cần case upload→serving end-to-end.

### 14.8 Checklist bổ sung (thay/thêm cho mục 13)

- [x] **Chốt quyết định upload**: giữ contract và suy ra `product/observation_time/slot` Server-side
      (`common/batch_fields.py`), không đổi Client.
- [x] **Chốt quy ước prefix**: raw upload giữ `s3.keys.object_key` (`source=...`); grammar v2 chỉ dùng
      cho artifact đọc-mostly và publish serving dùng key tương đối trong bucket `climate-serving`
      (không sinh `serving/serving/...`, không đụng policy `source=`).
- [x] **`minio-init.sh`**: đã tạo `climate-serving` + policy medallion `SERVING/*`; giữ policy `source=`
      cho upload/medallion.
- [x] **Nối `build_hourly_silver`**: CLI `hourly-silver` (Bronze `.nc` → `silver/nldas/hourly/**`).
- [x] **Nối `build_feed_tables`** (Silver/Gold → `serving/feeds/**`) + observation extractors cho
      USGS/NOAA (`serving/observations.py`, CLI `feeds`).
- [ ] **Thêm serving vào `publish_worker`/Dagster** (store `S3_BUCKET_SERVING`) và handoff S3 ↔
      `settings.serving_path`. Hiện publish qua `build_serving.py publish` (identity medallion); cần
      asset Dagster nếu muốn tự chạy theo lịch.
- [x] **Điền cột batch trong registry** (`product/observation_time/slot`) ở ingest.
- [x] **Alert engine 14 luật + SSE** (`rules.py`, `events.py`; alert/tick/alertUpdate; `batch` SSE
      xuyên tiến trình cần broker — UI vẫn polling).
- [x] **Cập nhật `docs/API_CONTRACT.md`** với block `/api/*` + serving layout; `docs/BUCKET_LAYOUT_V2.md`
      đã tồn tại (tham chiếu trong `serving/catalog.py` hợp lệ).
- [x] **Tests/e2e**: serving builders/observations + `/api/*` + rules + registry batch fields;
      `compose_smoke` có `S3_BUCKET_SERVING`.

---

## 15. Rà soát code Server lần 2 (2026-12-01) — bổ sung ngoài mục 14

> Đã đọc lại toàn bộ `src/climate_platform/**`, `scripts/**`, `tests/**`, `Dockerfile*`,
> `requirements*.txt`, `compose.yaml`. **Kết luận: mục 14 vẫn đúng.** Mục 15 chỉ thêm những điểm
> mục 14 **chưa nêu** hoặc **nêu chưa đủ**, đã kiểm chứng bằng đường dẫn: dòng. Lưu ý working tree
> lúc khảo sát: `serving/`, `modules/monitor/`, `s3/grammar.py`, `datasets/nldas/hourly.py`,
> `entity/monitor.py`, `tests/{serving,monitor}/` đang là **file mới untracked** (chưa commit).

### 15.0 Trả lời thẳng câu hỏi upload (nhắc lại, có bổ sung)

- **Vẫn KHÔNG bắt buộc sửa `POST /upload`** để dashboard chạy: `/api/*` chỉ đọc `climate-serving`
  cục bộ (`modules/monitor/service.py:15-22`), không đọc Bronze; medallion đọc Bronze theo
  `record.s3_object_key` bất kỳ (`modules/processing/auto_publish.py:201-206`).
- **Chỉ sửa upload nếu chọn re-layout Bronze đọc được** — và khi đó có thêm ràng buộc policy mà
  mục 14 chưa nêu: xem 15.4. Nếu chỉ cần dashboard: **giữ nguyên upload**, làm re-layout (nếu cần)
  ở worker với policy mở rộng.

### 15.1 BLOCKER runtime: image API KHÔNG có pandas/pyarrow → phần lớn `/api/*` trả 503

Đây là gap nghiêm trọng nhất chưa có trong mục 14:

- `Dockerfile:4-7` chỉ cài `requirements.txt`; `requirements.txt` **không có** `pandas`/`pyarrow`
  (chỉ `requirements-gis.txt` và `pyproject` extra `gis` mới có). `requirements-nldas.txt` chỉ có
  `netCDF4`/`xarray`.
- `serving/parquet_io.py:66-81` ném `RuntimeError` khi thiếu `pyarrow`/`pandas`;
  `modules/monitor/controller.py:22-26` đổi `RuntimeError` → HTTP `503`.
- ⇒ Trong bản Docker thực tế, chỉ `/api/catalog` (JSON) và `/api/alerts` (SQLite) sống; còn
  `/api/batches`, `/api/status`, `/api/spatial`, `/api/usdm/history`, `/api/regions/{id}/outlook`
  đều **503** vì phụ thuộc Parquet. Test local PASS có thể che lỗi này nếu dev env tình cờ có
  pandas (`tests/monitor/test_monitor.py` chỉ test nhánh rỗng/JSON).
- **Cách sửa (chốt khi triển khai):** thêm `pandas` + `pyarrow` (pin trùng `requirements-gis.txt`
  hoặc tạo `requirements-serving.txt`) vào image API; **hoặc** để endpoint đọc qua một service
  worker đã có stack và API chỉ trả JSON đã sync. Không được coi "503 là chấp nhận" cho dashboard.

### 15.2 Serving build chưa nối — các điểm cụ thể hơn mục 14.4

1. **Không có subcommand `feeds`, và `all` cũng không gọi `build_feed_tables`.**
   `build_serving.py:120-122` chỉ có `catalog/grid/usdm/nldas-hourly/publish/all`;
   `cmd_all` (`:104-113`) không hề gọi `feeds.build_feed_tables` ⇒ `serving/feeds/**` **không bao
   giờ được sinh**, nên `/api/batches` và `/api/status` luôn rỗng (khớp 14.4 #2, nay chỉ rõ cả CLI
   cũng thiếu).
2. **`build_hourly_silver` không có caller** trong `src/` lẫn `scripts/` (chỉ định nghĩa ở
   `datasets/nldas/hourly.py:32`; `rg` chỉ thấy chính nó) ⇒ `silver/nldas/hourly/**` rỗng ⇒
   `build_serving.py nldas-hourly` là no-op.
3. **Lệch đường dẫn Silver** giữa medallion và builder serving (mục 14.4 #5 nói handoff chung,
   đây là chi tiết): builder mặc định đọc `settings.silver_path / "nldas"`
   (`build_serving.py:130`) = `$BASE_DIR/data_lake/silver/nldas` (`config.py:217-218`), nhưng
   medallion ghi Silver vào `MEDALLION_PUBLISH_CACHE_ROOT/<source>/silver` (=
   `/worker-cache/nldas/silver`; `publish_worker.py:35-39`, `datasets/nldas/publish.py:90-92`) rồi
   **upload lên S3**, không ghi vào `data_lake/silver`. Không có bước sync S3 Silver → local cho
   builder. Phải chốt: build serving trong cùng worker từ cache, **hoặc** sync S3→local, **hoặc**
   cho builder đọc thẳng S3.
4. **`build_hourly_serving` và `build_feed_tables` không ghi manifest.** `cmd_nldas_hourly`
   (`build_serving.py:81-94`) và `build_feed_tables` (`serving/feeds.py:142-197`) chỉ ghi Parquet;
   chỉ `cmd_grid`/`cmd_usdm` mới `write_manifest`. Vi phạm mục 9 ("mọi artifact có manifest") và
   làm mất lineage cho serving cells/feeds.
5. **USDM history không nhận `cell_order` canonical.** `cmd_usdm` gọi
   `build_usdm_history(args.usdmfinal, root)` không truyền `cell_order` (`build_serving.py:65-78`);
   `serving/usdm.py:48-55` mặc định `order` = `sorted(cell_id)` chứ không phải thứ tự `cells[]`
   của dashboard. Cần truyền thứ tự từ `serving/grid/reference.parquet` để `levels[]` khớp index
   `cells[]` (mục 6.7).

### 15.3 Serving publish cần đúng identity medallion (không phải identity API)

- `publish_tree` tạo `LayerStore(...)` mặc định (`serving/publish.py:37`) → `medallion_client()`
  (`s3/layers.py:36`), mà `medallion_client()` **bắt buộc** `MEDALLION_S3_ACCESS_KEY/SECRET_KEY`
  (`s3/client.py:40-46`, ném `RuntimeError` nếu thiếu).
- Container `api` **không** có hai biến medallion (chỉ có `S3_ACCESS_KEY`/`S3_SECRET_KEY` là
  identity ingestion — `compose.yaml:33-58`), nên `build_serving.py publish` chạy trong `api` sẽ
  lỗi. Phải chạy publish ở `dagster-*`/worker (có `MEDALLION_S3_*`, `compose.yaml:15-16`), hoặc
  cấp đúng identity cho nơi publish. Mục 14.4 #5 nói handoff volume nhưng chưa nói identity.

### 15.4 Nếu re-layout Bronze: policy phải mở cho **cả hai** identity

Bổ sung cho mục 14.2/14.3. "Cách B" (worker copy `s3_object_key` → `grammar.bronze_key`) hiện
**không ghi được** vì:

- Medallion identity chỉ được `PutObject` Bronze `source=usdm/*` (`scripts/ops/minio-init.sh:53`).
- Ingestion identity chỉ được `PutObject` `source=usdm|noaa|usgs|nldas/*` (`minio-init.sh:46`).
- Còn `grammar.bronze_key` sinh key **không** có tiền tố `source=` (`s3/grammar.py:69-100`).

⇒ Dù chọn identity nào, key dạng `nldas/hourly/...` đều `AccessDenied`. Trước khi dùng re-layout
phải: (a) thêm tiền tố `source=` vào grammar (Cách 1, khuyến nghị) — khi đó medallion vẫn thiếu
quyền `source=nldas|noaa|usgs/*` nên phải mở policy medallion; **hoặc** (b) mở policy cả hai
identity cho `<source>/*` và `source=*/*`.

### 15.5 `/api/*` còn sai/thiếu logic ngoài mục 14.5

- **`outlook.hist` chỉ có tối đa 1 phần tử.** `service.outlook` (`modules/monitor/service.py:190-200`)
  dùng `_latest_cells` (đọc **một** `cells.parquet`), nên `slots` chỉ có 1 giá trị và `hist` không
  phải chuỗi thời gian. Nếu UI cần 24h history phải đọc N file cells gần nhất hoặc dùng
  `serving/outlook/**` (mục 6.9).
- **`status.running` vẫn hard-code `[]`** (`service.py:129`) và mỗi request đọc toàn bộ
  `feeds/*/slots` nhiều năm (`_feed_rows`, `service.py:37-39`) — như `batches`, cần cache/giới hạn
  hoặc thêm bảng "latest slot" nhỏ.
- **Định danh cell/region chưa khớp dashboard.** `serving/grid.py:14-70` gán `region` theo
  centroid gần nhất và `state=None` (placeholder), `cell_id` lấy từ `grid_id` thật; trong khi
  dashboard dùng `cells[]` với `grid` kiểu `C6` + bộ region/dir/state/corn riêng (mục 2.5). Phải
  regenerate grid serving theo ID/mã vùng của dashboard trước khi UI khớp, và giữ **một** canonical
  order cho `cells[]` ↔ `levels[]` (liên quan 15.2 #5).

### 15.6 Registry batch: xác nhận cột vẫn "chết"

`commit_published` (`repositories/catalog_repository.py:151-185`) và `register_local` (`:190+`)
dựng `FileMetadata` **không** set `product/observation_time/slot/rows/expected_rows/region_rows_json`
⇒ các cột này luôn `NULL` (chỉ có trong `ALTER TABLE`/`INDEX` ở `:64-88`). Đúng như mục 14.6;
cần chốt (a) điền ở ingest/serving hoặc (b) bỏ cột + index để tránh schema/index vô dụng.

### 15.7 Docs / tests / env còn thiếu

- `docs/API_CONTRACT.md` **không có** block `/api/*`; `docs/AGENT_MODULES.md` **không có**
  `monitor`/`serving`; không thấy `climate-serving` trong `docs/MINIO_OPERATIONS.md` (grep docs =
  0 match). Không có `.env.example` liệt kê `S3_BUCKET_SERVING`/`ENABLE_MONITOR`.
- Test hiện có: `tests/monitor/test_monitor.py` chỉ test service/alerts (không có test HTTP router,
  không test `/api/spatial` với Parquet thật); `tests/serving/` không test USGS/NOAA/feeds-CLI.
  `compose_smoke.py` chưa có `S3_BUCKET_SERVING` (mục 14.7 đã nêu, xác nhận lại).

### 15.8 Checklist bổ sung (thêm vào mục 13 + 14.8)

- [x] **Thêm `pandas` + `pyarrow` vào image API** (`requirements-serving.txt`, Dockerfile) — nếu không,
      `/api/batches|status|spatial|usdm/history|outlook` trả 503 (15.1).
- [x] **Thêm CLI `feeds`** + gọi `build_feed_tables` cho `nldas_hourly/usdm_weekly/usgs_daily/
      noaa_tele/noaa_enso`; `all` gọi luôn (15.2 #1).
- [x] **Nối `build_hourly_silver`** (CLI `hourly-silver`) và `--silver` cho builder serving (15.2 #2-3);
      nguồn Silver vẫn chọn qua `--silver` (worker cache / synced tree).
- [x] **Ghi manifest** cho `nldas/hourly/**` và `feeds/**` (15.2 #4).
- [x] **Truyền `cell_order`** canonical cho USDM history từ `serving/grid/reference.parquet`; grid/
      region/cell_id map camelCase ở API (15.2 #5, 15.5).
- [x] **Publish serving bằng identity medallion** — documented (chạy `build_serving.py publish` trong
      worker/dagster có `MEDALLION_S3_*`; `LayerStore` fail-closed nếu thiếu) (15.3).
- [x] **Re-layout Bronze:** không chọn (giữ `s3.keys.object_key`); grammar v2 không nằm trên upload
      path nên không cần mở policy `source=` cho grammar (15.4).
- [x] **Sửa `outlook` đọc nhiều giờ** (24 file cells gần nhất) (15.5).
- [x] **Điền cột batch registry** (15.6).
- [x] **Cập nhật docs + `.env.example`** và thêm test HTTP `/api/*` + smoke có `S3_BUCKET_SERVING`
      (15.7).

### 15.9 Kết luận ngắn

- **Upload:** giữ nguyên là lựa chọn ít rủi ro nhất; chỉ sửa nếu thực sự cần Bronze đọc được theo
  `(source, product, time)`, và khi đó phải xử lý policy hai identity (15.4).
- **Thứ tự triển khai thực tế nên là:** (1) bổ sung pandas/pyarrow cho API → (2) nối
  `build_hourly_silver` + `build_feed_tables` + serving cho USGS/NOAA + manifest → (3) chốt nguồn
  Silver & chạy publish bằng identity medallion → (4) alert engine + SSE `batch` → (5) docs/tests.
- Ngoài mục 14, các mục **bắt buộc** để dashboard không rỗng là **15.1, 15.2, 15.3**; phần còn lại
  là đúng đắn khoa học/hợp đồng (15.4–15.7).