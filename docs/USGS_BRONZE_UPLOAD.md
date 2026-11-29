# Nạp workspace Bronze USGS qua API

Dùng công cụ này với workspace Bronze USGS do collector tạo, có cấu trúc file tương thích
với publisher Server. Đường dẫn nguồn và ngày snapshot được truyền vào khi export, nên có
thể dùng workspace mới hơn mà không sửa code.
Ngày snapshot là nhãn của lần chụp dữ liệu, định dạng `YYYY-MM-DD`; chọn ngày phản ánh bộ dữ liệu.
Export lấy snapshot checkpoint bằng SQLite backup API và đóng gói raw, Parquet chuẩn hóa,
catalog, grid và WBD. Dùng cùng một thư mục output suốt đợt upload để giữ tiến độ.

Từ root Server với môi trường Python đã cài package:

```sh
BUNDLE_DIR="$PWD/.agents/temp/usgs-bronze-bundle"
python scripts/process_data/usgs/upload_workspace.py export \
  --bronze /path/to/usgs/bronze/workspace \
  --source-date 2024-12-31 \
  --output "$BUNDLE_DIR"
python scripts/process_data/usgs/upload_workspace.py upload \
  --output "$BUNDLE_DIR" --url http://127.0.0.1:8000
```

Đặt `SERVER_API_KEY` trong môi trường tiến trình upload, với quyền ghi nguồn `usgs`.
Khi hết quota, chạy lại lệnh upload sau thời gian server báo. Giữ nguyên URL và
đích lưu trữ khi tiếp tục. Nếu đích đã được tạo lại, xóa các marker `*.uploaded`
trong thư mục bundle rồi gửi lại. Manifest được gửi cuối cùng.

Chọn job `medallion_publish_usgs` trong Dagster, hoặc chờ lịch chung. Kiểm tra
`ready`, số artifact và report Gold trong MinIO dưới prefix dễ đọc:
`source=usgs/snapshot=<YYYY-MM-DD>/region=<region>/bundle=<site-count>-<manifest-sha256-prefix>/`.
Các stage Silver, Weekly và Gold nằm dưới `medallion/<stage>/build=<UTC timestamp>/`.
Số tuần và ô lưới tùy theo workspace nguồn. Hash đầy đủ nằm trong manifest và tiếp tục
định danh bundle; các object đã publish dưới prefix cũ không được đổi tên hoặc xóa.
Ghi riêng trạng thái đối chiếu USGS độc lập trong report Gold.

Tầng vận chuyển dùng chung cho cả bốn nguồn (USGS/NLDAS/NOAA/USDM) nằm ở
`medallion.transport`; CLI chung là `scripts/process_data/upload_workspace.py` với
`--source usgs|nldas|noaa|usdm`. Script USGS cũ vẫn giữ nguyên để tương thích. Chi tiết:
`docs/BRONZE_WORKSPACE_TRANSPORT.md`.
