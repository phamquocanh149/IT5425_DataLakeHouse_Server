# Cây thư mục dữ liệu NOAA, USDM và USGS

Ngày khảo sát: **01/12/2026** (Asia/Saigon).

Thư mục gốc: `D:\Trực quan hóa\DataLake_Warehouse\climate-platform\dataset`.
Tài liệu mô tả cấu trúc đang có trên máy. Các nhánh lặp theo ngày, trạm, vùng
hoặc năm được rút gọn bằng `...`; tên trong `<...>` là phần biến đổi của đường dẫn.
Không liệt kê NLDAS và không khảo sát nội dung bên trong các file ZIP.

## 1. Tổng quan

```text
dataset/
├── bronze_data_NOAA/
├── bronze_data_USDM/
├── bronze_data_USGS/
├── bronze_data_NOAA.zip
├── bronze_data_USDM.zip
└── bronze_data_USGS.zip
```

Các file ZIP nằm cùng cấp với thư mục nguồn. Cây bên dưới được lấy từ các thư mục,
không khẳng định nội dung ZIP trùng với dữ liệu đã giải nén.

## 2. NOAA

Thư mục này chứa trực tiếp **5 file**, không có thư mục con.

```text
bronze_data_NOAA/
├── norm.daily.ao.cdas.z1000.19500101_current.csv
├── norm.daily.nao.cdas.z500.19500101_current.csv
├── norm.daily.pna.cdas.z500.19500101_current.csv
├── usdm_week_dates.csv
└── wksst9120.for
```

Các file được phân biệt theo tên: nhóm `norm.daily.*` gồm AO, NAO và PNA;
`usdm_week_dates.csv` và `wksst9120.for` nằm trực tiếp tại thư mục nguồn.

## 3. USDM

```text
bronze_data_USDM/
├── manifest_download.csv
├── impacts/                             # 130 file ZIP
│   ├── USDM_20200107_I.zip
│   ├── USDM_20200114_I.zip
│   └── ...
├── oconus/                              # 130 file ZIP
│   ├── USDM_20200107_O.zip
│   ├── USDM_20200114_O.zip
│   └── ...
└── shp/                                 # 130 thư mục theo ngày
    ├── USDM_20200107_M/
    │   ├── USDM_20200107.cpg
    │   ├── USDM_20200107.dbf
    │   ├── USDM_20200107.prj
    │   ├── USDM_20200107.sbn
    │   ├── USDM_20200107.sbx
    │   ├── USDM_20200107.shp
    │   ├── USDM_20200107.shp.xml
    │   └── USDM_20200107.shx
    ├── USDM_20200114_M/
    │   └── ...
    ├── ...
    └── USDM_20220628_M/
        └── ...
```

Mẫu đặt tên:

| Nhánh | Mẫu đường dẫn |
| --- | --- |
| impacts | `impacts/USDM_<YYYYMMDD>_I.zip` |
| oconus | `oconus/USDM_<YYYYMMDD>_O.zip` |
| shp | `shp/USDM_<YYYYMMDD>_M/USDM_<YYYYMMDD>.<đuôi file>` |

`YYYYMMDD` biểu diễn ngày trong tên file/thư mục. Nhánh `shp` có các thư mục
từ `USDM_20200107_M` đến `USDM_20220628_M` theo thứ tự tên.
Bộ file của ngày `20200107` được liệt kê đầy đủ làm ví dụ.

## 4. USGS

```text
bronze_data_USGS/
└── bronze/
    ├── README.md
    ├── __init__.py
    ├── scripts/
    │   ├── __init__.py
    │   ├── core.py
    │   ├── run.py
    │   └── workflow.py
    └── data/
        ├── .pipeline.lock
        ├── catalog.json
        ├── checkpoint.sqlite
        ├── crawl_manifest.json
        ├── discovery_manifest.json
        ├── export_manifest.json
        ├── csv/                         # 10.037 file CSV
        │   ├── USGS-01010000.csv
        │   ├── USGS-01010070.csv
        │   └── ...
        ├── normalized/                  # 18 thư mục region=...
        │   ├── region=01/
        │   │   ├── year=2020/
        │   │   │   ├── USGS-01010000.parquet
        │   │   │   └── ...
        │   │   ├── year=2021/
        │   │   │   └── ...
        │   │   └── year=2022/
        │   │       └── ...
        │   └── ...
        ├── raw/
        │   ├── daily/                   # 10.037 thư mục trạm
        │   │   ├── USGS-01010000/
        │   │   │   ├── 2020/
        │   │   │   │   └── 1792294473179413000/
        │   │   │   │       ├── page-000000.json.gz
        │   │   │   │       └── page-000000.json.meta.json
        │   │   │   ├── 2021/
        │   │   │   │   └── ...
        │   │   │   └── 2022/
        │   │   │       └── ...
        │   │   └── ...
        │   └── discovery/
        │       └── 1792248552308396000/
        │           ├── locations/       # 105 thư mục con
        │           │   ├── 0/
        │           │   │   ├── page-000000.json.gz
        │           │   │   └── page-000000.json.meta.json
        │           │   └── ...
        │           └── series/          # 52 file
        │               ├── page-000000.json.gz
        │               ├── page-000000.json.meta.json
        │               └── ...
        ├── grid_huc_inputs/
        │   ├── grid.csv
        │   ├── grid.source.json
        │   └── wbd/                     # 223 file
        │       ├── WBDHU8.gpkg
        │       ├── download.log
        │       ├── wbd10_00000.geojson
        │       └── ...
        ├── logs/
        │   ├── crawl.log
        │   ├── medallion.log
        │   └── medallion_gold.log
        ├── reference/
        │   ├── check_independent.py
        │   ├── usgs_five_sites_202101.json
        │   ├── usgs_five_sites_request.json
        │   ├── usgs_ten_sites_202101.json
        │   └── usgs_ten_sites_request.json
        └── reports/                     # 9 file báo cáo
            ├── catalog_summary.json
            ├── implementation_status.json
            ├── independent_five_station_comparison.json
            ├── medallion_implementation.json
            ├── quality.json
            └── ...
```

Các file `.DS_Store` có trong một số thư mục USGS được lược bỏ khỏi cây trên.

| Nhóm dữ liệu | Mẫu đường dẫn tương đối từ `bronze/data/` |
| --- | --- |
| CSV theo trạm | `csv/USGS-<mã_trạm>.csv` |
| Parquet theo vùng, năm và trạm | `normalized/region=<vùng>/year=<năm>/USGS-<mã_trạm>.parquet` |
| JSON gốc theo trạm và năm | `raw/daily/USGS-<mã_trạm>/<năm>/<mã_lần_thu_thập>/page-<số_trang>.json.gz` |
| Metadata đi kèm trang dữ liệu | Cùng thư mục với JSON gốc, tên `page-<số_trang>.json.meta.json` |
| Discovery locations | `raw/discovery/<mã_lần_thu_thập>/locations/<nhánh>/page-<số_trang>.json.gz` |
| Discovery series | `raw/discovery/<mã_lần_thu_thập>/series/page-<số_trang>.json.gz` |

## 5. Phạm vi kiểm tra

Cấu trúc và số lượng ở trên được khảo sát local ngày **01/12/2026** bằng
PowerShell `Get-ChildItem` và Python `os.scandir`/`os.walk`. Các nhánh lớn được
lấy mẫu để mô tả cấu trúc; số lượng ghi tại một nhánh là số phần tử trực tiếp
trong nhánh đó, không phải tổng đệ quy. Tài liệu không đánh giá tính đầy đủ
hay chất lượng nội dung dữ liệu. Không chạy lint/test/build vì chỉ thêm tài liệu Markdown.
