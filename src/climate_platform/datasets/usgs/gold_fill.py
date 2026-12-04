"""USGS Gold derivatives: filled flat table and a 20x20 local-donor tree.

One job: enrich the standard Gold run without changing it. Two products are produced:

``gold_filled/<run>/gold_with_fills.parquet``
    One flat table over every week. It keeps the raw Gold columns, adds an unrestricted-HUC
    fallback (``pN_filled_all_huc``) and a clipped 20x20-neighborhood fallback
    (``pN_filled``), with the per-level donor statistics used to choose each value.

``gold_local_20x20/``
    A Gold-shaped ``grid_weekly`` + ``lineage`` tree whose HUC-6/HUC-4 donor pools are
    restricted to the target cell's clipped 20x20 grid neighborhood. HUC-8 pools are
    unchanged in practice because a HUC-8 basin is smaller than the window.

The direct ``pN`` values and the upstream Gold tree are never modified. Science mirrors
``USGS_PDT/gold/scripts/fill_gold.py``; IO is local because the Gold run already exists.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

from climate_platform.datasets.usgs.method import WINDOWS
from climate_platform.medallion.io import file_hash, write_text_atomic

LEVELS = (8, 6, 4)
NEIGHBORHOOD = 10  # offsets -10..+9 -> at most 20 rows by 20 columns
LOCAL_REASONS = frozenset({"ok", "no_valid_donors"})


def _report_json(payload) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2) + "\n"


def _lattice_indices(grid: pd.DataFrame) -> dict[str, tuple[int, int]]:
    """Return each grid's row/column in the 0.5-degree USDM lattice."""
    north, west = float(grid.Lat.max()), float(grid.Lon.min())
    row_by_lat = {value: round((north - float(value)) / 0.5) for value in grid.Lat.unique()}
    col_by_lon = {value: round((float(value) - west) / 0.5) for value in grid.Lon.unique()}
    if any(abs((north - value) / 0.5 - row_by_lat[value]) > 1e-7 for value in row_by_lat):
        raise ValueError("USDM latitude coordinates are not aligned to 0.5-degree cells")
    if any(abs((value - west) / 0.5 - col_by_lon[value]) > 1e-7 for value in col_by_lon):
        raise ValueError("USDM longitude coordinates are not aligned to 0.5-degree cells")
    return {r.grid_id: (row_by_lat[r.Lat], col_by_lon[r.Lon]) for r in grid.itertuples()}


def _station_cells(grid_cell, station_grid: pd.DataFrame) -> dict[str, tuple[int, int]]:
    return {
        r.site_id: grid_cell[r.grid_id]
        for r in station_grid.itertuples()
        if pd.notna(r.grid_id) and r.grid_id in grid_cell
    }


def add_filled_columns(frame: pd.DataFrame) -> tuple[pd.DataFrame, dict]:
    """Unrestricted-HUC fallback: prefer IDW, then mean, at HUC-8 -> 6 -> 4."""
    summary: dict[str, dict] = {}
    for window in WINDOWS:
        direct_col = f"p{window}"
        filled_col = f"p{window}_filled"
        method_col = f"p{window}_fill_method"
        level_col = f"p{window}_fill_huc_level"

        direct = frame[direct_col]
        filled = direct.copy()
        method = pd.Series("observed", index=frame.index, dtype="object")
        level = pd.Series("direct", index=frame.index, dtype="object")
        missing = direct.isna()

        for huc_level in LEVELS:
            candidates = missing & filled.isna()
            if not candidates.any():
                break

            count_col = f"n_donors_huc{huc_level}_{window}"
            idw_col = f"idw_huc{huc_level}_{window}"
            mean_col = f"mean_huc{huc_level}_{window}"
            has_donors = frame[count_col].fillna(0).gt(0)

            use_idw = candidates & has_donors & frame[idw_col].notna()
            filled.loc[use_idw] = frame.loc[use_idw, idw_col]
            method.loc[use_idw] = "idw"
            level.loc[use_idw] = str(huc_level)

            still_missing = candidates & filled.isna()
            use_mean = still_missing & has_donors & frame[mean_col].notna()
            filled.loc[use_mean] = frame.loc[use_mean, mean_col]
            method.loc[use_mean] = "mean"
            level.loc[use_mean] = str(huc_level)

        method.loc[filled.isna()] = "unfilled"
        level.loc[filled.isna()] = "unresolved"
        frame[filled_col] = filled
        frame[method_col] = method
        frame[level_col] = level

        summary[str(window)] = {
            "original_missing": int(direct.isna().sum()),
            "filled_total": int((direct.isna() & filled.notna()).sum()),
            "remaining_missing": int(filled.isna().sum()),
            "method_counts": {str(k): int(v) for k, v in method.value_counts().items()},
            "huc_level_counts_for_imputed": {
                str(k): int(v)
                for k, v in level.loc[direct.isna() & filled.notna()].value_counts().items()
            },
        }
    return frame, summary


def _local_pool(rec, target, station_cell):
    """Return the donor indices inside the clipped 20x20 neighborhood around ``target``."""
    r0, c0 = target
    rmin, rmax = max(0, r0 - NEIGHBORHOOD), r0 + NEIGHBORHOOD
    cmin, cmax = max(0, c0 - NEIGHBORHOOD), c0 + NEIGHBORHOOD
    return [
        index
        for index, site in enumerate(rec.site_ids)
        if site in station_cell
        and rmin <= station_cell[site][0] < rmax
        and cmin <= station_cell[site][1] < cmax
    ]


def _local_stat(values, distances):
    values = np.asarray(values, dtype=float)
    distances = np.asarray(distances, dtype=float)
    mean = float(values.mean())
    zero = distances == 0
    idw = float(values[zero].mean() if zero.any() else np.average(values, weights=1 / distances))
    return mean, idw, int(len(values))


def local_products(gold_run, silver_run):
    """Compute per-week local donor statistics and the matching lineage rows.

    Returns ``(stats, weeks)`` where ``stats[(grid_id, week_date, window, level)]`` is
    ``(mean, idw, donor_count)`` and ``weeks`` maps a relative weekly path to
    ``(weekly_frame, local_lineage_frame)``.
    """
    gold_run, silver_run = Path(gold_run), Path(silver_run)
    grid = pd.read_parquet(silver_run / "grid.parquet")
    station_grid = pd.read_parquet(silver_run / "station_grid.parquet")
    grid_cell = _lattice_indices(grid)
    station_cell = _station_cells(grid_cell, station_grid)

    stats: dict[tuple, tuple] = {}
    weeks: dict[Path, tuple[pd.DataFrame, pd.DataFrame]] = {}
    weekly_root = gold_run / "grid_weekly"
    lineage_root = gold_run / "lineage"
    for weekly_path in sorted(weekly_root.rglob("*.parquet")):
        relative = weekly_path.relative_to(weekly_root)
        weekly = pd.read_parquet(weekly_path)
        lineage = pd.read_parquet(lineage_root / relative)
        lineage_by_key = {
            (r.grid_id, int(r.window), int(r.level)): r
            for r in lineage.itertuples()
            if int(r.level) in LEVELS
        }
        rows = []
        for r in weekly.itertuples():
            target = grid_cell.get(r.grid_id)
            for window in WINDOWS:
                for level in LEVELS:
                    rec = lineage_by_key.get((r.grid_id, window, level))
                    if rec is None or target is None:
                        stats[(r.grid_id, r.week_date, window, level)] = (None, None, 0)
                        continue
                    selected = _local_pool(rec, target, station_cell)
                    percentiles = np.asarray(rec.percentiles, dtype=float)
                    distances = np.asarray(rec.distances_degrees, dtype=float)
                    if not selected:
                        stats[(r.grid_id, r.week_date, window, level)] = (None, None, 0)
                        rows.append(
                            {
                                "grid_id": r.grid_id,
                                "week_date": r.week_date,
                                "window": window,
                                "level": level,
                                "site_ids": [],
                                "percentiles": [],
                                "distances_degrees": [],
                            }
                        )
                        continue
                    mean, idw, count = _local_stat(percentiles[selected], distances[selected])
                    stats[(r.grid_id, r.week_date, window, level)] = (mean, idw, count)
                    rows.append(
                        {
                            "grid_id": r.grid_id,
                            "week_date": r.week_date,
                            "window": window,
                            "level": level,
                            "site_ids": [rec.site_ids[index] for index in selected],
                            "percentiles": percentiles[selected].tolist(),
                            "distances_degrees": distances[selected].tolist(),
                        }
                    )
        weeks[relative] = (
            weekly,
            pd.DataFrame(rows, columns=list(lineage.columns)),
        )
    return stats, weeks


def _local_reason(value):
    return f"{value}_local" if value in LOCAL_REASONS else value


def apply_local_to_week(weekly: pd.DataFrame, stats: dict) -> pd.DataFrame:
    """Return a Gold-shaped weekly frame with HUC donor statistics from the 20x20 window."""
    frame = weekly.copy()
    for window in WINDOWS:
        means = {level: [] for level in LEVELS}
        idws = {level: [] for level in LEVELS}
        counts = {level: [] for level in LEVELS}
        for r in frame.itertuples():
            for level in LEVELS:
                mean, idw, count = stats.get(
                    (r.grid_id, r.week_date, window, level), (None, None, 0)
                )
                means[level].append(mean)
                idws[level].append(idw)
                counts[level].append(count)
        for level in LEVELS:
            frame[f"mean_huc{level}_{window}"] = means[level]
            frame[f"idw_huc{level}_{window}"] = idws[level]
            frame[f"n_donors_huc{level}_{window}"] = counts[level]
            reason = f"reason_huc{level}_{window}"
            frame[reason] = [_local_reason(value) for value in frame[reason]]
    return frame


def add_local_filled_columns(frame: pd.DataFrame, stats: dict) -> tuple[pd.DataFrame, dict]:
    """Rename the unrestricted fills to ``_all_huc`` and add the 20x20 fallback columns."""
    summary: dict[str, dict] = {}
    for window in WINDOWS:
        frame = frame.rename(
            columns={
                f"p{window}_filled": f"p{window}_filled_all_huc",
                f"p{window}_fill_method": f"p{window}_fill_method_all_huc",
                f"p{window}_fill_huc_level": f"p{window}_fill_huc_level_all_huc",
            }
        )
        local_values, methods, levels = [], [], []
        local_means = {level: [] for level in LEVELS}
        local_idws = {level: [] for level in LEVELS}
        local_counts = {level: [] for level in LEVELS}
        for r in frame.itertuples():
            direct = getattr(r, f"p{window}")
            value, method, chosen_level = direct, "observed", "direct"
            for level in LEVELS:
                mean, idw, count = stats.get(
                    (r.grid_id, r.week_date, window, level), (None, None, 0)
                )
                local_means[level].append(mean)
                local_idws[level].append(idw)
                local_counts[level].append(count)
                if pd.isna(direct) and pd.isna(value) and count:
                    if pd.notna(idw):
                        value, method, chosen_level = idw, "idw", str(level)
                    elif pd.notna(mean):
                        value, method, chosen_level = mean, "mean", str(level)
            if pd.isna(value):
                method, chosen_level = "unfilled", "unresolved"
            local_values.append(value)
            methods.append(method)
            levels.append(chosen_level)
        for level in LEVELS:
            frame[f"mean_huc{level}_{window}_local20"] = local_means[level]
            frame[f"idw_huc{level}_{window}_local20"] = local_idws[level]
            frame[f"n_donors_huc{level}_{window}_local20"] = local_counts[level]
        frame[f"p{window}_filled"] = local_values
        frame[f"p{window}_fill_method"] = methods
        frame[f"p{window}_fill_huc_level"] = levels
        direct_missing = frame[f"p{window}"].isna()
        filled = frame[f"p{window}_filled"].notna()
        summary[str(window)] = {
            "original_missing": int(direct_missing.sum()),
            "filled_total": int((direct_missing & filled).sum()),
            "remaining_missing": int(frame[f"p{window}_filled"].isna().sum()),
            "method_counts": {
                str(k): int(v) for k, v in frame[f"p{window}_fill_method"].value_counts().items()
            },
            "huc_level_counts_for_imputed": {
                str(k): int(v)
                for k, v in frame.loc[direct_missing & filled, f"p{window}_fill_huc_level"]
                .value_counts()
                .items()
            },
            "donor_count_total_after_spatial_filter": int(
                sum(int(frame[f"n_donors_huc{level}_{window}_local20"].sum()) for level in LEVELS)
            ),
        }
    return frame, summary


def _coerce_flat(frame: pd.DataFrame) -> pd.DataFrame:
    """Normalise the flat table so Parquet dtypes survive concatenation of null-only weeks."""
    for column in frame.columns:
        if column in ("grid_id", "week_date", "run_id"):
            continue
        if "reason" in column or "method" in column or "level" in column:
            continue
        frame[column] = pd.to_numeric(frame[column], errors="coerce")
        if column.startswith("n_"):
            frame[column] = frame[column].fillna(0).astype("int64")
    return frame


def build_filled(gold_run, silver_run, stats, output_file) -> dict:
    """Write the flat ``gold_with_fills.parquet`` and its report; return the report."""
    gold_run, output_file = Path(gold_run), Path(output_file)
    files = sorted((gold_run / "grid_weekly").rglob("*.parquet"))
    if not files:
        raise FileNotFoundError(f"No grid_weekly Parquet files under {gold_run}")

    frame = pd.concat([pd.read_parquet(path) for path in files], ignore_index=True)
    frame = frame.sort_values(["week_date", "grid_id"], kind="stable").reset_index(drop=True)
    if frame.duplicated(["grid_id", "week_date"]).any():
        raise ValueError("Gold has duplicate (grid_id, week_date) rows")

    if not all(f"p{window}_filled" in frame for window in WINDOWS):
        frame, _ = add_filled_columns(frame)
    frame, fill_summary = add_local_filled_columns(frame, stats)
    frame = _coerce_flat(frame)

    output_file.parent.mkdir(parents=True, exist_ok=True)
    frame.to_parquet(output_file, index=False)
    report = {
        "created_at": datetime.now(timezone.utc).isoformat(),
        "source_gold": str(gold_run.resolve()),
        "source_file_count": len(files),
        "source_sha256_by_relative_path": {
            str(path.relative_to(gold_run)): file_hash(path) for path in files
        },
        "output_file": str(output_file.resolve()),
        "output_sha256": file_hash(output_file),
        "row_count": len(frame),
        "unique_grid_week_rows": int(frame[["grid_id", "week_date"]].drop_duplicates().shape[0]),
        "fill_rule": (
            "Keep direct pN; otherwise restrict HUC donors to a clipped 20x20 cell "
            "neighborhood (offsets -10..+9); then HUC-8, HUC-6, HUC-4; at each level prefer "
            "IDW, then mean."
        ),
        "silver_run": str(Path(silver_run).resolve()),
        "window_summary": fill_summary,
        "note": (
            "Local donor filtering uses each station's mapped grid cell and the USDM "
            "0.5-degree lattice. Previous unrestricted-HUC filled values are retained as "
            "pN_filled_all_huc."
        ),
    }
    write_text_atomic(output_file.with_suffix(".report.json"), _report_json(report))
    return report


def write_local_tree(weeks, stats, output_root) -> Path:
    """Write the ``gold_local_20x20`` tree (no run-id level, matching the reference)."""
    output_root = Path(output_root)
    for relative, (weekly, lineage) in weeks.items():
        local_weekly = apply_local_to_week(weekly, stats)
        target = output_root / "grid_weekly" / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        local_weekly.to_parquet(target, index=False)
        lineage_target = output_root / "lineage" / relative
        lineage_target.parent.mkdir(parents=True, exist_ok=True)
        lineage.to_parquet(lineage_target, index=False)
    return output_root


def build_derivatives(gold_run, silver_run, medallion_root=None) -> dict:
    """Create both Gold derivatives beside ``medallion_root`` and return their locations."""
    gold_run = Path(gold_run)
    medallion_root = Path(medallion_root) if medallion_root else gold_run.parent.parent
    stats, weeks = local_products(gold_run, silver_run)

    filled_root = medallion_root / "gold_filled" / gold_run.name
    filled_report = build_filled(
        gold_run, silver_run, stats, filled_root / "gold_with_fills.parquet"
    )
    local_root = medallion_root / "gold_local_20x20"
    write_local_tree(weeks, stats, local_root)
    return {
        "gold_filled": str((filled_root / "gold_with_fills.parquet").resolve()),
        "gold_filled_report": str((filled_root / "gold_with_fills.report.json").resolve()),
        "gold_local_20x20": str(local_root.resolve()),
        "rows": filled_report["row_count"],
    }
