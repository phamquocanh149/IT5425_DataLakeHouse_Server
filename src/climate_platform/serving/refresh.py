"""Refresh dashboard serving feeds from freshly built medallion products.

One job: rebuild the serving feeds (and their alerts) straight from a source's Silver/Gold
outputs, without running the full serving CLI. Builds are **versioned by default**: the result
lands in a new ``versions/<id>`` snapshot that is atomically swapped into ``current``, so
``/api/*`` keeps serving the previous version until the new one verifies. Set ``versioned=False``
only for isolated tests or a deliberate in-place build.

Per-source inputs (run/layer directories, not the whole medallion root):

- ``noaa``  — ``silver_root/climate_daily.parquet`` + ``gold_root/climate_weekly.parquet``
- ``usgs``  — ``gold_run`` (``grid_weekly``), ``silver_run``/``weekly_run`` for gages/stations
- ``nldas`` — weekly wide Gold ``gold_root/<PRODUCT>/year=*/data.parquet`` (falls back to the
  legacy hourly ``silver_root/hourly/product=*/date=*/hour=*/data.parquet``)
- ``usdm``  — ``usdmfinal`` CSV (rebuilt into ``usdm/history``), else the seeded history is used

Every spatial feed gets ``dir:*``/``rg:*`` zones from the annotated grid and ``lv:*`` zones from
the USDM weekly levels in ``usdm/history`` (so NLDAS/USGS/NLDAS-2 features are filterable by USDM
drought level too, not just the USDM feed).
"""

from __future__ import annotations

import shutil
from pathlib import Path

from climate_platform.config import settings


def empty_grid():
    """Grid-shaped empty frame for global feeds that carry no spatial zones."""
    from climate_platform.serving.parquet_io import _require_pandas

    pd = _require_pandas()
    return pd.DataFrame(columns=["cell_id", "region", "dir", "lon", "lat", "state"])


def _load_grid(root):
    """Read ``grid/reference.parquet`` as a frame, or an empty grid when it is absent."""
    from climate_platform.serving.parquet_io import _require_pandas, read_rows

    path = Path(root) / "grid" / "reference.parquet"
    if path.is_file():
        rows = read_rows(path)
        if rows:
            return _require_pandas().DataFrame(rows)
    return empty_grid()


def _grid_path(root) -> Path:
    return Path(root) / "grid" / "reference.parquet"


def refresh_source(
    source: str,
    *,
    serving_dir=None,
    silver_root=None,
    gold_root=None,
    silver_run=None,
    gold_run=None,
    weekly_run=None,
    usdmfinal=None,
    versioned: bool | None = None,
    build_id: str | None = None,
    keep: int | None = None,
    log=print,
) -> dict:
    """Rebuild one source's serving artifacts, versioned + atomically swapped by default."""
    versioned = settings.SERVING_VERSIONING if versioned is None else versioned
    inputs = {
        "silver_root": silver_root,
        "gold_root": gold_root,
        "silver_run": silver_run,
        "gold_run": gold_run,
        "weekly_run": weekly_run,
        "usdmfinal": usdmfinal,
    }
    if versioned:
        from climate_platform.serving.publish_version import build_version

        return build_version(
            serving_dir,
            lambda version_dir: _build_source(source, root=version_dir, log=log, **inputs),
            build_id=build_id,
            keep=keep,
            seed=True,
            log=log,
        )
    from climate_platform.serving.paths import serving_root

    return _build_source(source, root=serving_root(serving_dir), log=log, **inputs)


def refresh_noaa(
    *,
    silver_root,
    gold_root,
    serving_dir=None,
    versioned: bool | None = None,
    build_id: str | None = None,
    keep: int | None = None,
    log=print,
) -> dict:
    """Backward-compatible NOAA entry point (see :func:`refresh_source`)."""
    return refresh_source(
        "noaa",
        silver_root=silver_root,
        gold_root=gold_root,
        serving_dir=serving_dir,
        versioned=versioned,
        build_id=build_id,
        keep=keep,
        log=log,
    )


def _build_source(
    source,
    *,
    root,
    silver_root=None,
    gold_root=None,
    silver_run=None,
    gold_run=None,
    weekly_run=None,
    usdmfinal=None,
    log=print,
) -> dict:
    from climate_platform.modules.monitor import rules

    grid = _load_grid(root)
    built: dict = {}
    if source == "noaa":
        built.update(_build_noaa(silver_root, gold_root, root, grid))
    elif source == "usgs":
        built.update(
            _build_usgs(
                gold_run=gold_run,
                silver_run=silver_run,
                weekly_run=weekly_run,
                root=root,
                grid=grid,
                log=log,
            )
        )
    elif source == "nldas":
        built.update(_build_nldas(silver_root, gold_root, root, grid))
    elif source == "usdm":
        built.update(_build_usdm(usdmfinal, root, grid, log=log))
    else:
        raise ValueError(f"Unknown serving source: {source!r}")

    scanned = rules.scan(root=root, feeds=list(built)) if built else {"alerts": 0, "byFeed": {}}
    log(f"[serving] refreshed {source} feeds {sorted(built)}; alerts={scanned.get('alerts', 0)}")
    return {"source": source, "feeds": sorted(built), "alerts": scanned}


def _build_noaa(silver_root, gold_root, root, grid):
    from climate_platform.serving import observations as obs
    from climate_platform.serving.feeds import build_feed_tables

    built = {}
    if silver_root:
        daily = Path(silver_root) / "climate_daily.parquet"
        if daily.is_file():
            frame = obs.noaa_tele_observations(obs.read_table(daily))
            built["noaa_tele"] = build_feed_tables("noaa_tele", frame, grid, root)
    if gold_root:
        weekly = Path(gold_root) / "climate_weekly.parquet"
        if weekly.is_file():
            frame = obs.noaa_enso_observations(obs.read_table(weekly))
            built["noaa_enso"] = build_feed_tables("noaa_enso", frame, grid, root)
    return built


def _build_usgs(*, gold_run, silver_run, weekly_run, root, grid, log):
    from climate_platform.serving import observations as obs
    from climate_platform.serving.feeds import build_feed_tables
    from climate_platform.serving.parquet_io import read_frame_glob

    built = {}
    if gold_run:
        # ``grid_weekly`` is a wide table (48 columns); read only the five the feed needs so
        # the build does not materialise every column across every week of 2020-2022.
        frame = read_frame_glob(gold_run, columns=["grid_id", "week_date", "p7", "p14", "p28"])
        if not frame.empty:
            observations = obs.usgs_frame_observations(frame)
            built["usgs_daily"] = build_feed_tables(
                "usgs_daily", observations, grid, root, levels=_levels_from_root(root)
            )
    if silver_run and weekly_run:
        # The gage layer is best-effort: a station-side problem must not undo a good feed build.
        try:
            from climate_platform.serving.usgs_stations import build_usgs_stations

            build_usgs_stations(
                silver_run=silver_run,
                weekly_run=weekly_run,
                output_root=root,
                grid_path=_grid_path(root),
                log=log,
            )
        except Exception as exc:
            log(f"[serving] usgs stations skipped: {type(exc).__name__}: {exc}")
    return built


def _build_nldas(silver_root, gold_root, root, grid):
    from climate_platform.serving import observations as obs
    from climate_platform.serving.feeds import build_feed_tables

    built = {}
    levels = _levels_from_root(root)
    # Prefer the current weekly wide Gold (``gold/<PRODUCT>/year=*``); fall back to the legacy
    # hourly Silver tree only when no weekly product exists.
    if gold_root:
        frame = obs.nldas_weekly_observations(gold_root)
        if not frame.empty:
            built["nldas_hourly"] = build_feed_tables(
                "nldas_hourly", frame, grid, root, levels=levels
            )
            return built
    if silver_root:
        frame = obs.nldas_hourly_observations(silver_root)
        if not frame.empty:
            built["nldas_hourly"] = build_feed_tables(
                "nldas_hourly", frame, grid, root, levels=levels
            )
    return built


def _usdm_history_source(usdmfinal) -> bool:
    """Whether ``usdmfinal`` carries weekly ``time,grid,drought`` rows, not only a grid reference.

    The products tree (``week_date=*/build=*/*.csv``) and a combined CSV both qualify; the
    ``source/gold/data/usdmfinal.csv`` grid reference (``grid,lon,lat``) does not.
    """
    if not usdmfinal:
        return False
    path = Path(usdmfinal)
    if path.is_dir():
        return any(path.glob("week_date=*"))
    if not path.is_file():
        return False
    try:
        with path.open(encoding="utf-8") as handle:
            header = handle.readline()
    except OSError:
        return False
    columns = {name.strip() for name in header.split(",")}
    return {"time", "grid", "drought"} <= columns


def _build_usdm(usdmfinal, root, grid, *, log=print):
    from climate_platform.serving import observations as obs
    from climate_platform.serving.feeds import build_feed_tables

    history_root = Path(root) / "usdm" / "history"
    rows = obs.read_tree(history_root)
    # A versioned build is seeded from the previous version, so ``usdm/history`` is normally
    # non-empty even on the first refresh. Rebuild from the authoritative Gold whenever it is
    # available so a fresher medallion run replaces a stale/partial history instead of being
    # skipped; only fall back to the seeded history when no history source is provided.
    if _usdm_history_source(usdmfinal):
        from climate_platform.serving.usdm import build_usdm_history

        shutil.rmtree(history_root, ignore_errors=True)
        build_usdm_history(usdmfinal, root, cell_order=_grid_cell_order(_grid_path(root)))
        rows = obs.read_tree(history_root)
    if not rows:
        return {}
    frame = obs.usdm_observations(rows)
    return {
        "usdm_weekly": build_feed_tables("usdm_weekly", frame, grid, root, levels=_levels(rows))
    }


def _grid_cell_order(reference_path):
    from climate_platform.serving.parquet_io import read_rows

    if not Path(reference_path).exists():
        return None
    rows = read_rows(reference_path, columns=["cell_id"])
    return [row["cell_id"] for row in rows] if rows else None


def _levels(history_rows):
    from climate_platform.serving.observations import _epoch_ms
    from climate_platform.serving.parquet_io import _require_pandas

    pd = _require_pandas()
    frame = pd.DataFrame(history_rows)
    frame["slot"] = _epoch_ms(frame["week_date"])
    return frame[["slot", "cell_id", "level"]]


def _levels_from_root(root):
    """USDM weekly levels ``(slot, cell_id, level)`` from the serving tree, or ``None``.

    Every spatial feed groups its cells by the USDM level they sit in at each slot (``lv:*``
    zones), so the NLDAS/USGS builds need the same weekly level vector the USDM feed carries.
    A versioned (seeded) build already has ``usdm/history`` in its version dir; a cold build
    without it simply produces no ``lv:*`` zones until the USDM feed is refreshed.
    """
    from climate_platform.serving import observations as obs

    rows = obs.read_tree(Path(root) / "usdm" / "history")
    if not rows:
        return None
    return _levels(rows)
