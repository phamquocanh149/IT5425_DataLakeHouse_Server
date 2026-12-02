"""USDM serving history: ``gold/usdm/usdmfinal.csv`` -> ``usdm/history/year=*/data.parquet``.

Rows are emitted in the dashboard's canonical cell order (``cells[]``) so the
``/api/usdm/history`` ``levels:number[]`` array lines up by index.
"""

from __future__ import annotations

from pathlib import Path

from climate_platform.serving.parquet_io import _require_pandas, write_frame

# USDM labels 0,D0..D4 map onto the dashboard's 0..5 severity levels.
LEVEL_MAP = {"0": 0, "D0": 1, "D1": 2, "D2": 3, "D3": 4, "D4": 5}


def level_of(label) -> int:
    key = str(label).strip().upper()
    if key not in LEVEL_MAP:
        raise ValueError(f"Unknown USDM drought label: {label!r}")
    return LEVEL_MAP[key]


def build_usdm_history(
    usdmfinal_csv: str | Path,
    output_root: str | Path,
    *,
    cell_order=None,
    years=None,
) -> dict:
    """Build per-year USDM history Parquet from the rasterised ``usdmfinal.csv``."""
    pd = _require_pandas()
    source = Path(usdmfinal_csv)
    if not source.exists():
        raise FileNotFoundError(f"USDM grid CSV not found: {source}")
    frame = pd.read_csv(source)
    required = {"time", "grid", "drought"}
    if not required <= set(frame.columns):
        raise ValueError(f"USDM grid CSV missing columns: {sorted(required - set(frame.columns))}")

    frame = frame.copy()
    frame["cell_id"] = frame["grid"].astype(str)
    frame["level"] = [level_of(value) for value in frame["drought"]]
    week = pd.to_datetime(frame["time"].astype(str), format="%Y%m%d", errors="raise")
    frame["week_date"] = week.dt.strftime("%Y-%m-%d")
    frame["year"] = week.dt.year

    if cell_order is not None:
        order = {str(cell): index for index, cell in enumerate(cell_order)}
    else:
        order = {cell: index for index, cell in enumerate(sorted(frame["cell_id"].unique()))}
    missing = set(frame["cell_id"]) - set(order)
    if missing:
        raise ValueError(f"Cell order is missing {len(missing)} grid cells")
    frame["order"] = frame["cell_id"].map(order)

    if years is not None:
        wanted = {int(year) for year in years}
        frame = frame[frame["year"].isin(wanted)]

    base = Path(output_root) / "usdm" / "history"
    outputs = []
    for year, group in frame.groupby("year"):
        target = base / f"year={int(year)}" / "data.parquet"
        write_frame(
            group[["week_date", "cell_id", "level", "order"]].sort_values(["week_date", "order"]),
            target,
        )
        outputs.append(target)

    return {
        "rows": int(len(frame)),
        "weeks": int(frame["week_date"].nunique()),
        "cells": int(frame["cell_id"].nunique()) if len(frame) else 0,
        "outputs": [str(path) for path in outputs],
    }
