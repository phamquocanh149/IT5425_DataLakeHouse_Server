"""Strictly causal 130-feature engineering shared by training, inference, and notebooks.

One job: load weekly warehouse data (Parquet or CSV, including ``USDMDataAvg_*.csv``), verify
required source columns, build the exact 130 ``float32`` features matching
``random_forest_usdm_improved.ipynb`` without reading ``drought``, and align the 7-day-ahead
USDM target when training.
"""

from __future__ import annotations

from pathlib import Path

from climate_platform.datamart import spec as datamart_spec
from climate_platform.ml import spec


def _pandas():
    try:
        import pandas as pd
    except ModuleNotFoundError as exc:
        raise RuntimeError(
            "Drought ML features require pandas/pyarrow; install requirements-datamart.txt "
            "or requirements-ml.txt"
        ) from exc
    return pd


def _numpy():
    try:
        import numpy as np
    except ModuleNotFoundError as exc:
        raise RuntimeError(
            "Drought ML features require numpy; install requirements-ml.txt"
        ) from exc
    return np


def resolve_warehouse_file(path: str | Path) -> Path:
    """Resolve a warehouse file path or directory containing ``gold_merged.{parquet,csv}``."""
    target = Path(path)
    if target.is_dir():
        for suffix in (".parquet", ".csv"):
            candidate = target / f"{datamart_spec.DEFAULT_NAME}{suffix}"
            if candidate.is_file():
                return candidate
        raise FileNotFoundError(
            f"Warehouse directory {target} has no {datamart_spec.DEFAULT_NAME}.parquet or .csv"
        )
    if not target.is_file():
        raise FileNotFoundError(f"Warehouse table not found: {target}")
    return target


def _parse_week_dates(series):
    pd = _pandas()
    if pd.api.types.is_datetime64_any_dtype(series):
        return pd.to_datetime(series)
    text = series.astype(str).str.strip()
    if text.str.fullmatch(r"\d{8}").all():
        return pd.to_datetime(text, format="%Y%m%d", errors="raise")
    return pd.to_datetime(text, errors="raise")


def load_warehouse(path: str | Path, *, require_drought: bool = True):
    """Read a merged weekly warehouse file (Parquet or CSV) into a normalized DataFrame."""
    pd = _pandas()
    resolved = resolve_warehouse_file(path)
    if resolved.suffix.lower() == ".parquet":
        frame = pd.read_parquet(resolved)
    elif resolved.suffix.lower() == ".csv":
        frame = pd.read_csv(
            resolved,
            dtype={"grid": "string", "drought": "string"},
            na_values=["NA", ""],
        )
    else:
        raise ValueError(f"Unsupported warehouse format: {resolved.suffix}")
    if frame.empty:
        raise ValueError(f"Warehouse table is empty: {resolved}")

    # Drop CSV index columns such as ``Unnamed: 0`` in ``USDMDataAvg_*.csv``.
    frame = frame.loc[:, ~frame.columns.astype(str).str.startswith("Unnamed:")].copy()

    required_keys = {"time", "grid", "lon", "lat"}
    if require_drought:
        required_keys.add("drought")
    missing_keys = sorted(required_keys - set(frame.columns))
    if missing_keys:
        raise ValueError(f"Warehouse table is missing key columns: {missing_keys}")

    if frame[["grid", "time"]].isna().any().any():
        raise ValueError("Warehouse table contains missing grid or time values")

    frame["grid"] = frame["grid"].astype(str).str.strip()
    frame["week_date"] = _parse_week_dates(frame["time"])

    if "drought" in frame.columns and frame["drought"].notna().any():
        if require_drought and frame["drought"].isna().any():
            raise ValueError("USDM source in warehouse contains missing drought labels")
        frame["drought_level"] = [
            spec.level_of(value) if pd.notna(value) else None for value in frame["drought"]
        ]
    elif require_drought:
        raise ValueError("USDM source in warehouse contains missing drought labels")
    return frame


def validate_four_sources(frame, *, require_drought: bool = True) -> dict[str, dict]:
    """Fail closed unless required Gold datasets are present and non-empty.

    Training requires all four sources (``nldas``, ``usgs``, ``noaa``, ``usdm``).
    Inference requires the three climate/hydrology sources (``nldas``, ``usgs``, ``noaa``)
    and never requires ``drought`` labels.
    """
    pd = _pandas()
    sources = spec.REQUIRED_SOURCES if require_drought else spec.INFERENCE_SOURCES
    missing_by_source: dict[str, list[str]] = {}
    empty_sources: list[str] = []
    coverage: dict[str, dict] = {}

    for source in sources:
        columns = list(spec.RAW_SOURCE_COLUMNS[source])
        missing = [col for col in columns if col not in frame.columns]
        if missing:
            missing_by_source[source] = missing
            continue
        subset = frame[columns]
        if source != "usdm":
            numeric = subset.apply(pd.to_numeric, errors="coerce")
            non_null_ratio = float(numeric.notna().mean().mean())
        else:
            non_null_ratio = float(subset.notna().mean().mean())
        if non_null_ratio <= 0.0:
            empty_sources.append(source)
        coverage[source] = {
            "columns": len(columns),
            "non_null_ratio": round(non_null_ratio, 6),
        }

    if missing_by_source:
        details = ", ".join(
            f"{source}={cols[:4]}" for source, cols in sorted(missing_by_source.items())
        )
        raise ValueError(f"Warehouse is missing columns from required sources: {details}")
    if empty_sources:
        raise ValueError(
            f"Warehouse has empty (all-NaN) data for required sources: {sorted(empty_sources)}"
        )
    return coverage


def _calendar_offset_matrix(work, columns: list[str], weeks: int):
    """Lookup ``columns`` at ``(grid, week_date + 7*weeks days)`` via exact calendar index."""
    pd = _pandas()
    lookup = work.set_index(["grid", "week_date"])[columns]
    target_index = pd.MultiIndex.from_arrays(
        [work["grid"], work["week_date"] + pd.Timedelta(days=7 * weeks)]
    )
    return lookup.reindex(target_index).reset_index(drop=True)


def _is_contiguous_weekly(work) -> bool:
    """Fast check: every grid's consecutive rows are spaced by exactly 7 days."""
    pd = _pandas()
    gaps = work.groupby("grid", sort=False)["week_date"].diff().dropna()
    return bool(gaps.empty or gaps.eq(pd.Timedelta(days=7)).all())


def build_features(frame, *, strict_weekly_gaps: bool = False):
    """Build the exact 130 ``float32`` feature DataFrame without reading ``drought``.

    Shared by both ``random_forest_usdm_improved.ipynb`` and the server inference/training
    pipeline. Input ``frame`` must contain ``grid``, ``time`` (or ``week_date``), and all
    42 ``BASE_NUMERIC_COLUMNS``; ``drought`` is ignored.
    """
    pd = _pandas()
    np = _numpy()

    work = frame.loc[:, ~frame.columns.astype(str).str.startswith("Unnamed:")].copy()
    if "week_date" not in work.columns:
        work["week_date"] = _parse_week_dates(work["time"])
    work["grid"] = work["grid"].astype(str).str.strip()

    if work.duplicated(subset=["grid", "week_date"]).any():
        raise ValueError("Warehouse contains duplicate (grid, week_date) rows")

    validate_four_sources(work, require_drought=False)
    contiguous = _is_contiguous_weekly(work)
    if strict_weekly_gaps and not contiguous:
        raise ValueError("Warehouse grid-week series must be consecutive 7-day steps")

    # Base 42 numeric features in exact checkpoint order, float32, +/-inf -> NaN.
    x = (
        work[list(spec.BASE_NUMERIC_COLUMNS)]
        .apply(pd.to_numeric, errors="coerce")
        .astype("float32")
    )
    x = x.replace([np.inf, -np.inf], np.nan)

    phase = 2.0 * np.pi * (work["week_date"].dt.dayofyear.to_numpy(dtype="float64") - 1.0) / 365.25
    extra: dict[str, object] = {
        "season_sin": np.sin(phase).astype("float32"),
        "season_cos": np.cos(phase).astype("float32"),
    }

    hist_cols = list(spec.HISTORY_COLUMNS)
    if contiguous:
        # Fast vectorized path matching notebook cell 3 identically on contiguous 7-day series.
        for column in hist_cols:
            grouped = x[column].groupby(work["grid"], sort=False)
            lag1 = grouped.shift(1)
            extra[f"{column}_lag1"] = lag1
            extra[f"{column}_delta1"] = x[column] - lag1
            for weeks in spec.ROLLING_WEEKS:
                extra[f"{column}_mean{weeks}"] = grouped.transform(
                    lambda s, w=weeks: s.shift(1).rolling(w, min_periods=1).mean()
                )
    else:
        # Gap-safe calendar-exact path when intermediate weeks are missing.
        hist_work = pd.concat([work[["grid", "week_date"]], x[hist_cols]], axis=1)
        lag_frames = {
            offset: _calendar_offset_matrix(hist_work, hist_cols, -offset)
            for offset in range(1, max(spec.ROLLING_WEEKS) + 1)
        }
        for column in hist_cols:
            lag1 = pd.Series(lag_frames[1][column].to_numpy(dtype="float32"), index=x.index)
            extra[f"{column}_lag1"] = lag1
            extra[f"{column}_delta1"] = x[column] - lag1
            for weeks in spec.ROLLING_WEEKS:
                stack = pd.concat(
                    [lag_frames[offset][column] for offset in range(1, weeks + 1)],
                    axis=1,
                )
                extra[f"{column}_mean{weeks}"] = pd.Series(
                    stack.mean(axis=1, skipna=True).to_numpy(dtype="float32"), index=x.index
                )

    # Fixed missingness indicator flags (same 42 columns even when batch has zero NaNs).
    for column in spec.BASE_NUMERIC_COLUMNS:
        extra[f"{column}_missing"] = x[column].isna().astype("float32")

    result = pd.concat([x, pd.DataFrame(extra, index=x.index)], axis=1).astype("float32")
    return result[list(spec.FEATURE_COLUMNS)]


def build_feature_frame(frame, *, require_drought: bool = True):
    """Build sorted metadata + 130 causal features + exact 7-day target ``target_drought_t1``."""
    pd = _pandas()

    validate_four_sources(frame, require_drought=require_drought)
    work = frame.loc[:, ~frame.columns.astype(str).str.startswith("Unnamed:")].copy()
    if "week_date" not in work.columns:
        work["week_date"] = _parse_week_dates(work["time"])
    work["grid"] = work["grid"].astype(str).str.strip()
    if work.duplicated(subset=["grid", "week_date"]).any():
        raise ValueError("Warehouse contains duplicate (grid, week_date) rows")

    work = work.sort_values(["grid", "week_date"], kind="mergesort").reset_index(drop=True)
    if "drought" in work.columns and "drought_level" not in work.columns:
        work["drought_level"] = [
            spec.level_of(value) if pd.notna(value) else None for value in work["drought"]
        ]

    feature_matrix = build_features(work, strict_weekly_gaps=False)

    meta_cols = ["grid", "week_date", "lon", "lat"]
    if "drought" in work.columns:
        meta_cols.append("drought")
    if "drought_level" in work.columns:
        meta_cols.append("drought_level")
    out = work[meta_cols].copy()
    out["target_week"] = out["week_date"] + pd.Timedelta(days=spec.FORECAST_DAYS)

    if "drought_level" in out.columns and out["drought_level"].notna().any():
        target_lookup = _calendar_offset_matrix(
            out[["grid", "week_date", "drought_level"]], ["drought_level"], spec.HORIZON_WEEKS
        )
        out["target_drought_t1"] = pd.Series(
            target_lookup["drought_level"].to_numpy(dtype="float64"), index=out.index
        )
    else:
        out["target_drought_t1"] = float("nan")

    # Attach all 130 features without duplicating lon/lat.
    extra_features = [c for c in spec.FEATURE_COLUMNS if c not in ("lon", "lat")]
    out["lon"] = feature_matrix["lon"]
    out["lat"] = feature_matrix["lat"]
    return pd.concat([out, feature_matrix[extra_features]], axis=1)


def split_supervised_and_latest(feature_df, *, issue_date=None):
    """Split engineered rows into labeled training rows and the target inference slice."""
    pd = _pandas()
    if feature_df.empty:
        raise ValueError("Feature frame is empty")

    labeled = feature_df[feature_df["target_drought_t1"].notna()].copy()
    if not labeled.empty:
        labeled["target_drought_t1"] = labeled["target_drought_t1"].astype("int64")

    if issue_date is not None:
        target_ts = pd.Timestamp(issue_date)
        latest = feature_df[feature_df["week_date"] == target_ts].copy()
        if latest.empty:
            raise ValueError(f"Requested issue_date {target_ts.date()} not found in warehouse")
    else:
        latest_week = feature_df["week_date"].max()
        latest = feature_df[feature_df["week_date"] == latest_week].copy()

    latest = latest.sort_values("grid", kind="mergesort").reset_index(drop=True)
    return labeled, latest
