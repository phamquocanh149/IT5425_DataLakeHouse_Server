"""Build the ``serving/nldas/hourly/date=/hour=/cells.parquet`` spatial table.

Joins the Silver hourly FORA (apcp/pevap) and NOAH (10 variables) partitions per hour with the
annotated grid and the current/previous USDM level, so ``/api/spatial`` is a single small read.
Never opens a raw ``.nc`` at serving time.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from climate_platform.serving.parquet_io import _require_pandas, read_rows_glob, write_frame

FEATURES = [
    "apcp",
    "evp",
    "pevap",
    "pevpr",
    "soilm",
    "ssrun",
    "tsoil",
    "lai",
    "snod",
    "snom",
    "snowc",
    "weasd",
]
OUTPUT_COLUMNS = [
    "slot",
    "cell_id",
    "lon",
    "lat",
    "region",
    "dir",
    "state",
    "corn",
    "usdm_level",
    "prev_usdm_level",
    "soil_z",
    "nldas_coverage",
    *FEATURES,
]


def _hour_parquet(silver_root: Path, product: str, day: str, hour: str) -> Path:
    return (
        Path(silver_root)
        / "hourly"
        / f"product={product}"
        / f"date={day}"
        / f"hour={int(hour):02d}"
        / "data.parquet"
    )


def _levels_for_day(history, day: str):
    """Current/previous USDM level per cell for ``day`` (latest Tuesday <= day)."""
    _require_pandas()
    if history is None or history.empty:
        return None
    frame = history[history["week_date"] <= day].sort_values(["cell_id", "week_date"])
    if frame.empty:
        return None
    grouped = frame.groupby("cell_id", sort=False)
    latest = grouped.tail(1)[["cell_id", "level"]].rename(columns={"level": "usdm_level"})
    previous = grouped.tail(2).groupby("cell_id", sort=False).head(1)
    previous = previous[["cell_id", "level"]].rename(columns={"level": "prev_usdm_level"})
    return latest.merge(previous, on="cell_id", how="left")


def build_hour_cells(
    day: str,
    hour: str | int,
    *,
    silver_root: str | Path,
    grid,
    output_root: str | Path,
    history=None,
    products=("fora", "noah"),
) -> Path | None:
    """Build one hour's cells Parquet; returns ``None`` when no Silver product exists."""
    pd = _require_pandas()
    hour = f"{int(hour):02d}"
    frames = []
    for product in products:
        path = _hour_parquet(Path(silver_root), product, day, hour)
        if path.exists():
            frames.append(pd.read_parquet(path))
    if not frames:
        return None
    merged = frames[0]
    for extra in frames[1:]:
        keep = [col for col in extra.columns if col not in merged.columns or col == "grid_id"]
        merged = merged.merge(extra[keep], on="grid_id", how="outer")

    merged["cell_id"] = merged["grid_id"].astype(str)
    if "slot" not in merged.columns:
        stamp = datetime.strptime(f"{day} {hour}", "%Y-%m-%d %H").replace(tzinfo=timezone.utc)
        merged["slot"] = int(stamp.timestamp() * 1000)

    merged = merged.merge(
        grid[["cell_id", "lon", "lat", "region", "dir", "state", "corn"]],
        on="cell_id",
        how="left",
    )

    levels = _levels_for_day(history, day)
    if levels is None:
        merged["usdm_level"] = None
        merged["prev_usdm_level"] = None
    else:
        merged = merged.merge(levels, on="cell_id", how="left")

    coverage_columns = [col for col in merged.columns if col.endswith("_coverage")]
    if coverage_columns:
        merged["nldas_coverage"] = merged[coverage_columns].min(axis=1, skipna=True)
    else:
        merged["nldas_coverage"] = None
    if "soil_z" not in merged.columns:
        merged["soil_z"] = None

    for column in FEATURES:
        if column not in merged.columns:
            merged[column] = None

    frame = merged[[col for col in OUTPUT_COLUMNS if col in merged.columns]].copy()
    target = (
        Path(output_root) / "nldas" / "hourly" / f"date={day}" / f"hour={hour}" / "cells.parquet"
    )
    return write_frame(frame.sort_values("cell_id"), target)


def _available_hours(silver_root: Path):
    hours = set()
    for path in (Path(silver_root) / "hourly").glob("product=*/date=*/hour=*"):
        day = path.parent.name.split("=", 1)[1]
        hour = path.name.split("=", 1)[1]
        hours.add((day, hour))
    return sorted(hours)


def build_hourly_serving(
    silver_root: str | Path,
    output_root: str | Path,
    *,
    grid_parquet: str | Path,
    history_root: str | Path | None = None,
    start: str | None = None,
    end: str | None = None,
    log=print,
) -> dict:
    """Materialise ``cells.parquet`` for every available Silver hour in ``[start, end]``."""
    pd = _require_pandas()
    grid = pd.read_parquet(grid_parquet)
    if "cell_id" not in grid.columns:
        grid = grid.rename(columns={"grid_id": "cell_id"})
    history = None
    if history_root is not None:
        rows = read_rows_glob(Path(history_root) / "usdm" / "history")
        if rows:
            history = pd.DataFrame(rows)

    built = 0
    hours = _available_hours(Path(silver_root))
    for day, hour in hours:
        if start is not None and day < start:
            continue
        if end is not None and day > end:
            continue
        target = build_hour_cells(
            day,
            hour,
            silver_root=silver_root,
            grid=grid,
            output_root=output_root,
            history=history,
        )
        if target is not None:
            built += 1
            log(f"[nldas-serving] {day} {hour}h -> {target}")

    from climate_platform.serving.manifest import write_manifest

    manifest = Path(output_root) / "nldas" / "hourly"
    write_manifest(
        manifest,
        source="nldas",
        dataset="hourly",
        extra={
            "hours": built,
            "available": len(hours),
            "features": FEATURES,
            "grid_parquet": str(grid_parquet),
            "window": {"start": start, "end": end},
        },
    )
    return {"hours": built, "available": len(hours)}
