#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
crawl_nldas.py — NLDAS (FORA + NOAH) crawl engine (reference crawler).

Bundled into a single self-contained file from ``qtri-dlieu-truc-quan-hoa/src/crawl-data``:
``auth.py``, ``cmr.py``, ``core/{process,download,retry,verify,state,pipeline}.py``,
``FORA/config.py``, ``NOAH/config.py`` and ``main.py``. The engine downloads NLDAS v2.0
hourly NetCDF from NASA CMR (Earthdata token via ``input()``), trims each file to the
variables the project keeps, and writes the processed output; FORA and NOAH run in parallel.

Chạy (từ bất kỳ đâu):
    python crawl_nldas.py          → hỏi chọn điểm bắt đầu rồi chạy CẢ hai song song
    python crawl_nldas.py fora     → chỉ FORA
    python crawl_nldas.py noah     → chỉ NOAH
    python crawl_nldas.py both     → cả hai song song (giống mặc định)

Token Earthdata lấy tại https://urs.earthdata.nasa.gov → Profile → Generate Token.
"""



import os
import sys
import threading
import types
from datetime import date, datetime, timedelta
from queue import Queue

import requests
from tqdm import tqdm
import xarray as xr

# Gốc project (nơi có thư mục data/): .../IT5425_DataLakeHouse_Server
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))
DATA_DIR = os.path.join(PROJECT_ROOT, "data")


# ===== auth.py =====
"""
auth.py — Xác thực NASA Earthdata bằng Token nhập qua input().

Cách dùng:
    session = build_session(prompt_token())

- prompt_token(): hỏi người dùng dán Earthdata Token, hỏi lại nếu để trống.
- build_session(token): trả về requests.Session có header Authorization: Bearer.
"""

import requests


def prompt_token() -> str:
    """Hỏi người dùng nhập Earthdata Token qua input(). Hỏi lại nếu để trống."""
    print("=" * 70)
    print("🔐 XÁC THỰC NASA EARTHDATA")
    print("   Lấy token tại: https://urs.earthdata.nasa.gov → Profile → Generate Token")
    print("=" * 70)
    while True:
        token = input("🔑 Nhập Earthdata Token của bạn rồi nhấn Enter: ").strip()
        if token:
            return token
        print("   ⚠️  Token không được để trống. Vui lòng thử lại.\n")


def build_session(token: str) -> requests.Session:
    """Tạo requests.Session với header Authorization: Bearer <token> mặc định."""
    session = requests.Session()
    session.headers.update({"Authorization": f"Bearer {token}"})
    return session


def looks_like_login_page(response: requests.Response) -> bool:
    """
    Phát hiện response thực chất là trang đăng nhập thay vì dữ liệu.
    Dùng để cảnh báo sớm nếu token/đăng nhập chưa hợp lệ.
    """
    final_url = (response.url or "").lower()
    if "urs.earthdata.nasa.gov" in final_url or "oauth/authorize" in final_url:
        return True
    if "/login" in final_url and "earthdata" in final_url:
        return True
    if response.status_code in (401, 403):
        return True
    return False


# ===== cmr.py =====
"""
cmr.py — Truy vấn NASA CMR API để lấy URL "GET DATA" theo TỪNG THÁNG.

- iter_month_ranges(): sinh ra các khoảng (year, month, temporal) từ START→END.
- get_urls_for_month(): query 1 tháng, phân trang bằng header CMR-Search-After,
  trả về danh sách URL "GET DATA".

Dùng chung cho mọi dataset: short_name/version truyền vào làm tham số
(FORA/NOAH tự đưa từ config của mình).
"""

from datetime import date

import requests
from tqdm import tqdm

# --------------------------------------------------------------------------- #
# Hằng số API CMR (dùng chung mọi dataset — không thuộc config riêng)
# --------------------------------------------------------------------------- #
CMR_BASE_URL = "https://cmr.earthdata.nasa.gov"
SEARCH_URL = f"{CMR_BASE_URL}/search/granules.umm_json"
PAGE_SIZE = 2000                       # CMR tối đa 2000 kết quả/trang


def iter_month_ranges(start: str, end: str, bbox: str = None):
    """
    Sinh ra từng tháng trong khoảng [start, end] (định dạng YYYY-MM-DD).
    Mỗi phần tử là dict: {ym, start_iso, end_iso, temporal, bbox} với end là
    mốc cuối tháng (hoặc END nếu là tháng cuối), để query CMR.
    bbox: chuỗi "west,south,east,north" lấy từ config của dataset.
    """
    y, m, _ = map(int, start.split("-"))
    ey, em, ed = map(int, end.split("-"))

    while (y, m) <= (ey, em):
        # Ngày đầu tháng hiện tại
        month_start = date(y, m, 1)
        start_iso = f"{month_start.isoformat()}T00:00:00.000Z"

        # Ngày cuối tháng hiện tại (hoặc END nếu là tháng cuối)
        if (y, m) == (ey, em):
            month_end = date(ey, em, ed)
        else:
            month_end = date(y + (m == 12), (m % 12) + 1, 1) - _ONE_DAY
        end_iso = f"{month_end.isoformat()}T23:59:59.000Z"

        yield {
            "ym": f"{y:04d}-{m:02d}",
            "start_iso": start_iso,
            "end_iso": end_iso,
            "temporal": f"{start_iso},{end_iso}",
            "bbox": bbox,
        }

        # Sang tháng tiếp theo
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)


# timedelta 1 ngày, dùng để tính ngày cuối tháng
from datetime import timedelta as _timedelta  # noqa: E402
_ONE_DAY = _timedelta(days=1)


def _query_page(session, short_name, version, page_size, search_after=None, **extra):
    """Gọi 1 trang CMR, trả về (response, items)."""
    params = {"short_name": short_name, "version": version, "page_size": page_size}
    params.update(extra)

    headers = {"Accept": "application/json"}
    if search_after:
        headers["CMR-Search-After"] = search_after

    response = session.get(SEARCH_URL, params=params, headers=headers)
    response.raise_for_status()
    return response, response.json().get("items", [])


def fetch_total_count(session, short_name, version, **extra) -> int:
    """Lấy tổng số granule khớp bộ lọc (để hiển thị/ước tính)."""
    response, _ = _query_page(session, short_name, version, page_size=1, **extra)
    return response.json().get("hits", 0)


def get_urls_for_month(session, month: dict, short_name: str, version: str,
                       tag: str = "") -> list:
    """
    Query CMR cho 1 tháng, phân trang đến hết, thu thập URL "GET DATA".
    Trả về list các URL (có thể trùng → caller nên dedupe nếu cần).
    tag: nhãn dataset hiển thị trên progress bar (FORA/NOAH).
    """
    extra = {
        "temporal": month["temporal"],
        "bounding_box": month["bbox"],
    }

    search_after = None
    urls = []
    total = fetch_total_count(session, short_name, version, **extra)
    prefix = f"[{tag}] " if tag else ""

    with tqdm(total=total, desc=f"🔎 {prefix}{month['ym']} quét URL", unit="granule",
              leave=False) as pbar:
        while True:
            response, items = _query_page(
                session, short_name, version,
                page_size=PAGE_SIZE, search_after=search_after, **extra,
            )
            if not items:
                break

            for item in items:
                pbar.update(1)
                for related_url in item.get("umm", {}).get("RelatedUrls", []):
                    if related_url.get("Type") == "GET DATA":
                        url = related_url.get("URL")
                        if url:
                            urls.append(url)

            # Phân trang: lấy token CMR-Search-After từ header nếu còn dữ liệu
            search_after = response.headers.get("CMR-Search-After")
            if not search_after or len(items) < PAGE_SIZE:
                break

    return urls


# ===== FORA/NOAH config =====

# --------------------------------------------------------------------------- #
# Config FORA / NOAH (gộp từ src/crawl-data/{FORA,NOAH}/config.py)
# --------------------------------------------------------------------------- #
_COORD_ATTRS = {
    "lat": {"units": "degrees_north", "standard_name": "latitude",
            "long_name": "Latitude"},
    "lon": {"units": "degrees_east", "standard_name": "longitude",
            "long_name": "Longitude"},
    "time": {"standard_name": "time", "long_name": "Time"},
}
_OUT_ENCODING = {"zlib": True, "complevel": 4, "shuffle": True, "dtype": "float32"}
_COORD_ENCODING = {
    "lat": {"dtype": "float32"},
    "lon": {"dtype": "float32"},
    "time": {"units": "hours since 1900-01-01 00:00:00", "calendar": "standard",
             "dtype": "float64"},
}


def _dataset_cfg(short_name, label, data_vars, subdir):
    return types.SimpleNamespace(
        SHORT_NAME=short_name, VERSION="2.0",
        START="2020-01-01", END="2022-06-30", BBOX="-125,-67,25,53",
        DATA_VARS=data_vars, COORD_VARS=["lat", "lon", "time"],
        COORD_ATTRS=_COORD_ATTRS, OUT_ENCODING=_OUT_ENCODING,
        COORD_ENCODING=_COORD_ENCODING, SUFFIX="_processed",
        PROJECT_ROOT=PROJECT_ROOT, DATA_DIR=DATA_DIR,
        RAW_TMP_DIR=os.path.join(DATA_DIR, "_raw_tmp", subdir),
        PROCESSED_DIR=os.path.join(DATA_DIR, "processed", subdir),
        LABEL=label, DOWNLOAD_WORKERS=2, PROCESS_WORKERS=2,
        RETRY_BACKOFF_BASE=5, RETRY_BACKOFF_MAX=60, CHUNK=8192,
        HTTP_TIMEOUT=(30, 300),
    )


fora_cfg = _dataset_cfg(
    "NLDAS_FORA0125_H", "FORA", ["Rainf", "PotEvap"], "fora")
noah_cfg = _dataset_cfg(
    "NLDAS_NOAH0125_H", "NOAH",
    ["Evap", "PotEvap", "SoilM_0_10cm", "SoilT_0_10cm", "Qs", "LAI",
     "SnowDepth", "Qsm", "SnowFrac", "SWE"], "noah")


# ===== core/process.py =====
"""
process.py (core) — Luồng xử lý với đơn vị công việc là MỘT THÀNH ĐÃ ĐỦ DỮ LIỆU.

- process_one(): mở xarray → giữ cfg.DATA_VARS + toạ độ → nén → ghi vào
  cfg.PROCESSED_DIR/<ym>/ → XÓA file gốc.
- expected_output_path(): suy ra đường dẫn file processed từ tên file nguồn.
- process_worker(): lấy nguyên 1 tháng (ym, paths) từ process_queue → xử lý
  tuần tự. File đã có processed từ lần chạy trước → BỎ QUA (không làm lại,
  không xóa kết quả cũ) và chỉ dọn file gốc thừa.

Bảo đảm: process_queue chỉ nhận tháng đã được luồng kiểm tra xác nhận ĐỦ
dữ liệu; mỗi tháng được đưa vào đúng 1 lần → đúng 1 luồng xử lý.
"""

import os

import xarray as xr


def make_output_name(src_name: str, cfg) -> str:
    """Tên file xuất ra = tên gốc viết THƯỜNG + SUFFIX trước đuôi .nc."""
    lower = src_name.lower()
    root, ext = os.path.splitext(lower)   # ext = '.nc'
    return f"{root}{cfg.SUFFIX}{ext}"


def _month_folder_from_name(src_name: str) -> str:
    """
    Suy ra YYYY-MM từ tên file dạng NLDAS_XXX0125_H.A20200101.0000.020.nc
    (đoạn .A20200101. → 2020-01). Dùng được cho cả FORA và NOAH.
    Nếu không parse được → 'unknown'.
    """
    # Tìm đoạn A + 8 chữ số (YYYYMMDD)
    parts = src_name.split(".")
    for p in parts:
        if len(p) >= 9 and p[0] == "A" and p[1:9].isdigit():
            ymd = p[1:9]
            return f"{ymd[0:4]}-{ymd[4:6]}"
    return "unknown"


def expected_output_path(src_path: str, cfg) -> str:
    """Đường dẫn file processed tương ứng với 1 file nguồn (không đụng file)."""
    src_name = os.path.basename(src_path)
    ym = _month_folder_from_name(src_name)
    return os.path.join(cfg.PROCESSED_DIR, ym, make_output_name(src_name, cfg))


def process_one(src_path: str, cfg) -> dict:
    """
    Xử lý 1 file nguồn → 1 file processed, rồi xóa file nguồn.
    Trả về dict thông tin tóm tắt.
    """
    src_name = os.path.basename(src_path)
    out_name = make_output_name(src_name, cfg)
    ym = _month_folder_from_name(src_name)
    out_dir = os.path.join(cfg.PROCESSED_DIR, ym)
    os.makedirs(out_dir, exist_ok=True)
    out_path = os.path.join(out_dir, out_name)

    with xr.open_dataset(src_path) as ds:
        present = [v for v in cfg.DATA_VARS if v in ds.data_vars]
        missing = [v for v in cfg.DATA_VARS if v not in ds.data_vars]

        # Ghép các biến dữ liệu cần giữ (nạp vào bộ nhớ)
        data_arrays = {v: ds[v].load() for v in present}
        out = xr.Dataset(data_arrays)
        out.attrs = dict(ds.attrs)  # copy metadata gốc
        out.attrs["processing_note"] = (
            f"Subset NLDAS variables: {', '.join(cfg.DATA_VARS)} "
            "+ coords lat/lon/time."
        )

        # Giữ toạ độ lat/lon/time + gán metadata CF
        kept_coords = []
        for c in cfg.COORD_VARS:
            if c in ds.variables:
                out[c] = ds[c]
                out[c].attrs = {**out[c].attrs, **cfg.COORD_ATTRS.get(c, {})}
                kept_coords.append(c)

        # Encoding khi ghi
        encoding = {v: dict(cfg.OUT_ENCODING) for v in out.data_vars}
        for c in kept_coords:
            encoding[c] = dict(cfg.COORD_ENCODING.get(c, {"dtype": "float32"}))

        if os.path.exists(out_path):
            os.remove(out_path)
        out.to_netcdf(out_path, encoding=encoding)

    # XÓA file gốc ngay sau khi đã ghi xong processed
    os.remove(src_path)

    return {
        "out_name": out_name,
        "out_path": out_path,
        "ym": ym,
        "present": present,
        "missing": missing,
        "kept_coords": kept_coords,
        "actual": os.path.getsize(out_path),
    }


def process_worker(process_queue, stats, lock, cfg, board):
    """
    Worker xử lý: lấy nguyên 1 tháng đã đủ dữ liệu → xử lý tuần tự từng file.
    - File đã có processed (lần chạy trước) → bỏ qua, chỉ dọn file gốc thừa.
    - File xử lý lỗi → giữ lại file gốc để lần chạy sau xử lý tiếp.
    Gặp sentinel None thì kết thúc.
    """
    while True:
        item = process_queue.get()
        try:
            if item is None:  # sentinel báo hết việc
                return

            ym, paths = item
            board.set_status(ym, "PROCESSING")
            n_new = n_already = n_failed = 0

            for src_path in paths:
                out_path = expected_output_path(src_path, cfg)
                if os.path.exists(out_path):
                    # Đã xử lý trước đó → KHÔNG làm lại, KHÔNG xóa kết quả cũ;
                    # chỉ dọn file gốc tạm cho gọn ổ đĩa
                    try:
                        os.remove(src_path)
                    except OSError:
                        pass
                    n_already += 1
                    with lock:
                        stats["already_processed"] += 1
                    continue
                try:
                    process_one(src_path, cfg)
                    n_new += 1
                    with lock:
                        stats["processed"] += 1
                except Exception as e:  # noqa: BLE001
                    n_failed += 1
                    with lock:
                        stats["failed_process"] += 1
                    print(f"   ⚠️ [{cfg.LABEL}] {ym} xử lý lỗi "
                          f"{os.path.basename(src_path)}: {e}")

            with lock:
                stats["months_done"] += 1
            board.set_status(ym, "DONE")
            board.set_urls(ym, len(paths))  # giữ số file/tháng cho state file
            print(f"   📦 [{cfg.LABEL}] {ym} xử lý xong: mới {n_new} | "
                  f"đã có (bỏ qua) {n_already} | lỗi {n_failed}")
        finally:
            process_queue.task_done()


# ===== core/download.py =====
"""
download.py (core) — Luồng tải với đơn vị công việc là MỘT THÀNG.

- download_one(): tải 1 file streaming, bỏ qua nếu file đã có (idempotent),
  ghi ra file .part rồi os.replace (đổi tên nguyên tử → không bao giờ có file dở).
- download_worker(): lấy nguyên 1 tháng (ym, urls) từ month_queue → tải TUẦN TỰ
  từng file → báo sự kiện ("month_done", ...) cho luồng kiểm tra.

Idempotency 3 lớp cho từng file:
  1. File processed đã tồn tại (lần chạy trước)  → BỎ QUA TẢI, không đụng kết quả,
     dọn file raw thừa nếu còn (đếm skipped_done).
  2. File raw đã có (tháng tải dở lần trước)     → tái sử dụng, không tải lại.
  3. Chưa có gì                                  → tải mới.

Bảo đảm sở hữu độc quyền: mỗi tháng chỉ nằm trong month_queue đúng 1 lần →
Queue giao cho đúng 1 luồng tải → luồng khác KHÔNG THỂ đụng vào tháng đó.
"""

import os



def download_one(session, url: str, dest_dir: str, cfg) -> str:
    """
    Tải 1 file về dest_dir (tên = basename của URL). Trả về đường dẫn local.
    Nếu file đã tồn tại thì bỏ qua (trả về luôn) → chạy lại không tải trùng.
    """
    filename = os.path.basename(url)
    local_path = os.path.join(dest_dir, filename)

    if os.path.exists(local_path):
        return local_path

    # Tải ra file tạm rồi đổi tên, tránh để lại file hỏng nếu lỗi giữa chừng
    tmp_path = local_path + ".part"
    with session.get(url, stream=True, timeout=cfg.HTTP_TIMEOUT) as r:
        if looks_like_login_page(r):
            raise RuntimeError(
                "Token không hợp lệ HOẶC GES DISC không đọc Bearer token "
                "(bị chuyển hướng về trang login). "
                "→ Nếu token thật vẫn lỗi này, hãy chuyển sang .netrc "
                "(cách NASA khuyến nghị cho GES DISC) và báo lại để tôi sửa."
            )
        r.raise_for_status()
        with open(tmp_path, "wb") as f:
            for chunk in r.iter_content(cfg.CHUNK):
                if chunk:
                    f.write(chunk)

    os.replace(tmp_path, local_path)
    return local_path


def download_worker(session, month_queue, verify_queue, hub, stats, lock, cfg, board):
    """
    Worker tải: mỗi lần cầm NGUYÊN 1 tháng.
    - File processed đã có → bỏ qua hoàn toàn (không tải lại kết quả cũ).
    - File raw đã có → tái sử dụng.
    - Tải tuần tự vào data/_raw_tmp/<dataset>/<ym>/.
    - File tải lỗi → đẩy ngay vào hàng đợi retry (hub).
    - Cuối tháng (kể cả có lỗi) → báo ("month_done", ym, downloaded, already, urls).
    Gặp sentinel None thì kết thúc.
    """
    while True:
        item = month_queue.get()
        try:
            if item is None:  # sentinel báo hết việc
                return

            ym, urls = item
            dest_dir = os.path.join(cfg.RAW_TMP_DIR, ym)
            os.makedirs(dest_dir, exist_ok=True)
            board.begin_download(ym)

            downloaded = []   # [(url, path)] — file có raw trên đĩa
            already = []      # [url] — file đã có kết quả processed từ trước
            try:
                for url in urls:
                    local_path = os.path.join(dest_dir, os.path.basename(url))

                    # (1) Đã có kết quả processed từ lần chạy trước? → bỏ qua hoàn toàn
                    if os.path.exists(expected_output_path(local_path, cfg)):
                        already.append(url)
                        if os.path.exists(local_path):
                            try:
                                os.remove(local_path)  # raw trở nên thừa → dọn
                            except OSError:
                                pass
                        with lock:
                            stats["skipped_done"] += 1
                        board.tick_download(ym)
                        continue

                    try:
                        # (2) Raw đã có (tháng tải dở trước đó)? → tái sử dụng
                        if os.path.exists(local_path):
                            downloaded.append((url, local_path))
                            with lock:
                                stats["reused_raw"] += 1
                            board.tick_download(ym)
                            continue

                        # (3) Tải mới
                        path = download_one(session, url, dest_dir, cfg)
                        downloaded.append((url, path))
                        with lock:
                            stats["downloaded"] += 1
                        board.tick_download(ym)
                    except Exception as e:  # noqa: BLE001
                        with lock:
                            stats["failed_download"] += 1
                        print(f"   ⚠️ [{cfg.LABEL}] {ym} tải lỗi "
                              f"{os.path.basename(url)}: {e} → hàng retry")
                        hub.submit(ym, url)
            finally:
                # Luôn báo xong tháng (dù crash bất ngờ) để luồng kiểm tra
                # không bao giờ chờ một tháng không bao giờ được báo
                verify_queue.put(("month_done", ym, downloaded, already, urls))
        finally:
            month_queue.task_done()


# ===== core/retry.py =====
"""
retry.py (core) — Luồng retry: tải lại file thất bại VÔ HẠN lần đến khi thành công.

- RetryHub: quản lý hàng đợi retry + tập URL đang chờ (chống nạp trùng một URL).
- retry_worker(): lấy từng (ym, url) → thử tải lại liên tục (có nghỉ giữa các
  lần theo backoff để không spam server) → chỉ sang file tiếp theo khi file
  hiện tại tải THÀNH CÔNG (đúng yêu cầu: không giới hạn thời gian/attempt).
  Tải xong báo về luồng kiểm tra (verify) qua sự kiện ("file_ok", ...).

⚠️ Theo yêu cầu: retry tuyệt đối vô hạn với MỌI loại lỗi (kể cả 404).
   Hệ quả đã biết và đã được người dùng chấp nhận: nếu một file lỗi vĩnh viễn,
   pipeline sẽ không bao giờ kết thúc.
"""

import os
import threading
import time



def backoff_seconds(attempt: int, base: float, cap: float) -> float:
    """Nghỉ giữa 2 lần thử: base, 2*base, 4*base, ... tối đa cap giây."""
    return min(cap, base * (2 ** (attempt - 1)))


class RetryHub:
    """
    Cầu nối giữa các luồng tải/kiểm tra và hàng đợi retry.

    - submit(ym, url): nạp 1 URL vào hàng đợi retry. Nếu URL đã nằm trong
      hàng đợi (đang chờ retry) → bỏ qua để KHÔNG BAO GIỜ có 2 luồng cùng
      retry một file.
    - retry_worker() là người duy nhất xóa URL khỏi _pending (khi thành công).
    """

    def __init__(self, retry_queue, verify_queue):
        self.retry_queue = retry_queue
        self.verify_queue = verify_queue
        self._pending = set()
        self._lock = threading.Lock()

    def submit(self, ym: str, url: str) -> bool:
        """Nạp URL vào hàng đợi retry. Trả về False nếu URL đã có sẵn trong đợi."""
        with self._lock:
            if url in self._pending:
                return False
            self._pending.add(url)
        self.retry_queue.put((ym, url))
        return True

    def _mark_done(self, url: str) -> None:
        with self._lock:
            self._pending.discard(url)

    def pending_count(self) -> int:
        """Số URL đang nằm trong hàng đợi retry (để snapshot ra state file)."""
        with self._lock:
            return len(self._pending)


def retry_worker(session, hub: RetryHub, cfg, stats, lock):
    """
    Worker retry: từng file một, thử lại vô hạn đến khi thành công.
    Gặp sentinel None (hết việc, mọi tháng đã đủ dữ liệu) thì kết thúc.
    """
    while True:
        item = hub.retry_queue.get()
        try:
            if item is None:  # sentinel báo hết việc
                return
            ym, url = item
            dest_dir = os.path.join(cfg.RAW_TMP_DIR, ym)
            os.makedirs(dest_dir, exist_ok=True)

            attempt = 0
            while True:  # ♾️ retry tuyệt đối vô hạn
                attempt += 1
                try:
                    path = download.download_one(session, url, dest_dir, cfg)
                    break
                except Exception as e:  # noqa: BLE001
                    wait = backoff_seconds(attempt, cfg.RETRY_BACKOFF_BASE,
                                           cfg.RETRY_BACKOFF_MAX)
                    print(f"   🔁 [{cfg.LABEL}] retry lần {attempt}: "
                          f"{os.path.basename(url)} — {e} → thử lại sau {wait:.0f}s")
                    time.sleep(wait)

            hub._mark_done(url)
            with lock:
                stats["retried_ok"] += 1
                stats["retry_attempts"] = stats.get("retry_attempts", 0) + attempt
            print(f"   🔁 [{cfg.LABEL}] thành công sau {attempt} lần thử: "
                  f"{os.path.basename(url)}")
            # Báo cho luồng kiểm tra: file này giờ đã có mặt trên đĩa
            hub.verify_queue.put(("file_ok", ym, url, path))
        finally:
            hub.retry_queue.task_done()


# ===== core/verify.py =====
"""
verify.py (core) — Luồng kiểm tra: mỗi khi 1 tháng tải xong, đếm & đối chiếu
số file thực có với danh sách URL của tháng đó.

- ĐỦ 100%  → log xanh ✅ → đẩy tháng sang hàng đợi xử lý (process_queue).
- THIẾU    → log đỏ ⚠️ (thiếu file nào) → nạp các file thiếu vào hàng đợi retry;
             tháng được CHỜ tại đây cho đến khi retry tải đủ mới chuyển xử lý.

Sự kiện nhận từ verify_queue:
    ("month_done", ym, downloaded, already, urls)   ← luồng download
        downloaded: [(url, path)]  — file có raw trên đĩa (mới tải + tái sử dụng)
        already:    [url]          — file đã có kết quả processed từ trước (bỏ qua tải)
    ("file_ok",    ym, url, path)                   ← luồng retry tải xong
    ("no_more_months",)                             ← điều phối: hết tháng

Luồng này là NGƯỜI DUY NHẤT quyết định một tháng "đủ dữ liệu" hay chưa, và là
người duy nhất đẩy tháng vào process_queue → mỗi tháng chỉ được xử lý đúng 1 lần.
"""

import os

MAX_LIST_MISSING = 5  # in tối đa tên file thiếu trong 1 dòng log


def _check_month(ym, state, process_queue, hub, cfg, stats, lock, board):
    """Đối chiếu 1 tháng: đủ → chuyển xử lý; thiếu → log đỏ + đẩy retry."""
    missing = state["all"] - set(state["got"]) - state["already"]
    if not missing:
        state["released"] = True
        paths = [state["got"][u] for u in state["all"] if u in state["got"]]
        with lock:
            stats["months_ready"] += 1
        extra = []
        if state["retried"]:
            extra.append(f"bổ sung {state['retried']} file qua retry")
        if state["already"]:
            extra.append(f"{len(state['already'])} file đã có kết quả cũ (bỏ qua tải)")
        suffix = f" ({', '.join(extra)})" if extra else ""
        print(f"   ✅ [{cfg.LABEL}] {ym}: ĐỦ {len(state['all'])}/{len(state['all'])} file"
              f"{suffix} → chuyển xử lý")
        board.set_status(ym, "READY")
        process_queue.put((ym, paths))
        return

    # Chưa đủ: chỉ log đỏ + nạp retry MỘT LẦN DUY NHẤT cho các file thiếu mới
    new_missing = [u for u in missing if u not in state["submitted"]]
    if not new_missing:
        return  # các file thiếu đã nằm trong hàng đợi retry, chờ thôi
    for u in new_missing:
        state["submitted"].add(u)
        hub.submit(ym, u)
    with lock:
        stats["months_incomplete_seen"] += 1
    preview = ", ".join(os.path.basename(u) for u in new_missing[:MAX_LIST_MISSING])
    more = (f" …(+{len(new_missing) - MAX_LIST_MISSING} nữa)"
            if len(new_missing) > MAX_LIST_MISSING else "")
    print(f"   ⚠️ [{cfg.LABEL}] {ym}: thiếu {len(missing)}/{len(state['all'])} file "
          f"→ đẩy vào retry: {preview}{more}")
    board.set_status(ym, "RETRYING")


def verify_worker(verify_queue, process_queue, hub, cfg, stats, lock, board):
    """
    Worker kiểm tra: sở hữu trạng thái các tháng, quyết định tháng nào đủ dữ liệu.
    Kết thúc khi: đã nhận tín hiệu hết tháng VÀ mọi tháng đều đã đủ dữ liệu.
    Khi kết thúc, gửi sentinel cho process workers và retry worker.
    """
    months = {}  # ym -> {"all": set, "got": {url: path}, "already": set,
    #                    "submitted": set, "retried": int, "released": bool}
    seen_sentinel = False

    while True:
        ev = verify_queue.get()
        try:
            kind = ev[0]

            if kind == "no_more_months":
                seen_sentinel = True

            elif kind == "month_done":
                _, ym, downloaded, already, all_urls = ev
                state = months.setdefault(ym, {
                    "all": set(all_urls), "got": {}, "already": set(),
                    "submitted": set(), "retried": 0, "released": False,
                })
                for url, path in downloaded:
                    state["got"][url] = path
                state["already"].update(already)
                _check_month(ym, state, process_queue, hub, cfg, stats, lock, board)

            elif kind == "file_ok":
                _, ym, url, path = ev
                state = months.get(ym)
                if state is None or url in state["got"] or url in state["already"]:
                    continue  # tháng lạ / file trùng → bỏ qua an toàn
                state["got"][url] = path
                state["retried"] += 1
                _check_month(ym, state, process_queue, hub, cfg, stats, lock, board)

            # Điều kiện dừng: đã thấy tín hiệu hết tháng và mọi tháng đã đủ
            if seen_sentinel and all(
                    s["released"] for s in months.values()):
                break
        finally:
            verify_queue.task_done()

    # Mọi tháng đã đủ dữ liệu (đã đưa hết sang process_queue) → báo hết việc
    for _ in range(cfg.PROCESS_WORKERS):
        process_queue.put(None)
    hub.retry_queue.put(None)


# ===== core/state.py =====
"""
state.py — Ghi trạng thái pipeline + các hàng đợi ra file state_queue.txt LIÊN TỤC.

- StateBoard: mỗi dataset 1 board, các luồng cập nhật trạng thái tháng qua nó
  (có lock → an toàn đa luồng).
- start_writer()/stop_writer(): 1 writer thread cho toàn bộ chương trình, mỗi
  UPDATE_INTERVAL giây snapshot TẤT CẢ board ra file (ghi nguyên tử: file .tmp +
  os.replace + fsync → file luôn hợp lệ và GIỮ NỘI DUNG ngay cả khi tiến trình
  bị tắt đột ngột).
- read_state(): đọc lại file để vẽ menu "tiếp tục từ lần chạy cũ" ở main.py.

Định dạng file (máy đọc được bằng parser ở dưới, người cũng đọc được):

    ### NLDAS PIPELINE STATE — 2026-10-13T10:50:00
    [FORA] RANGE=2020-01..2022-06 RESUME=2020-03 STATS downloaded=1488 ...
    [FORA] Q month=5 verify=1 process=2 retry=0 pending_retry=1
    [FORA] M 2020-01 DONE files=744/744
    [FORA] M 2020-02 DONE files=744/744
    [FORA] M 2020-03 DOWNLOADING files=210/744
    [FORA] M 2020-04 PENDING
    [NOAH] ...
"""

import os
import shutil
import threading
from datetime import datetime

UPDATE_INTERVAL = 2.0   # giây giữa 2 lần ghi

# Trạng thái tháng
PENDING = "PENDING"
DOWNLOADING = "DOWNLOADING"
RETRYING = "RETRYING"       # tháng thiếu file, đang chờ retry bù
READY = "READY"             # đủ dữ liệu, đang chờ luồng xử lý nhận
PROCESSING = "PROCESSING"
DONE = "DONE"

# Đường dẫn mặc định: <gốc project>/state_queue.txt
STATE_FILENAME = os.path.join(PROJECT_ROOT, "state_queue.txt")

# --------------------------------------------------------------------------- #
# Registry toàn cục
# --------------------------------------------------------------------------- #
_reg_lock = threading.Lock()
_boards = []            # [StateBoard]
_writer_thread = None
_writer_stop = None
_writer_path = None


def default_path() -> str:
    return STATE_FILENAME


# --------------------------------------------------------------------------- #
# StateBoard
# --------------------------------------------------------------------------- #
class StateBoard:
    """Trạng thái 1 dataset: các tháng + tham chiếu stats/queue để snapshot."""

    def __init__(self, label: str, short_name: str, start: str, end: str):
        self.label = label
        self.short_name = short_name
        self.range_str = f"{start}..{end}"
        self.lock = threading.Lock()
        self.months = {}       # ym -> {"status", "urls", "have"}
        self.stats = {}        # dict thống kê của pipeline (tham chiếu trực tiếp)
        self.queues = {}       # tên -> Queue (để lấy .qsize())
        self.pending_retry_fn = lambda: 0
        self.started_at = datetime.now()

    # ---- các luồng gọi ----
    def set_urls(self, ym: str, n: int) -> None:
        with self.lock:
            m = self.months.setdefault(ym, {"status": PENDING, "urls": 0, "have": 0})
            m["urls"] = n

    def begin_download(self, ym: str) -> None:
        with self.lock:
            m = self.months.setdefault(ym, {"status": PENDING, "urls": 0, "have": 0})
            m["status"] = DOWNLOADING
            m["have"] = 0

    def tick_download(self, ym: str) -> None:
        with self.lock:
            if ym in self.months:
                self.months[ym]["have"] += 1

    def set_status(self, ym: str, status: str) -> None:
        with self.lock:
            if ym in self.months:
                self.months[ym]["status"] = status

    # ---- pipeline gắn tham chiếu ----
    def attach(self, stats: dict, queues: dict, pending_retry_fn) -> None:
        with self.lock:
            self.stats = stats
            self.queues = queues
            self.pending_retry_fn = pending_retry_fn

    # ---- snapshot ----
    def resume_month(self):
        """Tháng gần nhất CHƯA xong (theo thứ tự thời gian). None nếu tất cả DONE."""
        for ym in self.months:  # dict giữ thứ tự nạp = thứ tự thời gian
            if self.months[ym]["status"] != DONE:
                return ym
        return None

    def render(self) -> list:
        with self.lock:
            months = {ym: dict(m) for ym, m in self.months.items()}
            stats = dict(self.stats)
            q = {k: v.qsize() for k, v in self.queues.items()}
            pending = self.pending_retry_fn()
        resume = next((ym for ym, m in months.items() if m["status"] != DONE), None)
        s = " ".join(f"{k}={v}" for k, v in stats.items())
        out = [
            f"[{self.label}] RANGE={self.range_str} RESUME={resume or 'NONE'} STARTED="
            f"{self.started_at.strftime('%H:%M:%S')} STATS {s}",
            f"[{self.label}] Q " + " ".join(f"{k}={v}" for k, v in q.items())
            + f" pending_retry={pending}",
        ]
        for ym, m in months.items():
            files = f"files={m['have']}/{m['urls']}" if m["urls"] else "files=?"
            out.append(f"[{self.label}] M {ym} {m['status']} {files}")
        return out


def register(board: StateBoard) -> None:
    with _reg_lock:
        _boards.append(board)


def snapshot_boards() -> list:
    with _reg_lock:
        return list(_boards)


# --------------------------------------------------------------------------- #
# Writer thread
# --------------------------------------------------------------------------- #
def _parse_sections(path: str) -> dict:
    """
    Đọc file state cũ thành {label: [dòng]} (mỗi label 1 section các dòng `[X] ...`).
    Dùng để GIỮ LẠI section của dataset không chạy trong lần này (bị bỏ qua ở
    menu resume) — nếu không, lần ghi mới sẽ làm mất thông tin resume của nó.
    """
    sections = {}
    if not os.path.isfile(path):
        return sections
    cur = None
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                s = line.rstrip("\n")
                if s.startswith("[") and "]" in s:
                    cur = s[1:s.index("]")]
                    sections.setdefault(cur, []).append(s)
                elif cur is not None and s:
                    sections[cur].append(s)
    except OSError:
        return {}
    return sections


def _write_file(path: str) -> None:
    boards = snapshot_boards()
    lines = [f"### NLDAS PIPELINE STATE — {datetime.now().isoformat(timespec='seconds')}"]
    running = set()
    for b in boards:
        lines += b.render()
        running.add(b.label)
    # Dataset bị bỏ qua lần này (không có board) → chép lại section cũ nguyên vẹn
    for label, block in _parse_sections(path).items():
        if label not in running:
            lines += block
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _writer_loop(path: str, stop: threading.Event) -> None:
    while not stop.wait(UPDATE_INTERVAL):
        try:
            _write_file(path)
        except OSError:
            pass  # không chết vì lỗi đĩa; lần ghi sau thử lại
    try:
        _write_file(path)  # lần ghi CUỐI khi dừng bình thường → nội dung còn nguyên
    except OSError:
        pass


def start_writer(path: str = None) -> threading.Thread:
    """Bật writer thread (gọi 1 lần ở main.py trước khi chạy pipeline)."""
    global _writer_thread, _writer_stop, _writer_path
    path = path or default_path()
    _writer_path = path
    _writer_stop = threading.Event()
    _writer_thread = threading.Thread(
        target=_writer_loop, args=(path, _writer_stop), name="state-writer", daemon=True)
    _writer_thread.start()
    return _writer_thread


def stop_writer(timeout: float = 5.0) -> None:
    """Dừng writer + ép ghi lần cuối (gọi ở main.py sau khi mọi pipeline xong)."""
    global _writer_thread, _writer_stop
    if _writer_stop is not None:
        _writer_stop.set()
    if _writer_thread is not None:
        _writer_thread.join(timeout=timeout)
    try:
        _write_file(_writer_path or default_path())
    except OSError:
        pass


# --------------------------------------------------------------------------- #
# Đọc lại state (cho menu resume)
# --------------------------------------------------------------------------- #
def read_state(path: str = None) -> dict:
    """
    Trả về {label: {"range": (start, end), "resume": ym|None,
                    "months": {ym: {"status", "have", "urls"}}}}.
    File không tồn tại/hỏng → {}.
    """
    path = path or default_path()
    if not os.path.isfile(path):
        return {}
    result = {}
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line.startswith("["):
                    continue
                try:
                    label, rest = line[1:].split("]", 1)
                    rest = rest.strip()
                    entry = result.setdefault(label, {"range": None, "resume": None,
                                                      "months": {}})
                    if rest.startswith("RANGE="):
                        rng = rest.split("RESUME=", 1)[0].removeprefix("RANGE=").strip()
                        if ".." in rng:
                            entry["range"] = tuple(rng.split(".."))
                        if "RESUME=" in line:
                            rv = line.split("RESUME=", 1)[1].split()[0]
                            entry["resume"] = None if rv == "NONE" else rv
                    elif rest.startswith("M "):
                        parts = rest.split()
                        ym, status = parts[1], parts[2]
                        have, urls = 0, 0
                        if len(parts) > 3 and parts[3].startswith("files="):
                            fv = parts[3][len("files="):]
                            if "/" in fv:
                                have, urls = (int(x) if x.isdigit() else 0
                                              for x in fv.split("/"))
                        entry["months"][ym] = {"status": status, "have": have,
                                               "urls": urls}
                except (ValueError, IndexError):
                    continue  # dòng lạ → bỏ qua an toàn
    except OSError:
        return {}
    return result


def count_processed_on_disk(processed_dir: str) -> int:
    """Đếm số file *_processed.nc trong thư mục processed của dataset (đệ quy)."""
    n = 0
    for _dp, _dn, fn in os.walk(processed_dir):
        n += sum(1 for f in fn if f.endswith("_processed.nc"))
    return n


def wipe_dataset(cfg) -> None:
    """XÓA SẠCH kết quả + file tạm của 1 dataset (dùng cho 'bắt đầu lại từ đầu')."""
    for d in (cfg.RAW_TMP_DIR, cfg.PROCESSED_DIR):
        if os.path.isdir(d):
            shutil.rmtree(d, ignore_errors=True)


# ===== core/pipeline.py =====
"""
pipeline.py (core) — Điều phối pipeline MỘT dataset với đơn vị công việc là THÁNG.

Kiến trúc mỗi dataset (6 luồng + coordinator chính là thread chạy run()):

    coordinator: query CMR từng tháng → month_queue
                       │  (mỗi tháng là 1 "gói việc" duy nhất)
                       ▼
    [2 luồng download] ── mỗi luồng cầm nguyên 1 tháng, tải tuần tự
         │  lỗi → retry_queue ──► [1 luồng retry] ── tải lại ♾️ đến khi xong
         ▼                                 │ thành công → ("file_ok")
    verify_queue ──► [1 luồng verify] ◄────┘
         │  đủ 100% → log xanh ✅        │ thiếu → log đỏ ⚠️ + đẩy retry
         ▼
    process_queue ──► [2 luồng process] ── lọc biến → ghi → xóa file gốc

Bảo đảm an toàn (xem README):
- Mỗi tháng nằm trong month_queue đúng 1 lần → duy nhất 1 luồng tải sở hữu nó,
  sau đó duy nhất 1 luồng xử lý sở hữu nó → không luồng nào xóa/làm lại
  "tiến trình" của luồng khác.
- Tháng chỉ vào process_queue khi verify xác nhận ĐỦ 100% file.
- retry_worker tự loại trùng (RetryHub) → không bao giờ 2 luồng cùng retry 1 file.
"""

import os
import threading
from queue import Queue

from tqdm import tqdm



def run(cfg, session, summaries, summaries_lock):
    """
    Chạy trọn vẹn 1 dataset trong thread hiện tại (main.py gọi trong thread riêng
    cho từng dataset để FORA + NOAH chạy song song).

    - session: requests.Session đã xác thực (dùng chung, được tạo 1 lần ở main).
    - summaries/summaries_lock: nơi ghi tổng kết của dataset này khi xong.
    """
    # 0) Chuẩn bị thư mục
    os.makedirs(cfg.RAW_TMP_DIR, exist_ok=True)
    os.makedirs(cfg.PROCESSED_DIR, exist_ok=True)

    # 1) Hàng đợi
    month_queue = Queue()     # (ym, urls) — gói việc "nguyên 1 tháng"
    verify_queue = Queue()    # sự kiện month_done / file_ok / no_more_months
    process_queue = Queue()   # (ym, paths) — chỉ nhận tháng ĐỦ dữ liệu
    retry_queue = Queue()     # (ym, url) — file tải lỗi / file thiếu

    hub = retry.RetryHub(retry_queue, verify_queue)

    # 2) Thống kê dùng chung giữa các luồng của dataset này (có lock)
    stats = {
        "downloaded": 0, "reused_raw": 0, "failed_download": 0,
        "skipped_done": 0, "retried_ok": 0, "retry_attempts": 0,
        "processed": 0, "already_processed": 0,
        "failed_process": 0, "months_ready": 0, "months_done": 0,
        "months_incomplete_seen": 0,
    }
    lock = threading.Lock()

    # 3) Board trạng thái (state_queue.txt) — đăng ký vào writer toàn cục
    board = state.StateBoard(cfg.LABEL, cfg.SHORT_NAME, cfg.START, cfg.END)
    board.attach(stats, {
        "month": month_queue, "verify": verify_queue,
        "process": process_queue, "retry": retry_queue,
    }, hub.pending_count)
    state.register(board)

    # 4) Khởi tạo 6 luồng (đều daemon để Ctrl+C thoát sạch)
    dl_threads = [
        threading.Thread(
            target=download.download_worker,
            args=(session, month_queue, verify_queue, hub, stats, lock, cfg, board),
            name=f"dl-{cfg.LABEL}-{i + 1}", daemon=True,
        )
        for i in range(cfg.DOWNLOAD_WORKERS)
    ]
    pr_threads = [
        threading.Thread(
            target=process.process_worker,
            args=(process_queue, stats, lock, cfg, board),
            name=f"pr-{cfg.LABEL}-{i + 1}", daemon=True,
        )
        for i in range(cfg.PROCESS_WORKERS)
    ]
    rt_thread = threading.Thread(
        target=retry.retry_worker,
        args=(session, hub, cfg, stats, lock),
        name=f"retry-{cfg.LABEL}", daemon=True,
    )
    vf_thread = threading.Thread(
        target=verify.verify_worker,
        args=(verify_queue, process_queue, hub, cfg, stats, lock, board),
        name=f"verify-{cfg.LABEL}", daemon=True,
    )

    for t in dl_threads + pr_threads + [rt_thread, vf_thread]:
        t.start()

    # 4) Coordinator: query CMR từng tháng và nạp gói việc (mỗi tháng 1 lần duy nhất)
    months = list(cmr.iter_month_ranges(cfg.START, cfg.END, cfg.BBOX))
    print(f"\n📅 [{cfg.LABEL}] Sẽ xử lý {len(months)} tháng: "
          f"{months[0]['ym']} → {months[-1]['ym']}")
    print(f"   [{cfg.LABEL}] Tải vào : {cfg.RAW_TMP_DIR}/<tháng>")
    print(f"   [{cfg.LABEL}] Kết quả : {cfg.PROCESSED_DIR}/<tháng>/\n")

    with tqdm(total=len(months), desc=f"📆 [{cfg.LABEL}] Theo tháng",
              unit="tháng") as month_pbar:
        for month in months:
            urls = cmr.get_urls_for_month(
                session, month, cfg.SHORT_NAME, cfg.VERSION, tag=cfg.LABEL,
            )
            # Bỏ URL trùng trong cùng 1 tháng
            seen = set()
            unique_urls = [u for u in urls if not (u in seen or seen.add(u))]
            board.set_urls(month["ym"], len(unique_urls))
            month_queue.put((month["ym"], unique_urls))
            month_pbar.update(1)

    # 5) Giao thức dừng (theo đúng thứ tự):
    #    a. Báo download workers hết việc, chờ mọi tháng được "cầm" xong
    for _ in range(cfg.DOWNLOAD_WORKERS):
        month_queue.put(None)
    month_queue.join()  # mọi tháng đã tải xong (hoặc đẩy lỗi sang retry)

    #    b. Báo verify: sẽ không còn sự kiện month_done nào nữa.
    #       Verify tự chờ retry bù đủ rồi mới tự kết thúc.
    verify_queue.put(("no_more_months",))

    #    c. Verify tự gửi sentinel cho process workers + retry worker khi
    #       MỌI tháng đã đủ dữ liệu → chỉ cần chờ các luồng kết thúc.
    vf_thread.join()
    for t in pr_threads + [rt_thread]:
        t.join()

    # 6) Tổng kết dataset này
    with summaries_lock:
        summaries[cfg.SHORT_NAME] = dict(stats)

    print("\n" + "=" * 62)
    print(f"🎉 [{cfg.LABEL}] HOÀN TẤT — {cfg.SHORT_NAME}")
    print(f"   Tháng đủ dữ liệu : {stats['months_ready']}/{len(months)} "
          f"| đã xử lý xong: {stats['months_done']}")
    print(f"   Tải mới          : {stats['downloaded']} "
          f"| tái sử dụng raw cũ: {stats['reused_raw']} "
          f"| đã có kết quả (bỏ qua): {stats['skipped_done']}")
    print(f"   Retry thành công : {stats['retried_ok']} "
          f"({stats['retry_attempts']} lần thử, "
          f"lỗi tải ghi nhận: {stats['failed_download']})")
    print(f"   Xử lý mới        : {stats['processed']} "
          f"| đã có (bỏ qua): {stats['already_processed']} "
          f"| lỗi xử lý: {stats['failed_process']}")
    print(f"   Kết quả tại      : {cfg.PROCESSED_DIR}/<tháng>/")
    print("=" * 62)



# --------------------------------------------------------------------------- #
# Aliases kiểu module (thay các import nội bộ của engine gốc khi gộp 1 file)
# --------------------------------------------------------------------------- #
auth = types.SimpleNamespace(
    prompt_token=prompt_token, build_session=build_session,
    looks_like_login_page=looks_like_login_page,
)
cmr = types.SimpleNamespace(
    iter_month_ranges=iter_month_ranges, get_urls_for_month=get_urls_for_month,
    fetch_total_count=fetch_total_count, CMR_BASE_URL=CMR_BASE_URL,
    SEARCH_URL=SEARCH_URL, PAGE_SIZE=PAGE_SIZE,
)
process = types.SimpleNamespace(
    make_output_name=make_output_name, expected_output_path=expected_output_path,
    process_one=process_one, process_worker=process_worker,
)
download = types.SimpleNamespace(
    download_one=download_one, download_worker=download_worker,
)
retry = types.SimpleNamespace(
    backoff_seconds=backoff_seconds, RetryHub=RetryHub, retry_worker=retry_worker,
)
verify = types.SimpleNamespace(verify_worker=verify_worker)
state = types.SimpleNamespace(
    StateBoard=StateBoard, register=register, read_state=read_state,
    count_processed_on_disk=count_processed_on_disk, wipe_dataset=wipe_dataset,
    start_writer=start_writer, stop_writer=stop_writer, default_path=default_path,
)
pipeline = types.SimpleNamespace(run=run)


# ===== main.py =====
"""
main.py — Entrypoint pipeline tải + xử lý dữ liệu NLDAS (FORA & NOAH SONG SONG).

Chạy (từ gốc project):
    .venv/bin/python src/crawl-data/main.py          → hỏi chọn điểm bắt đầu rồi chạy CẢ hai song song
    .venv/bin/python src/crawl-data/main.py fora     → chỉ FORA
    .venv/bin/python src/crawl-data/main.py noah     → chỉ NOAH
    .venv/bin/python src/crawl-data/main.py both     → cả hai song song (giống mặc định)

Trước khi chạy, MỖI dataset được hỏi điểm bắt đầu (dựa trên state_queue.txt của
lần chạy trước + số file processed trên đĩa):
    1. Tiếp tục từ cái cũ   — tải bù tháng gần nhất CHƯA xong, rồi chạy tiếp
    1'. Giữ nguyên — BỎ QUA  — dataset đã xong hết → không đụng gì (mặc định)
    2. Bắt đầu lại từ đầu   — XÓA SẠCH kết quả cũ của dataset đó, tải lại 100%
    3. Bắt đầu từ tháng ... — nhập YYYY-MM, tải lại tháng đó + các tháng tiếp theo
    4. Bỏ qua dataset này   — giữ nguyên mọi thứ kể cả khi đang dở (lần sau vẫn resume)

Trong lúc chạy, trạng thái queue + từng tháng được ghi LIÊN TỤC ra
state_queue.txt (ngắn gốc project) — tắt tiến trình vẫn còn nội dung.

Mỗi dataset có riêng: 2 luồng tải + 2 luồng xử lý + 1 luồng retry + 1 luồng
kiểm tra thiếu. Token hỏi MỘT LẦN, dùng chung.
"""

import os
import sys
import threading
import types



DATASETS = {
    "fora": fora_cfg,
    "noah": noah_cfg,
}


def copy_config(cfg, start: str):
    """Bản sao config (module) với START bị ghi đè bởi điểm resume."""
    ns = types.SimpleNamespace(
        **{k: v for k, v in vars(cfg).items() if not k.startswith("__")})
    ns.START = start
    return ns


def ask_resume(cfg) -> types.SimpleNamespace | None:
    """
    Hỏi điểm bắt đầu cho 1 dataset. Trả về config bản sao với START đã ghi đè,
    hoặc None nếu chọn 'bỏ qua — giữ nguyên kết quả cũ' (không đụng gì).
    Nếu chọn 'bắt đầu lại từ đầu' → xóa sạch processed + raw của dataset đó.
    """
    label = cfg.LABEL
    st = state.read_state().get(label)
    disk_files = state.count_processed_on_disk(cfg.PROCESSED_DIR)

    # Chỉ tin resume khi nó còn nằm trong range config (state có thể của range cũ)
    resume = None
    if st and st.get("resume"):
        if cfg.START[:7] <= st["resume"] <= cfg.END[:7]:
            resume = st["resume"]
        else:
            print(f"   ⚠️  State cũ ghi resume {st['resume']} — ngoài range "
                  f"config hiện tại ({cfg.START[:7]} → {cfg.END[:7]}) "
                  f"→ bỏ qua thông tin này")
    done = []
    if st:
        done = [ym for ym, m in st.get("months", {}).items()
                if m["status"] == "DONE" and cfg.START[:7] <= ym <= cfg.END[:7]]
    has_resume = resume is not None
    # resume=None nhưng có tháng DONE → lần trước đã chạy hết những tháng nó theo dõi
    all_done = st is not None and not has_resume and bool(done)

    print("\n" + "─" * 64)
    print(f"📌 {label} — chọn điểm bắt đầu")
    if has_resume:
        m = st["months"].get(resume, {})
        have, urls = m.get("have", 0), m.get("urls", 0)
        detail = f" (đã có {have}/{urls} file)" if urls else ""
        print(f"   Lần chạy trước: xong {len(done)} tháng"
              + (f" ({done[0]} → {done[-1]})" if done else ""))
        print(f"   Tháng chưa xong gần nhất : {resume}{detail}")
    elif all_done:
        print(f"   Lần chạy trước: xong {len(done)} tháng "
              f"({done[0]} → {done[-1]}), không còn tháng nào thiếu")
    else:
        print("   Không tìm thấy trạng thái cũ trong state_queue.txt")
    print(f"   File processed trên đĩa  : {disk_files} file")

    while True:
        if has_resume:
            print("\n   1. Tiếp tục từ cái cũ — tải bù tháng "
                  f"{resume} rồi chạy tiếp → {cfg.END}")
            print(f"   2. Bắt đầu lại từ đầu ({cfg.START}) — "
                  f"XÓA SẠCH kết quả cũ của {label}")
            print("   3. Bắt đầu từ tháng khác (nhập YYYY-MM)")
            print(f"   4. Bỏ qua {label} — giữ nguyên mọi thứ, "
                  f"không chạy dataset này")
            default = "1"
        elif all_done:
            print("\n   1. Giữ nguyên — không còn tháng nào cần tải, "
                  f"BỎ QUA dataset này")
            print(f"   2. Bắt đầu lại từ đầu ({cfg.START}) — "
                  f"XÓA SẠCH kết quả cũ của {label}")
            print("   3. Bắt đầu từ tháng khác (nhập YYYY-MM)")
            default = "1"
        elif disk_files:
            print("\n   1. Giữ nguyên — bỏ qua dataset này, "
                  f"không đụng {disk_files} file processed đang có")
            print(f"   2. Bắt đầu lại từ đầu ({cfg.START}) — "
                  f"XÓA SẠCH kết quả cũ của {label}")
            print("   3. Bắt đầu từ tháng khác (nhập YYYY-MM)")
            default = "1"
        else:
            print(f"\n   1. Bắt đầu từ đầu ({cfg.START}) — "
                  f"XÓA SẠCH kết quả cũ của {label}")
            print("   2. Bắt đầu từ tháng khác (nhập YYYY-MM)")
            default = "1"
        choice = input(f"   Chọn [{default}]: ").strip() or default

        has_any_old = has_resume or all_done or disk_files
        if choice == "1":
            if has_resume:
                return copy_config(cfg, f"{resume}-01")   # giữ kết quả cũ, chạy tiếp
            if has_any_old:
                return None                               # keep: bỏ qua dataset
            state.wipe_dataset(cfg)                       # trống: từ đầu (xóa rác nếu có)
            return copy_config(cfg, cfg.START)
        if choice == "2":
            if has_any_old:
                state.wipe_dataset(cfg)                   # XÓA SẠCH
                print(f"   🗑️  Đã xóa sạch processed + raw của {label}")
                return copy_config(cfg, cfg.START)
            return ask_start_month(cfg)                   # trống: nhập tháng
        if choice == "3" and has_any_old:
            return ask_start_month(cfg)
        if choice == "4" and has_resume:
            return None                                   # keep: bỏ qua dataset
        print("   ⚠️  Lựa chọn không hợp lệ, chọn lại.")


def ask_start_month(cfg) -> types.SimpleNamespace:
    """Nhập YYYY-MM, kiểm tra nằm trong RANGE, trả về config với START đó."""
    while True:
        raw = input(f"   Nhập tháng bắt đầu (YYYY-MM, "
                    f"{cfg.START[:7]} → {cfg.END[:7]}): ").strip()
        ym = raw.replace("/", "-").strip()
        parts = ym.split("-")
        try:
            if len(parts) != 2 or not all(p.isdigit() for p in parts):
                raise ValueError
            y, m = int(parts[0]), int(parts[1])
            if not (1 <= m <= 12):
                raise ValueError
            ym = f"{y:04d}-{m:02d}"
            if not (cfg.START[:7] <= ym <= cfg.END[:7]):
                print(f"   ⚠️  Tháng phải trong khoảng {cfg.START[:7]} → {cfg.END[:7]}")
                continue
            return copy_config(cfg, f"{ym}-01")
        except ValueError:
            print("   ⚠️  Định dạng phải là YYYY-MM (vd: 2021-03)")


def main():
    key = sys.argv[1].lower() if len(sys.argv) > 1 else "both"

    if key == "both":
        selected = [DATASETS["fora"], DATASETS["noah"]]
        mode = "FORA + NOAH (song song)"
    elif key in DATASETS:
        selected = [DATASETS[key]]
        mode = f"{key.upper()} (đơn lẻ)"
    else:
        sys.exit(f"!! Dataset không hợp lệ: {key!r}. "
                 f"Dùng 'fora', 'noah', 'both' hoặc bỏ trống (cả hai).")

    # Xác thực MỘT LẦN, dùng chung session cho mọi dataset
    session = auth.build_session(auth.prompt_token())

    # Menu resume RIÊNG TỪNG dataset (None = người dùng chọn bỏ qua dataset đó)
    run_cfgs, skipped = [], []
    for cfg in selected:
        c = ask_resume(cfg)
        if c is None:
            skipped.append(cfg.LABEL)
        else:
            run_cfgs.append(c)

    if not run_cfgs:
        print("\n⏭️  Các dataset được chọn đều được GIỮ NGUYÊN (bỏ qua) — "
              "không có gì để chạy.")
        print("   Muốn soát thiếu file mà không tải gì: "
              ".venv/bin/python src/crawl-data/final_check.py")
        return

    # Bật writer ghi state_queue.txt liên tục
    state.start_writer()

    print(f"\n🚀 Chạy pipeline: {mode}")
    for label in skipped:
        print(f"   [{label}] ⏭️  BỎ QUA — giữ nguyên kết quả cũ")
    for c in run_cfgs:
        print(f"   [{c.LABEL}] từ {c.START[:7]} → {c.END[:7]} | "
              f"{c.DOWNLOAD_WORKERS} tải + {c.PROCESS_WORKERS} xử lý + 1 retry + 1 kiểm tra")

    summaries = {}
    summaries_lock = threading.Lock()

    # Mỗi dataset 1 thread điều phối riêng → FORA và NOAH chạy song song
    threads = [
        threading.Thread(
            target=pipeline.run, args=(cfg, session, summaries, summaries_lock),
            name=f"pipe-{cfg.LABEL}", daemon=True,
        )
        for cfg in run_cfgs
    ]
    try:
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    finally:
        # Ép ghi lần cuối: state_queue.txt luôn còn nội dung sau khi tắt
        state.stop_writer()

    # Tổng kết chung
    print("\n" + "#" * 62)
    print("🏁 TỔNG KẾT TOÀN BỘ")
    for short_name, s in summaries.items():
        print(f"   {short_name:20s} — tải {s['downloaded']} "
              f"(+retry {s['retried_ok']}, +tái dùng {s['reused_raw']}, "
              f"+bỏ qua {s['skipped_done']}) | "
              f"xử lý {s['processed']} (bỏ qua {s['already_processed']}) | "
              f"lỗi: tải {s['failed_download']}, xử lý {s['failed_process']}")
        print(f"   Trạng thái chi tiết: {state.default_path()}")
    if skipped:
        print(f"   ⏭️  Bỏ qua (giữ nguyên kết quả cũ): {', '.join(skipped)}")
    print("#" * 62)


if __name__ == "__main__":
    main()
