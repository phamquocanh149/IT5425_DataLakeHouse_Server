# Dagster code location — medallion + serving + warehouse

Code location: `src/climate_platform/orchestration/definitions.py` (loads
`orchestration/serving.py` and `orchestration/warehouse.py`). `dagster-code` runs it via gRPC;
the webserver/daemon read `workspace.yaml` and persist run history under `dagster-home`.

## Assets

| group | assets | notes |
|---|---|---|
| `{source}` | `{source}_bronze` (AssetSpec) | external: immutable Client uploads |
| `{source}` | `{source}_medallion` → `{source}_silver`, `{source}_gold` | medallion publish to MinIO |
| `serving` | `serving_catalog`, `serving_grid` | shared prerequisites (no medallion dep) |
| `serving` | `serving_feeds_{nldas,noaa,usdm,usgs}` | deps on `{source}_silver`/`{source}_gold` + grid + catalog |
| `warehouse` | `warehouse_gold` | deps on every `{source}_gold`; merges Gold → weekly warehouse, publishes to `climate-warehouse` |

## Input source (decision A)

Serving and warehouse assets read the **local medallion cache**
(`MEDALLION_PUBLISH_CACHE_ROOT`, Compose: `/worker-cache`, volume `medallion-cache`) — the same
Silver/Gold the publisher fast path reads. No S3 download and no raw Bronze at request time.
Resolution lives in `src/climate_platform/serving/inputs.py` (serving) and
`src/climate_platform/datamart/cache.py` (warehouse). The warehouse working copy is written to
`WAREHOUSE_OUTPUT_DIR` (Compose: `/worker-cache/warehouse`), not the ephemeral `BASE_DIR/warehouse`.

## Hybrid vs Dagster-only

- **Hybrid (default):** the publisher hook (`serving/trigger.py::maybe_refresh`) is the fast
  path; the Dagster serving assets are the reconciler/backstop. Both call the same
  `refresh_source`/`maybe_refresh`.
- **Dagster-only:** set `SERVING_AUTO_REFRESH=false` so publishers stop touching serving and the
  `serving_publish_all` schedule is the only builder.

## Jobs and schedule

| job | selection | use |
|---|---|---|
| `medallion_publish_all`, `medallion_publish_{source}` | medallion | 30-minute `publish_schedule` |
| `serving_publish_all` | serving only | `serving_schedule` minutes `2-59/30` (skips unchanged input) |
| `serving_publish_{source}` | one source's serving | manual per-source rebuild |
| `serving_backfill_all` | medallion + serving | manual/backfill; set `config.force=true` to rebuild |
| `warehouse_publish_all` | warehouse only | `warehouse_schedule` minutes `4-59/30` (waits/skips) |
| `warehouse_backfill_all` | medallion + serving + warehouse | manual/backfill; set `config.force=true` to rebuild |

Serving and warehouse assets use non-data `deps=`, so a serving/warehouse-only job does **not**
re-run the medallion.

## Warehouse (Gold → `climate-warehouse`)

`warehouse_gold` calls `climate_platform.datamart` to join NLDAS/NOAA/USDM/USGS Gold into one
weekly `(week_date, grid_id)` table, writing `gold_merged.{csv,parquet,manifest.json}`, then
uploads an immutable snapshot to `snapshots/gold_merged/build=<utc>/` (data first, manifest last)
and flips `snapshots/gold_merged/current.json` with
`src/climate_platform/datamart/publish.py`. It behaves as a reconciler:

- **WAITING** while any source is missing from the cache or the sources do not share the same
  Tuesday weeks (`strict`); the run succeeds with metadata, so the schedule does not fail.
- **SKIPPED** when the `(path, size, mtime-ns)` fingerprint of the four roots matches the last
  successful build and its snapshot was published.
- Build runs under the non-blocking `.warehouse-build.lock`; concurrent schedule runs return
  **BUSY** and rely on retries. S3 upload errors are not swallowed (Dagster retries them).

The medallion publish user must hold Get/Put on the warehouse bucket (`scripts/ops/minio-init.sh`).
The CLI equivalent is `climate-datamart-build` (`--allow-missing-weeks` builds the intersection
instead of waiting for a common calendar).

## Idempotency, locking and zero-downtime

- Fingerprint `(path, size, mtime-ns)` compared to `_build_state.json`; unchanged input → skip,
  no swap.
- `versioned_build` holds `.serving-build.lock` for the whole build+swap: one serving builder at a
  time. Serving jobs use `in_process_executor` so their steps run sequentially and never contend
  on that non-blocking lock; cross-run overlap (e.g. a publisher hook) relies on the asset retry.
  Medallion locks (cache `<source>/publish.lock`, `medallion.lock`, `.pipeline.lock`) are
  independent; ordering is medallion → serving, and serving-only runs hold only the serving lock.
- Each build writes `versions/<id>`, verifies, then swaps `current` with `os.replace`; the API
  resolves `current` once per request, so `/api/*` never sees a mixed tree.
- Serving is written to `settings.serving_path` (`/storage/data_lake/serving`), the `serving`
  volume the API reads.

## NLDAS hourly scope

`serving_feeds_nldas` builds the `nldas_hourly` feed only when the cache already has NLDAS
hourly Silver. The `nldas/hourly/.../cells.parquet` spatial table and the
Bronze `.nc` → Silver `hourly-silver` step (needs `xarray`/`netCDF4`) are out of scope here.