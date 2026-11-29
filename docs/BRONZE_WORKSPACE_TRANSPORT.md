# Tầng `medallion.transport` — vận chuyển workspace Bronze

Tầng dùng chung để chuyển một workspace Bronze dưới dạng **snapshot có định danh nội dung**
(bundle + manifest + parts) thay vì upload từng file. Trước đây cơ chế này chỉ có riêng cho
USGS; nay nó là tầng `src/climate_platform/medallion/transport/` và mọi dataset dùng lại.

## Thành phần

| Module | Việc |
|---|---|
| `spec.py` | `BundleFormat` (prefix, `allowed`, kích thước part, ngày mặc định) và `WorkspaceSpec` (required/optional/include) |
| `bundle.py` | chia `part-XXXX.bin` (mặc định 16 MB, tối đa 256 part), ghi + validate `manifest.json`, `restore()` |
| `workspace.py` | `export()`: giữ shared lock, chạy gate, snapshot SQLite checkpoint (nếu có), đóng gói |
| `upload.py` | upload resumable: verify SHA-256 từng part, POST `/upload`, marker `.uploaded`, manifest gửi cuối |
| `restore.py` | phía Server: tải manifest + parts, verify, restore vào staging rồi rename nguyên tử |

## Dataset bind vào tầng

Mỗi dataset khai báo một `BundleFormat` + `WorkspaceSpec` trong
`datasets/<source>/workspace.py`, rồi gọi tầng chung:

| Source | Prefix | Nội dung bundle | Publish restore vào |
|---|---|---|---|
| USGS | `usgs/workspace-v1/` | checkpoint.sqlite, catalog, raw/, normalized/, grid/WBD | `bronze/` (snapshot riêng) |
| NOAA | `noaa/workspace-v1/` | `_manifest.json` + các file nguồn của 1 snapshot | `bronze/ingest_date=<date>/` |
| NLDAS | `nldas/workspace-v1/` | toàn bộ `*.nc` theo giờ | `bronze/` |
| USDM | `usdm/workspace-v1/` | `USDM_<date>_M.zip` deterministic + `usdmfinal.csv` | `uploads/` (publisher giải nén) |

Publisher tương ứng (`datasets/<source>/publish.py`) tự nhận diện manifest
(`manifest_records(...)`); nếu có bundle thì gọi `restore_bundle(...)` rồi chạy pipeline trên
Bronze đã restore, ngược lại giữ nguyên đường upload từng file cũ.

## Dùng CLI

```sh
# export một workspace ra bundle (nguồn chọn bằng --source)
python scripts/process_data/upload_workspace.py export \
  --source nldas --bronze /path/to/nldas/bronze --source-date 2021-06-22 \
  --output .agents/temp/nldas-bundle

# upload bundle lên Server (cùng thư mục output để giữ tiến độ resume)
SERVER_API_KEY=<collector-key> \
python scripts/process_data/upload_workspace.py upload \
  --source nldas --output .agents/temp/nldas-bundle --url http://127.0.0.1:8000
```

`--source noaa` chọn snapshot theo `--source-date` (nếu không có thì lấy snapshot complete
mới nhất). `--source usgs` tương đương script cũ
`scripts/process_data/usgs/upload_workspace.py`.

## Khi nào dùng bundle

Chỉ cần bundle khi Bronze là **workspace có state ràng buộc** (USGS: checkpoint/catalog/raw/
normalized phải khớp nhau). Với NOAA/NLDAS/USDM, bundle là tuỳ chọn: đường upload từng file
vẫn là mặc định và vẫn chạy; bundle chỉ thêm tính "snapshot nguyên tử" khi cần.