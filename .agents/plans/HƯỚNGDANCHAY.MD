## 1. Chạy project trên máy hiện tại (macOS / zsh)

Tôi đã kiểm tra: `.env` hiện có đủ 8 biến bắt buộc và pass validate; image `noname12346767/my-minio:latest` + `noname12346767/mc-allos:latest` đã có local nên `MINIO_PULL_POLICY=never` là đúng. Compose project hiện tại tên `it5425_datalakehouse_server`, volume sẽ có prefix này (không phải `climate-platform_` như tài liệu cũ).

```zsh
cd /Users/phong/hust-bai-tap-or-code/QTDL-TQH/IT5425_DataLakeHouse_Server

docker compose config --quiet
docker compose up -d --build --wait --wait-timeout 120
docker compose ps -a
curl -fsS http://127.0.0.1:8000/readyz && echo
curl -fsS http://127.0.0.1:8000/livez && echo
```

Nếu chỉ cần API + MinIO (chưa cần Dagster):

```zsh
docker compose up -d --build --wait api minio minio-init
```

Kỳ vọng: `api` healthy, `minio` healthy, `minio-init` Exited 0. Truy cập:

- API: http://127.0.0.1:8000/docs
- MinIO Console: http://127.0.0.1:9001
- Dagster: http://127.0.0.1:3000

Xem log / dừng:

```zsh
docker compose logs --tail=150 api minio minio-init
docker compose stop          # giữ nguyên data
docker compose start
docker compose down          # xóa container/network, GIỮ volume
```

Lưu ý: repo này không còn chạy Portal UI trong compose; phần frontend đã migrate sang repo khác, nên đừng chờ `http://127.0.0.1:8010/portal/`.

---

## 2. Hướng dẫn cho người dùng cũ: dọn container / cache / data

Nguyên tắc an toàn:

- Backup trước nếu còn dữ liệu cần giữ.
- **Không** dùng `docker compose down -v`, `docker volume prune`, `docker system prune -a`.
- Chỉ xóa đúng container/volume của project climate cũ; không đụng project khác.
- Trên máy này, các container `my-nest-solid-*` thuộc project `/Users/phong/project_flutter/my-nest-solid` — **không phải** project climate, tuyệt đối không xóa.

### Bước 1 — Xác định project cũ

```zsh
docker compose ls -a
docker ps -a --format '{{.Names}}\t{{.Label "com.docker.compose.project"}}\t{{.Image}}\t{{.Status}}'
docker volume ls
docker network ls
```

Kiểm tra kỹ label `com.docker.compose.project` trước khi xóa.

### Bước 2 — Backup nếu cần

Backup volume MinIO cũ (ví dụ project cũ là `ten-project-cu`):

```zsh
mkdir -p .agents/temp/backup
docker run --rm \
  -v ten-project-cu_minio-data:/data:ro \
  -v "$PWD/.agents/temp/backup":/backup \
  alpine sh -c 'tar czf /backup/minio-data-cu.tgz -C /data .'
```

SQLite phải backup bằng `.backup()` hoặc dừng writer, không copy DB đang ghi bỏ WAL. Xem `docs/MINIO_OPERATIONS.md`.

### Bước 3 — Dừng và xóa container/network cũ (giữ volume)

```zsh
docker compose -p ten-project-cu down --remove-orphans
```

Nếu không còn file compose cũ:

```zsh
docker rm -f <ten-container-cu>
docker network rm ten-project-cu_default
```

### Bước 4 — Reset data (chỉ dev/test, dữ liệu tái tạo được)

```zsh
PROJECT=$(docker compose config --format json | python3 -c 'import sys,json;print(json.load(sys.stdin)["name"])')
docker volume ls --format '{{.Name}}' | grep "^${PROJECT}_"

docker compose down
docker volume rm \
  "${PROJECT}_minio-data" \
  "${PROJECT}_registry" \
  "${PROJECT}_serving" \
  "${PROJECT}_medallion-cache" \
  "${PROJECT}_bronze" \
  "${PROJECT}_dagster-home"
```

Sau đó `minio-init` sẽ tạo lại 5 bucket private + versioning: `climate-bronze`, `climate-silver`, `climate-gold`, `climate-warehouse`, `climate-serving`.

### Bước 5 — Xóa image/build cache cũ (tùy chọn)

```zsh
# Chỉ xóa tag cũ, không xóa 2 image mới đang dùng
docker image rm noname12346767/my-minio:RELEASE.2025-10-15
docker image rm noname12346767/my-minio-client:local-arm64

docker builder prune -f
docker image prune -f        # chỉ dangling image
```

Không dùng `docker image prune -a` vì sẽ xóa image của project khác.

### Bước 6 — Xóa data/cache local (khi chạy native, không Docker)

```zsh
rm -rf data_lake/bronze/* data_lake/silver/* data_lake/gold/* \
       data_lake/serving/* data_lake/temp/*
rm -f metadata/*.sqlite3 metadata/*.sqlite3-wal metadata/*.sqlite3-shm
find warehouse -mindepth 1 ! -name .gitkeep -delete
rm -rf .pytest_cache .test-runs
find . -type d -name __pycache__ -prune -exec rm -rf {} +
```

Giữ lại `.env`, `.agents/temp` (chỉ dọn nội dung nếu cần), và không sửa/xóa `frontend/` theo quy ước repo.

### Bước 7 — Chạy lại và kiểm tra

```zsh
docker compose up -d --build --wait --wait-timeout 120
docker compose ps -a
docker compose logs --tail=80 minio-init
```

Log `minio-init` phải có dòng:

```text
Five private versioned buckets (incl. climate-serving), Bronze ingestion and medallion publish identities ready
```

Sau đó ingest lại dữ liệu từ Client/script nguồn, rồi build lại serving theo `docs/BUCKET_LAYOUT_V2.md` mục 5.

---

## 3. Lưu ý cấu hình cho người cũ

`.env` phải có đủ **8 biến** (README cũ ghi 6, nhưng compose mới yêu cầu thêm 2 biến medallion):

```dotenv
COLLECTOR_API_KEY=
ADMIN_API_KEY=
MINIO_ROOT_USER=
MINIO_ROOT_PASSWORD=
S3_ACCESS_KEY=
S3_SECRET_KEY=
MEDALLION_S3_ACCESS_KEY=
MEDALLION_S3_SECRET_KEY=
```

Điều kiện bắt buộc:

- `MEDALLION_S3_ACCESS_KEY` khác `S3_ACCESS_KEY` và khác `MINIO_ROOT_USER`.
- `MEDALLION_S3_SECRET_KEY` dài 8–40 ký tự và khác `MINIO_ROOT_PASSWORD`.
- Dev local: dùng image local + `MINIO_PULL_POLICY=never`.
- Release: pin `MINIO_IMAGE` / `MINIO_MC_IMAGE` theo `@sha256:` như `docs/security.md`.
- Không commit `.env`; không log/chia sẻ secret.