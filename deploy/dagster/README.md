# Dagster code location — medallion + serving

Code location: `src/climate_platform/orchestration/definitions.py` (loads
`orchestration/serving.py` for the serving layer). `dagster-code` runs it via gRPC; the
webserver/daemon read `workspace.yaml` and persist run history under `dagster-home`.

## Assets

| group | assets | notes |
|---|---|---|
| `{source}` | `{source}_bronze` (AssetSpec) | external: immutable Client uploads |
| `{source}` | `{source}_medallion` → `{source}_silver`, `{source}_gold` | medallion publish to MinIO |
| `serving` | `serving_catalog`, `serving_grid` | shared prerequisites (no medallion dep) |
| `serving` | `serving_feeds_{nldas,noaa,usdm,usgs}` | deps on `{source}_silver`/`{source}_gold` + grid + catalog |

## Input source (decision A)

Serving assets read the **local medallion cache** (`MEDALLION_PUBLISH_CACHE_ROOT`, Compose:
`/worker-cache`, volume `medallion-cache`) — the same Silver/Gold the publisher fast path reads.
No S3 download and no raw Bronze at request time. Resolution lives in
`src/climate_platform/serving/inputs.py`.

## Hybrid vs Dagster-only

- **Hybrid (default):** the publisher hook (`serving/trigger.py::maybe_refresh`) is the fast
  path; the Dagster serving assets are the reconciler/backstop. Both call the same
  `refresh_source`/`maybe_refresh`.
- **Dagster-only:** set `SERVING_AUTO_REFRESH=false` so publishers stop touching serving and the
  `serving_publish_all` schedule is the only builder.

## Jobs and schedule

| job | selection | use |
|---|---|---|
| `medallion_publish_all`, `medallion_publish_{source}` | medallion | 5-minute `publish_schedule` |
| `serving_publish_all` | serving only | `serving_schedule` minutes `2-57/5` (skips unchanged input) |
| `serving_publish_{source}` | one source's serving | manual per-source rebuild |
| `serving_backfill_all` | medallion + serving | manual/backfill; set `config.force=true` to rebuild |

Serving assets use non-data `deps=`, so a serving-only job does **not** re-run the medallion.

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