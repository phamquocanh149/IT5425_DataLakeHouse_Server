"""USDM Gold consolidation: weekly products -> the reference ``gold/data`` artifacts.

One job: turn the replay's per-week Gold CSV products into the flat artifacts the standard
USDM repository publishes, without changing the weekly products themselves:

``usdmfinal.csv``      ``time,grid,lon,lat,drought`` for every processed week.
``A.csv``              the 0/1 adjacency matrix of the canonical 0.5-degree grid.
``validation.txt``     week/cell/row counts and the drought-class histogram.
``input_manifest.csv`` ``time,source`` for the shapefiles that produced each week.

The R reference also writes ``USDMRasterized.rda`` and ``sessionInfo.txt``; those encode an
R runtime and are intentionally not reproduced here. ``comparison_reports/`` has no source
script in the reference repository, so it is not generated either.
"""

from __future__ import annotations

import csv
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

DROUGHT_LEVELS = ("0", "D0", "D1", "D2", "D3", "D4")
GRID_NX, GRID_NY = 120, 50
REQUESTED_RANGE = ("20200101", "20221231")
NEIGHBOR_MIN, NEIGHBOR_MAX = 0.01, 0.71


def _weekly_gold_csvs(products_root: Path) -> list[Path]:
    """Newest Gold CSV per week from ``gold/source=usdm/week_date=*/build=*/*.csv``."""
    paths: dict[str, Path] = {}
    for week_dir in sorted(products_root.glob("week_date=*")):
        files = sorted(week_dir.glob("build=*/*.csv"))
        if files:
            paths[week_dir.name] = max(
                files, key=lambda path: (path.stat().st_mtime_ns, path.as_posix())
            )
    return [paths[name] for name in sorted(paths)]


def _normalise_time(value) -> str:
    return str(value).strip().replace("-", "").split("T")[0]


def _adjacency(grid: pd.DataFrame) -> np.ndarray:
    xy = grid[["lon", "lat"]].to_numpy(float)
    delta = xy[:, None, :] - xy[None, :, :]
    distance = np.sqrt((delta**2).sum(axis=-1))
    return ((distance > NEIGHBOR_MIN) & (distance < NEIGHBOR_MAX)).astype(np.int8)


def _write_adjacency(grid: pd.DataFrame, path: Path) -> None:
    labels = grid["grid"].astype(str).tolist()
    matrix = _adjacency(grid)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, quoting=csv.QUOTE_NONNUMERIC, lineterminator="\n")
        writer.writerow([""] + labels)
        for label, row in zip(labels, matrix.tolist()):
            writer.writerow([label] + row)


def _write_validation(path: Path, data: pd.DataFrame, weeks: list[str]) -> None:
    counts = data["drought"].value_counts()
    ordered = [int(counts.get(level, 0)) for level in DROUGHT_LEVELS]
    table = " ".join(f"{value:>6d}" for value in ordered)
    rows = [
        f"Weeks: {len(weeks)}; range: {weeks[0] if weeks else '-'} - {weeks[-1] if weeks else '-'}",
        f"Valid grid cells: {data['grid'].nunique()}; rows: {len(data)}",
        (
            f"Requested range: {REQUESTED_RANGE[0]} - {REQUESTED_RANGE[1]}. "
            f"Available inputs end on {weeks[-1] if weeks else '-'}."
        ),
        "Grid: 120 x 50; 0.5 degrees; contiguous-US mask; original five sea-cell exclusions.",
        "drought: 0 = no drought; D0-D4 = DM classes. Rasters: 0 = no drought; 1-5 = D0-D4.",
        "Source shapefiles are unchanged.",
        "",
        "".join(f"{level:>7}" for level in DROUGHT_LEVELS),
        table,
    ]
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")


def _write_usdmfinal(path: Path, data: pd.DataFrame) -> None:
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, quoting=csv.QUOTE_NONNUMERIC, lineterminator="\n")
        writer.writerow(["time", "grid", "lon", "lat", "drought"])
        for row in data.itertuples():
            writer.writerow(
                [str(row.time), str(row.grid), float(row.lon), float(row.lat), str(row.drought)]
            )


def _write_input_manifest(path: Path, weeks) -> None:
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, quoting=csv.QUOTE_NONNUMERIC, lineterminator="\n")
        writer.writerow(["time", "source"])
        for day, source in sorted(weeks.items()):
            writer.writerow([_normalise_time(day), str(source)])


def build_usdm_gold(root, weeks=None) -> dict:
    """Assemble the reference ``gold/data`` artifacts under ``root/gold/data``.

    ``root`` is the replay output root that already contains ``gold/source=usdm/...``
    products. ``weeks`` optionally maps ISO dates to the source shapefiles for the manifest.
    """
    root = Path(root)
    products = root / "gold" / "source=usdm"
    paths = _weekly_gold_csvs(products)
    if not paths:
        raise FileNotFoundError(f"No USDM Gold CSV products under {products}")

    frames = []
    for path in paths:
        frame = pd.read_csv(path, dtype={"time": "string", "grid": "string"})
        required = {"time", "grid", "lon", "lat", "drought"}
        if not required <= set(frame.columns):
            raise ValueError(
                f"USDM Gold CSV missing columns: {sorted(required - set(frame.columns))}"
            )
        frames.append(frame)
    data = pd.concat(frames, ignore_index=True)
    data["time"] = data["time"].map(_normalise_time)
    data = data[["time", "grid", "lon", "lat", "drought"]]
    data = data.drop_duplicates(["time", "grid"], keep="last")
    data = data.sort_values(["time", "grid"], kind="stable").reset_index(drop=True)
    if data["drought"].isna().any() or not data["drought"].isin(DROUGHT_LEVELS).all():
        raise ValueError("USDM Gold has an unknown drought class")

    grid = (
        data[["grid", "lon", "lat"]]
        .drop_duplicates("grid")
        .sort_values("grid", kind="stable")
        .reset_index(drop=True)
    )
    if grid[["lon", "lat"]].duplicated().any():
        raise ValueError("USDM grid has duplicate coordinates")

    output = root / "gold" / "data"
    output.mkdir(parents=True, exist_ok=True)
    usdmfinal = output / "usdmfinal.csv"
    adjacency = output / "A.csv"
    validation = output / "validation.txt"
    input_manifest = output / "input_manifest.csv"
    _write_usdmfinal(usdmfinal, data)
    _write_adjacency(grid, adjacency)
    week_values = sorted(data["time"].unique().tolist())
    _write_validation(validation, data, week_values)
    if weeks:
        _write_input_manifest(input_manifest, weeks)

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "weeks": len(week_values),
        "grid_cells": int(len(grid)),
        "rows": int(len(data)),
        "usdmfinal": str(usdmfinal.resolve()),
        "adjacency": str(adjacency.resolve()),
        "validation": str(validation.resolve()),
        "input_manifest": str(input_manifest.resolve()) if weeks else None,
    }
