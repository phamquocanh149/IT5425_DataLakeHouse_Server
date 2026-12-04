# Hướng dẫn upload dữ liệu qua UI Client (4 nguồn: USDM · NOAA · USGS · NLDAS)

Tài liệu này **chỉ hướng dẫn thao tác trên UI** `../QTDL-Client` (Climate Ingestion Console) để
đưa dữ liệu vào **Bronze**, và giải thích **mỗi folder phải chứa gì** để upload đúng, cũng như
**điều gì xảy ra khi chọn sai folder**. Không dùng script/CLI.

UI upload **từng file** lên server qua `POST /upload`; server/Dagster tự build Silver/Gold nền.
Nguồn chuẩn để biết một folder "đúng" là gì: `src/climate_platform/datasets/<source>/publish.py`
và `../QTDL-Client/src/lib/detect.ts` (nhận diện theo tên file).

---

## 1. Khởi động (Docker)

Hạ tầng Server (MinIO + API + Dagster) chạy bằng Compose, từ root repo Server:

```sh
docker compose up -d --build
docker compose ps
curl -fsS http://127.0.0.1:8000/readyz      # {"status":"ok",...}
```

UI Client (repo Next.js riêng, không có Dockerfile) chạy bằng container `node` — từ thư mục
`QTDL-Client`:

```sh
cd ../QTDL-Client
docker run --rm -it -p 3001:3000 \
  --add-host=host.docker.internal:host-gateway \
  -v "$PWD:/app" -v /app/node_modules -w /app \
  -e SERVER_ORIGIN=http://host.docker.internal:8000 \
  node:22 sh -c "npm install && npm run dev -- -H 0.0.0.0"
```

Mở **http://localhost:3001** (dùng cổng 3001 vì Dagster đã chiếm 3000).

---

## 2. Kết nối UI với server (nút **Settings** góc phải)

| Trường | Giá trị |
|---|---|
| **Server base URL** | Để **trống** → UI gọi cùng origin, Next proxy `/upload`, `/readyz`… về `SERVER_ORIGIN` (tránh CORS). Chỉ điền khi gọi thẳng server. |
| **Collector API key** | `COLLECTOR_API_KEY` trong `.env` server (dạng `key_id.secret`). Chỉ giữ trong RAM, không ghi đĩa. |
| **Fallback source** | Để **None** — file không nhận diện được sẽ bị gắn cờ để bạn tự chọn (khuyến nghị). |
| **Concurrent uploads** | 1–5; số file gửi song song. |

Góc phải header có **ConnectionBadge** hiển thị trạng thái `/readyz`: phải là kết nối OK thì
upload mới thành công. Sai/thiếu key → 401; key collector không có quyền source → 403.

---

## 3. Upload một folder trên UI — từng bước

1. Ở thẻ **Upload datasets**, chọn **Choose folder** (hoặc kéo–thả folder / **Choose files**).
   Folder được đọc **đệ quy**; UI chỉ lấy **tên file**, không gửi cấu trúc thư mục.
2. Bảng **review** liệt kê từng file với giá trị UI tự suy ra từ tên file:
   - cột **Source**, ô **Date**, nhãn sản phẩm (NLDAS `FORA/NOAH` + `HH:00Z`), và **Status pill**.
3. Status pill mỗi dòng:
   - **Ready** — đủ source + ngày hợp lệ, sẽ upload.
   - **Pick source** — tên file không khớp mẫu → chọn tay ở ô Source (hoặc đặt Fallback source).
   - **Set date** — không đọc được ngày → nhập tay ô Date (`YYYY-MM-DD`).
   - **Too large** — file rỗng hoặc > **20 MiB** → bỏ file đó (nút **X**).
4. Sửa các dòng bị gắn cờ, hoặc xoá khỏi danh sách bằng **X**. Chỉ khi **không còn dòng lỗi**
   nút **Upload N files** mới bấm được.
5. Bấm **Upload N files** → hộp **Confirm upload** tóm tắt **N file / M source** và khoảng ngày
   của từng source. Kiểm tra rồi bấm **Confirm upload**.
6. Theo dõi thẻ **Upload queue**: mỗi file có tiến trình và kết quả **VERIFIED** / **DUPLICATE**
   / **Error** (kèm HTTP + nút Retry). Thẻ **StatCards** (Queued / Uploading / Verified / Failed)
   cập nhật trực tiếp.
7. Kiểm tra lại ở bảng **Server inventory** (lọc theo source) để chắc file đã nằm trên server.

> Upload lại **đúng cùng một file** (cùng SHA-256) sẽ trả **DUPLICATE** — không tạo revision mới.
> Mỗi file giữ `source`/`ngày` riêng, nên một folder có thể trộn nhiều ngày/sản phẩm.

---

## 4. Mỗi folder phải chứa gì (theo nguồn)

> Nguyên tắc chung: UI **chỉ nhìn tên file** để đoán `source`/ngày. Vì vậy tên file phải đúng
> mẫu; nội dung/số file tối thiểu thì **publisher** quyết định lúc build Silver/Gold. Dưới đây là
> điều kiện để **build được**, không chỉ để upload "xanh".

### 4.1 USDM — chọn **từng tuần một** folder

Folder đúng (ví dụ `.agents/temp/bronze_data_USDM/shp/USDM_20200107_M/`) phải có bộ shapefile M
cùng một ngày, tối thiểu:

```
USDM_20200107.shp      # bắt buộc
USDM_20200107.shx      # bắt buộc
USDM_20200107.dbf      # bắt buộc
USDM_20200107.prj      # bắt buộc
USDM_20200107.cpg      # nên có
USDM_20200107.sbn / .sbx / .shp.xml   # tuỳ chọn
```

- Mỗi file tự nhận `source=usdm`, `source_date=2020-01-07` → **Ready**.
- Chọn **một tuần** cho mỗi lần để dễ kiểm soát; chọn cả `shp/` (130 tuần, ~1000 file) cũng được
  nhưng nặng.
- `impacts/` (zip `_I`) và `oconus/` (zip `_O`) **không** phải bộ M: bên trong là shapefile tên
  khác (`Drought_Impacts_Callout.*`, `20200107_oconus.*`). Upload vẫn VERIFIED nhưng **pipeline
  không build** (xem mục 5).
- Grid `usdmfinal.csv` **không bắt buộc** (server tự dùng `grid_reference.csv` đóng gói). Nếu
  thêm grid qua UI thì phải chọn `source=usdm` tay (tên không khớp mẫu).

### 4.2 NOAA — folder phải đủ **1 manifest + 4 file nguồn**

```
_manifest.json
norm.daily.ao.cdas.z1000.19500101_current.csv
norm.daily.nao.cdas.z500.19500101_current.csv
norm.daily.pna.cdas.z500.19500101_current.csv
wksst9120.for
```

- 3 file CSV và `.for` tự nhận `source=noaa` (ngày = hôm nay, đặt lại đúng **ngày snapshot** nếu
  cần); `_manifest.json` **không khớp mẫu** → chọn `source=noaa` tay, cùng ngày với các file kia.
- Thiếu bất kỳ mục nào → publisher báo *"no complete NOAA snapshot …"* và **không build**.

### 4.3 NLDAS — các file NetCDF đúng tên

```
nldas_fora0125_h.aYYYYMMDD.HHMM.<...>.nc
nldas_noah0125_h.aYYYYMMDD.HHMM.<...>.nc
```

- UI tự nhận `product` (FORA/NOAH) và giờ từ tên; mỗi file có `source_date` riêng theo `YYYYMMDD`
  → **Ready**. Có thể chọn cả folder nhiều giờ/nhiều ngày.
- File không đúng mẫu `nldas_...` hoặc không phải `.nc` → **Pick source** (đừng đoán bừa).

### 4.4 USGS — chọn **thư mục gốc workspace** (không chọn lẻ file, không nén zip)

USGS không upload file rời: Server cần nguyên workspace để giữ `checkpoint.sqlite`,
`catalog.json`, `raw/`, `normalized/` và `grid_huc_inputs/` khớp nhau. UI hiện đóng gói workspace
thành bundle (part 16 MiB + manifest) và gửi manifest sau cùng.

Cấu trúc thư mục gốc phải có đồng thời:

```
checkpoint.sqlite
catalog.json
grid_huc_inputs/grid.csv
grid_huc_inputs/wbd/WBDHU8.gpkg
raw/...
normalized/region=.../year=.../*.parquet
```

- Bấm **Choose folder** và chọn đúng thư mục gốc chứa `checkpoint.sqlite` + `catalog.json`. Không
  chọn riêng `raw/`, `normalized/`, `grid_huc_inputs/` hay từng file: UI sẽ báo đây là một phần
  workspace và không cho upload.
- Không nén cả workspace thành một file `.zip` để upload qua UI: file zip lớn hơn 20 MiB sẽ bị
  chặn bởi giới hạn mỗi request. Giới hạn 20 MiB áp dụng cho **từng request**, còn bundle USGS
  được chia thành part 16 MiB.
- Workspace lớn (hàng chục nghìn file, trên 1 GiB) nên dùng CLI bundle để có resume và không phụ
  thuộc trình duyệt: xem `docs/USGS_BRONZE_UPLOAD.md`. UI vẫn dùng được nhưng lần đầu phải băm
  toàn bộ workspace nên sẽ mất thời gian; tiến trình được hiển thị trên card USGS.
- Upload lẻ `checkpoint.sqlite`/`catalog.json`/`*.parquet` (không qua bundle) sẽ **flatten** mất
  đường dẫn → publisher báo *"no USGS crawl workspace in Bronze"* và **không build**.

---

## 5. Nhỡ chọn sai folder thì sao?

**Trước khi bấm Confirm** (an toàn — chưa gửi gì):
- Cột **Status** sẽ hiện **Pick source** / **Set date** / **Too large** cho file sai. Nhìn nhãn
  source và ngày ở từng dòng; nếu không đúng nguồn/ngày thì **X** bỏ hoặc sửa tay trước khi upload.
- Hộp **Confirm upload** gom theo source: nếu thấy source/ngày không như mong đợi → **Cancel**.
  Chỉ cần **không bấm Confirm** là Bronze chưa bị ảnh hưởng.

**Nếu đã lỡ upload** (server không kiểm tra nội dung, chỉ kiểm tra tên/quyền/ngày):
- File vẫn lên Bronze và hiện **VERIFIED** — điều này **không** có nghĩa đã build được Silver/Gold.
- Publisher sẽ bỏ qua phần lớn và ghi `reason` rõ ràng, một số ví dụ:
  - USDM: `no USDM M shapefile packages in Bronze` / `missing USDM grid reference usdmfinal.csv`.
  - NOAA: `no complete NOAA snapshot in Bronze (need _manifest.json and 4 files)`.
  - USGS: `no USGS crawl workspace in Bronze (need checkpoint.sqlite + catalog.json)` /
    `missing USGS grid/WBD inputs`.
- Cách phát hiện: theo dõi **Upload queue** (đúng source/ngày) và log build của worker:
  `docker compose logs -f dagster-daemon`.
- Dữ liệu đúng được bảo toàn: Bronze idempotent theo SHA-256 (up lại cùng file = **DUPLICATE**),
  file rác không ghi đè file đúng. Up lại folder đúng sau đó là đủ.

---

## 6. Build Silver/Gold (tự động, không thao tác script)

Sau khi Bronze có file **VERIFIED**, server build nền:

- **Tự động**: schedule Dagster `*/30 * * * *` (job `medallion_publish_all`) đã bật sẵn trong stack.
- **Serving**: schedule `2-59/30 * * * *` (`serving_publish_all`) rebuild feed dashboard.
- **Warehouse**: schedule `4-59/30 * * * *` (`warehouse_publish_all`) ghép 4 Gold thành bảng tuần
  và đẩy snapshot lên bucket `climate-warehouse` khi **cả 4 nguồn đủ tuần**; chưa đủ thì chờ.
- **Chạy ngay**: mở Dagster UI `http://127.0.0.1:3000` → **Jobs** →
  `medallion_publish_usdm|noaa|nldas|usgs` (hoặc `warehouse_publish_all`) → **Launch Run**.
- Xem tiến trình/kết quả: `docker compose logs -f dagster-daemon`.

---

## 7. Giới hạn & lưu ý

- **Tối đa 20 MiB/file**, file rỗng bị chặn ở bước review. Gói lớn phải chia nhỏ/không dùng UI.
- API key chỉ giữ trong RAM trình duyệt; cần nhập lại sau khi tải lại trang.
- Không `docker compose down -v` (mất volume MinIO/registry).
- UI chỉ upload lên Bronze; không có nút "build" — build do Dagster lo.
- Đừng đổi tên file nguồn để "cho dễ": tên chính là thứ UI dùng để suy ra source/ngày.