# API contract — Stage 1 baseline / Stage 2 fixes

## Endpoints

`GET /livez`: public process liveness; HTTP 200 `{ "status": "ok", "service": "climate-data-server" }`.

`GET /readyz` (also `/health` for compatibility): public dependency readiness;
HTTP 200 with `status=ok` or HTTP 503 with `status=unavailable`. Cached for 3 seconds.

Protected routes accept `X-API-Key: key_id.secret`; hashed records support expiry,
revocation and overlapping rotation. Legacy credentials remain available only in
migration mode. Rate/quota exhaustion returns 429 with Retry-After. See
[security and migration](security.md).
`GET /openapi.json`: FastAPI schema, kh?ng b?t bu?c d?ng ?? g?i file.

`POST /upload`: header `X-API-Key`, multipart:

| Field | Required | ? ngh?a |
|---|---|---|
| file | C? | File raw kh?ng r?ng, m?c ??nh <=20 MiB |
| source | C? | usdm/noaa/usgs/nldas |
| source_date | C? | YYYY-MM-DD |
| dataset_key | Kh?ng | Stable product/station/indicator key, <=512 k? t?, kh?ng control chars |

Thi?u dataset_key th? d?ng basename filename g?c; field tr?ng ???c FastAPI xem nh? thi?u.
Kh?ng d?ng dataset_key ho?c filename ?? ?i?u khi?n ???ng d?n raw. Kh?ng g?i client_id;
Server l?y identity t? key. Collector m?i g?i dataset_key r? r?ng, field c? gi? nguy?n.

HTTP 200:

```json
{
  "status": "VERIFIED",
  "message": "Bronze and registry committed",
  "metadata": {
    "file_id": "file_<id>",
    "client_id": "collector01",
    "source": "usdm",
    "source_date": "2021-06-22",
    "dataset_key": "usdm/demo",
    "original_filename": "sample.csv",
    "stored_path": "data_lake/bronze/usdm/sha256=<hash>/payload",
    "sha256": "<64 hexadecimal characters>",
    "size_bytes": 78,
    "received_at": "<UTC timestamp>",
    "status": "VERIFIED",
    "revision": 1,
    "previous_file_id": null,
    "is_current": true,
    "error_message": null
  }
}
```

Response duplicate c? top-level `status=DUPLICATE`, c?ng file_id c?a logical observation
?? t?n t?i; metadata.status v?n VERIFIED. Retry revision c? c? is_current=false,
kh?ng thay ??i current. N?i dung kh?c tr?n c?ng source/date/key t?o revision m?i.
C?ng hash kh?c ng?y/source/key t?o observation m?i nh?ng c? th? d?ng chung blob.
N?u dataset thu?c identity kh?c, tr? 403, kh?ng tr? metadata qua ???ng duplicate.

`GET /uploads`: X-API-Key, optional query source; response list metadata gi? ??nh d?ng
c?. Collector ch? xem c?a m?nh v? ngu?n ???c cho ph?p; Admin xem t?t c?, g?m MISSING,
CORRUPT sau reconciliation. H? tr? ph?n trang b?ng `?limit=` (1-500) v? `?offset=` (>=0),
s?p x?p m?i nh?t tr??c. B? `limit` th? tr? to?n b? danh s?ch nh? tr??c (t??ng th?ch
ng??c). T?ng s? b?n ghi kh?p b? l?c lu?n tr? trong header `X-Total-Count`.

## Errors v? retry

| HTTP | H?nh vi |
|---|---|
| 400 | Source/date/dataset/file sai, file r?ng; kh?ng retry |
| 401 | Key thi?u/sai; kh?ng retry |
| 403 | Key h?p l? nh?ng kh?ng c? quy?n; kh?ng retry |
| 413 | V??t file-size limit; kh?ng retry |
| 422 | Multipart/validation thi?u field; kh?ng retry |
| 503 | Content ?ang c?n reconciliation; retry gi?i h?n, sau ?? c?n ng??i v?n h?nh |
| 500 | L?i storage/database b?t ng?; kh?ng c? VERIFIED, Client retry gi?i h?n |

Client c?n retry network/timeout/408/429/502/504 theo budget. HTTP 409 kh?ng ph?i
success ho?c duplicate contract. Retry m?t logical identity ???c unique constraint
b?o v?. Kh?ng t?o endpoint /register, /verify ho?c /ingest.

## Migration compatibility

Client Phase 1 g?i ba field v?n d?ng ???c v?i Collector key m?i. Metadata response
ch? th?m field, status v? endpoint kh?ng ??i. Legacy key ch? b?t c? ch? ??ch b?ng
ENABLE_LEGACY_KEYS; kh?ng b?t t? ??ng. T?n file kh?c nay m?c ??nh l? dataset kh?c:
mu?n dedup qua filename kh?c ph?i g?i c?ng dataset_key ?n ??nh.

JSON l?ch s? ???c migrate ri?ng, gi? client_id v? ???ng d?n raw g?c. N?u metadata c?
ch? c?n t?n ?? sanitize, kh?ng th? suy ra t?n unsanitized: fallback dataset_key d?ng
original_filename l?u trong JSON. C?n g?i key ?? khi mu?n nh?m ??ng observation c?,
v? d?ng identity/quy?n ph? h?p; kh?ng t? ??i ownership l?ch s?.

## Stage 2 compatibility: registry contention

The upload/list paths, multipart fields and VERIFIED/DUPLICATE response contract
are unchanged. Schema migration now runs at Server startup, not per request.
S3 publication and GET verification run outside registry transactions; commit
re-checks ownership, observation hash and revision. Speculative objects may remain
as orphans after a race or failed commit; operators reconcile them without deletion.

SQLite busy/locked errors during registry operations return **503** with
`Retry-After: 1`; exhausted optimistic revision retries also return 503 with that
header. The default registry busy timeout is 0.5s (SQLITE_BUSY_TIMEOUT_SECONDS).
The current Client retries 503 using its existing bounded backoff and persisted
attempt budget; parsing Retry-After remains a separate TODO. Do not claim that
header handling is implemented on the Client. Other unexpected DB failures can
still return 500; neither path acknowledges an uncommitted observation.

S3 metadata includes nullable s3_bucket, s3_object_key and s3_version_id. For new
S3 uploads stored_path is an s3:// URI; migrated legacy records can keep a local
stored_path with separate S3 mapping. The local path in the historical example
above is not the sole storage representation.

## Monitoring dashboard API `/api/*` (bucket layout v2)

The dashboard (`TQH-An-Visualize/G7-QLDL/BTL/monitor-ui`) does not read object storage directly;
it calls these read-only endpoints. Data comes from the local serving tree (`settings.serving_path`,
a Docker volume shared with the Dagster workers); alerts come from the mutable ledger
`metadata/monitor.sqlite3`. State (`status.now`, `stream`) is runtime, never an object.

| Method | Endpoint | Source |
|---|---|---|
| GET | `/api/catalog` | `serving/catalog/<v>/catalog.json` (nested `datasets[].feeds[].features`, `regions`, `levels`, `zones`) |
| GET | `/api/batches?feedId=&from=&to=&limit=` | `serving/feeds/<feed>/{slots,features,zones}`; omit `feedId` for every feed (`limit` per feed) |
| GET | `/api/status` | latest slot per feed + cadence (`{now, feeds, running, nextSlot}`) |
| GET | `/api/spatial?at=` | `serving/nldas/hourly/date=/hour=/cells.parquet` + `serving/usgs/stations` |
| GET | `/api/usdm/history?weeks=` | `serving/usdm/history/year=*` (`[{slot, weekDate, levels}]`) |
| GET | `/api/regions/{id}/outlook` | last N hourly serving cells + `fc` from `serving/forecast/drought/regions.parquet` when built |
| GET | `/api/forecast/drought?at=&week=&region=&state=&limit=` | cell-level `t+1` USDM drought Random Forest forecast (`serving/forecast/drought/cells.parquet`), selected **as-of the dashboard time** (`at` epoch ms UTC, or `week=YYYY-MM-DD`); echoes `requestedWeek/asOfWeek/targetWeek/inRange/selection` |
| GET | `/api/forecast/drought/regions?at=&week=` | region-level `t+1` drought forecast summaries (`serving/forecast/drought/regions.parquet`) for the same as-of week selection |
| GET | `/api/forecast/drought/model` | active pre-trained Random Forest checkpoint metadata, hyperparameters & per-source feature importances (`serving/forecast/drought/meta.json`) |
| GET | `/api/outliers?feedId=&from=&to=&feature=&threshold=&limit=` | precomputed feature z-scores + `hot_cells` (`OUTLIER` DTOs with `hotCells` + `where`) |
| GET | `/api/alerts?status=&from=&to=&at=&limit=&offset=` | `metadata/monitor.sqlite3`; `from`/`to` are an epoch-ms **data-time** window (span overlap, same window as `/api/batches`); `at` is an as-of cutoff (epoch ms) that hides alerts whose data has not arrived yet and clips a grouped alert to the slots `≤ at`; `limit` ≤ 20000, `offset` pages |
| POST | `/api/alerts` | create an alert (ledger) |
| POST | `/api/alerts/{id}/ack` | set status `ack` |
| POST | `/api/alerts/{id}/resolve` body `{note}` | set status `resolved` + note |
| GET | `/api/incidents` | injectable targets (`feeds` → `features`) + anomaly `types` + active injections (`{feeds, types, active, activeList, alerts, hasLive}`) |
| POST | `/api/incidents/inject` body `{feedId, featureId, type, region?, slot?}` | fabricate an abnormal batch from the latest real batch of that feed/feature (or at an explicit `slot`), detect it, and serve it as an in-memory overlay |
| POST | `/api/incidents/clear` body `{id?}` | remove one injected incident by id, or every incident when omitted |
| GET (SSE) | `/api/stream` | `data: {"type": "tick|reset|alert|alertUpdate", ...}` |

`/api/*` is enabled when `ENABLE_MONITOR=True` (default). It is not behind the ingestion
API-key middleware; keep the loopback binding / edge TLS as for the rest of the deployment.
`MONITOR_CORS_ORIGIN_REGEX` (default loopback `http(s)://localhost|127.0.0.1`, any port)
lets the static `monitor-ui` call `/api/*` cross-origin; set it empty to disable CORS.

**Parquet dependency.** `/api/batches|status|spatial|usdm/history|outlook` read Parquet and
require `pandas`+`pyarrow`; the API image installs `requirements-serving.txt` so they do not
return 503. `/api/catalog` (JSON) and `/api/alerts` (SQLite) work with the lean stack.

**Errors.** A missing Parquet stack degrades to HTTP **503** (not a crash). Unknown alert ids
return **404**; invalid alert transitions/payloads return **400**.

### Batch/alert shape

`Batch.features[featureId] = {mean, mu, sd, nullRate, z, min, max, byZone, hotCells}`;
`byZone[zoneId] = [value, expected, sd]`. Alerts expose `type`, `runbookId`, `severity`,
`datasetId`, `feedId`, `featureId`, `region`, `slot`, `lastSlot`, `batchIds`, `count`,
`firstAt`, `lastAt`, `message`, `detail`, `status`, `note`. `firstAt`/`lastAt` are epoch-ms
**data** times (the first/last serving slot behind the alert), so they line up with the
`/api/batches` log; the wall-clock scan time is kept in `createdAt`/`updatedAt`. `count` is the
number of **distinct** batches behind the alert: a re-scan is idempotent (it does not inflate the
count) and grouping uses the data-slot window, so a gap larger than 2×cadence opens a new alert.
A scan also **ages out** an open alert that has not recurred within 2×cadence of the feed's newest
slot (status becomes `resolved`; the row and its de-dup tokens are kept), so the open list tracks
the current state instead of accumulating the whole history. The optional `at` cutoff (epoch ms,
same "dashboard time" param as `/api/spatial` and `/api/forecast/drought`) makes the list match the
simulated clock: alerts whose `slot`/`firstAt` is after `at` are dropped, and an alert that spans
past `at` is clipped so `lastSlot`/`lastAt`/`count` only cover the slots `≤ at`. Without `at` the
list is unchanged. The 14 detection rules
(`MISSING_BATCH`, `LATE_BATCH`, `LOW_COMPLETENESS`, `REGION_OUTAGE`, `NULL_SPIKE`,
`OUT_OF_RANGE`, `OUTLIER`, `UNIT_SHIFT`, `FLATLINE`, `DUPLICATE_BATCH`, `SCHEMA_DRIFT`,
`DERIVED_MISMATCH`, `LABEL_JUMP`, `EARLY_WARNING`) live in
`src/climate_platform/modules/monitor/rules.py`.

### Building serving

See `docs/BUCKET_LAYOUT_V2.md`. `scripts/process_data/serving/build_serving.py` subcommands:
`catalog`, `grid`, `hourly-silver`, `usdm`, `nldas-hourly`, `feeds`, `alerts`, `all`.

### Synthetic incident injection (`/api/incidents/*`)

There are no prebuilt scenario files. The dashboard calls `GET /api/incidents` to list
`feeds` (each with `features`) and anomaly `types`, then `POST /api/incidents/inject` with
`{feedId, featureId, type, region?, slot?}`. The backend
(`src/climate_platform/modules/monitor/inject.py`) fabricates an abnormal **next slot** by
perturbing the latest real batch for that feature, runs the real `rules.py` detector on the
fabricated rows in memory, and serves the result as an overlay:

- `slot` (epoch ms, optional) pins the fabricated batch to an explicit slot instead of
  `latest real slot + one cadence`. The time-travel dashboard passes the next slot of its own
  simulated clock so the fault lands on the point about to arrive and appears when the user
  advances the clock. Because the serving log spans the whole dataset while the demo clock
  travels inside it, that target slot usually already has a real batch; the synthetic row
  therefore **replaces the live row for that exact slot** (`source="synthetic"` wins on
  overlap) while every other live row is untouched.

- `OUTLIER`, `UNIT_SHIFT`, `OUT_OF_RANGE`, `NULL_SPIKE`, `FLATLINE` perturb the feature value
  (FLATLINE only for features declared `flat=true`).
- `LATE_BATCH`, `LOW_COMPLETENESS`, `REGION_OUTAGE`, `SCHEMA_DRIFT`, `DUPLICATE_BATCH` change
  slot metadata only.
- While an injection is active, `/api/batches` and `/api/outliers` merge the synthetic rows
  (`source="synthetic"`) with live crawled rows (`source="live"`), and `/api/alerts` returns the
  detected alerts from an in-memory ledger. `data_lake/serving` and `metadata/monitor.sqlite3`
  are never touched. `POST /api/incidents/clear` removes one (by `id`) or every injection.

The monitor-ui freezes its simulation clock while the inject request is in flight and resumes
when the response arrives, so a slow fabrication never lets the clock drift past the new slot.
