"""Read the four Gold artifacts without changing their science.

One job: discover complete Gold products, validate the columns the warehouse contract needs
and return normalized frames keyed by ``week_date`` + ``grid_id``. Dataset-specific
orchestration and output writing stay in ``pipeline``.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from climate_platform.datamart import spec


def _pandas():
    try:
        import pandas as pd
    except ModuleNotFoundError as exc:
        raise RuntimeError(
            "The datamart needs pandas/pyarrow; install requirements-datamart.txt "
            "or the project's 'datamart' extra"
        ) from exc
    return pd


def _require_columns(frame, columns, source, location):
    missing = [column for column in columns if column not in frame.columns]
    if missing:
        raise ValueError(f"{source} Gold is missing columns {missing}: {location}")


def _require_unique(frame, keys, source, location):
    if frame.duplicated(keys).any():
        raise ValueError(f"{source} Gold has duplicate keys {keys}: {location}")


def _week_dates(series, source, location):
    pd = _pandas()
    values = pd.to_datetime(series, errors="coerce")
    if values.isna().any():
        raise ValueError(f"{source} Gold has missing week dates: {location}")
    values = values.dt.normalize()
    if not (values.dt.dayofweek == 1).all():
        bad = values[values.dt.dayofweek != 1].head(3).dt.strftime("%Y-%m-%d").tolist()
        raise ValueError(f"{source} Gold weeks must be Tuesday: {location}: {bad}")
    return values


def _date_set(values):
    return {value.date() for value in values.unique()}


@dataclass(frozen=True)
class UsdmSelection:
    paths: dict[date, Path]
    alternatives: dict[date, int]


@dataclass(frozen=True)
class UsgsSelection:
    run: Path
    paths: dict[date, Path]


def nldas_partitions(gold_root, product):
    base = Path(gold_root) / product
    files = sorted(base.glob("year=*/data.parquet"))
    if not files:
        raise FileNotFoundError(f"NLDAS {product} Gold has no year partitions: {base}")
    return {int(path.parent.name.split("=", 1)[1]): path for path in files}


def nldas_weeks(gold_root):
    """Return the available Tuesday dates per NLDAS product."""
    pd = _pandas()
    available = {}
    for product in spec.NLDAS_PRODUCT_COLUMNS:
        weeks = set()
        for path in nldas_partitions(gold_root, product).values():
            frame = pd.read_parquet(path, columns=[spec.TIME_KEY])
            weeks.update(_date_set(_week_dates(frame[spec.TIME_KEY], "NLDAS", path)))
        available[product] = weeks
    return available


def read_nldas_year(gold_root, year):
    """Read and join FORA + NOAH Gold partitions for one year."""
    pd = _pandas()
    frames = {}
    for product, columns in spec.NLDAS_PRODUCT_COLUMNS.items():
        path = Path(gold_root) / product / f"year={year}" / "data.parquet"
        if not path.is_file():
            raise FileNotFoundError(f"NLDAS {product} Gold year {year} is missing: {path}")
        frame = pd.read_parquet(
            path,
            columns=[spec.GRID_KEY, spec.TIME_KEY, "lat", "lon", *columns],
        )
        _require_columns(
            frame, [spec.GRID_KEY, spec.TIME_KEY, "lat", "lon", *columns], "NLDAS", path
        )
        _require_unique(frame, [spec.GRID_KEY, spec.TIME_KEY], "NLDAS", path)
        frame[spec.GRID_KEY] = frame[spec.GRID_KEY].astype("string")
        frame[spec.TIME_KEY] = _week_dates(frame[spec.TIME_KEY], "NLDAS", path)
        for column in columns:
            frame[column] = pd.to_numeric(frame[column], errors="raise")
        frames[product] = frame

    fora = frames["FORA"]
    noah = frames["NOAH"]
    merged = fora.merge(
        noah,
        on=[spec.GRID_KEY, spec.TIME_KEY],
        how="outer",
        suffixes=("", "_noah"),
        validate="one_to_one",
        indicator=True,
    )
    incomplete = merged[merged["_merge"] != "both"]
    if not incomplete.empty:
        raise ValueError(
            "NLDAS FORA/NOAH Gold covers different keys: "
            f"{incomplete[[spec.TIME_KEY, spec.GRID_KEY]].head(3).to_dict('records')}"
        )
    merged = merged.drop(columns=["_merge"])
    if not (
        merged["lat"].sub(merged["lat_noah"]).abs().le(1e-9).all()
        and merged["lon"].sub(merged["lon_noah"]).abs().le(1e-9).all()
    ):
        raise ValueError("NLDAS FORA/NOAH Gold coordinates disagree")
    merged = merged.drop(columns=["lat_noah", "lon_noah"])
    return merged


def _usdm_gold_base(root):
    root = Path(root)
    if root.name == "source=usdm" and root.is_dir():
        return root
    candidates = (
        root / "gold" / "source=usdm",
        root / "source=usdm",
        root / "products" / "gold" / "source=usdm",
    )
    for candidate in candidates:
        if candidate.is_dir():
            return candidate
    raise FileNotFoundError(f"USDM Gold product tree not found under: {root}")


def discover_usdm(gold_root):
    """Select one Gold CSV per week; newest build wins when a week has history."""
    base = _usdm_gold_base(gold_root)
    paths = {}
    alternatives = {}
    for directory in sorted(base.glob("week_date=*")):
        try:
            week = date.fromisoformat(directory.name.split("=", 1)[1])
        except ValueError as exc:
            raise ValueError(f"Invalid USDM Gold week directory: {directory}") from exc
        files = sorted(directory.glob("build=*/*.csv"))
        if not files:
            raise FileNotFoundError(f"USDM Gold week has no CSV product: {directory}")
        paths[week] = max(files, key=lambda path: (path.stat().st_mtime_ns, path.as_posix()))
        alternatives[week] = len(files)
    if not paths:
        raise FileNotFoundError(f"USDM Gold has no week products under: {base}")
    return UsdmSelection(paths=paths, alternatives=alternatives)


def read_usdm(paths):
    pd = _pandas()
    frames = []
    for week, path in sorted(paths.items()):
        frame = pd.read_csv(path, dtype={"grid": "string", "drought": "string"})
        _require_columns(frame, spec.USDM_REQUIRED, "USDM", path)
        frame[spec.TIME_KEY] = _week_dates(
            pd.to_datetime(
                frame["time"].astype("int64").astype(str), format="%Y%m%d", errors="raise"
            ),
            "USDM",
            path,
        )
        if _date_set(frame[spec.TIME_KEY]) != {week}:
            raise ValueError(f"USDM Gold week does not match its directory: {path}")
        frame = frame.rename(columns={"grid": spec.GRID_KEY})
        frame[spec.GRID_KEY] = frame[spec.GRID_KEY].astype("string")
        if frame[spec.GRID_KEY].isna().any() or frame[spec.GRID_KEY].str.strip().eq("").any():
            raise ValueError(f"USDM Gold has empty grid IDs: {path}")
        if frame["drought"].isna().any():
            raise ValueError(f"USDM Gold has missing drought values: {path}")
        allowed = {"0", "D0", "D1", "D2", "D3", "D4"}
        unexpected = sorted(set(frame["drought"]) - allowed)
        if unexpected:
            raise ValueError(f"USDM Gold has unknown drought values {unexpected}: {path}")
        _require_unique(frame, [spec.GRID_KEY], "USDM", path)
        frames.append(frame[[spec.TIME_KEY, spec.GRID_KEY, "drought"]])
    if not frames:
        raise ValueError("USDM Gold selection is empty")
    result = pd.concat(frames, ignore_index=True)
    _require_unique(result, [spec.TIME_KEY, spec.GRID_KEY], "USDM", "combined")
    return result


def noaa_path(gold_root):
    root = Path(gold_root)
    candidates = (
        root / "climate_weekly.parquet",
        root / "data" / "climate_weekly.parquet",
        root / "climate_weekly.csv",
        root / "data" / "climate_weekly.csv",
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise FileNotFoundError(f"NOAA Gold climate_weekly product not found under: {root}")


def read_noaa(gold_root):
    pd = _pandas()
    path = noaa_path(gold_root)
    if path.suffix.lower() == ".parquet":
        frame = pd.read_parquet(path, columns=list(spec.NOAA_REQUIRED))
    else:
        frame = pd.read_csv(path, usecols=list(spec.NOAA_REQUIRED))
    _require_columns(frame, spec.NOAA_REQUIRED, "NOAA", path)
    _require_unique(frame, [spec.TIME_KEY], "NOAA", path)
    frame[spec.TIME_KEY] = _week_dates(frame[spec.TIME_KEY], "NOAA", path)
    for column in spec.NOAA_SOURCE_COLUMNS:
        frame[column] = pd.to_numeric(frame[column], errors="raise")
    if frame[list(spec.NOAA_SOURCE_COLUMNS)].isna().any().any():
        raise ValueError(f"NOAA Gold has missing climate indices: {path}")
    return frame[[spec.TIME_KEY, *spec.NOAA_SOURCE_COLUMNS]]


def discover_usgs_run(gold_root):
    """Return the newest complete USGS Gold run."""
    root = Path(gold_root)
    if (root / "grid_weekly").is_dir():
        return root
    base = root / "medallion" / "gold"
    if not base.is_dir():
        raise FileNotFoundError(f"USGS Gold run tree not found under: {root}")
    runs = sorted(
        (path for path in base.iterdir() if path.is_dir()),
        key=lambda path: (path.stat().st_mtime_ns, path.name),
        reverse=True,
    )
    for run in runs:
        manifest = run / "manifest.json"
        if not manifest.is_file():
            continue
        payload = json.loads(manifest.read_text(encoding="utf-8"))
        if payload.get("status") == "complete" and payload.get("stage") == "gold":
            return run
    raise FileNotFoundError(f"USGS Gold has no complete run under: {base}")


def usgs_weeks(run):
    paths = {}
    for path in sorted((Path(run) / "grid_weekly").glob("year=*/*.parquet")):
        try:
            week = datetime.strptime(path.stem, "%Y%m%d").date()
        except ValueError as exc:
            raise ValueError(f"Invalid USGS Gold week file: {path}") from exc
        if week in paths:
            raise ValueError(f"Duplicate USGS Gold week: {week}")
        paths[week] = path
    if not paths:
        raise FileNotFoundError(f"USGS Gold run has no grid_weekly products: {run}")
    return paths


def read_usgs_year(run, year):
    pd = _pandas()
    files = sorted((Path(run) / "grid_weekly" / f"year={year}").glob("*.parquet"))
    if not files:
        return pd.DataFrame(columns=list(spec.USGS_REQUIRED))
    frames = []
    for path in files:
        frame = pd.read_parquet(path, columns=list(spec.USGS_REQUIRED))
        _require_columns(frame, spec.USGS_REQUIRED, "USGS", path)
        frame[spec.GRID_KEY] = frame[spec.GRID_KEY].astype("string")
        frame[spec.TIME_KEY] = _week_dates(frame[spec.TIME_KEY], "USGS", path)
        if _date_set(frame[spec.TIME_KEY]) != {datetime.strptime(path.stem, "%Y%m%d").date()}:
            raise ValueError(f"USGS Gold week does not match its file name: {path}")
        _require_unique(frame, [spec.GRID_KEY, spec.TIME_KEY], "USGS", path)
        for column in spec.USGS_REQUIRED:
            if column not in (spec.GRID_KEY, spec.TIME_KEY):
                frame[column] = pd.to_numeric(frame[column], errors="raise")
        frames.append(frame)
    result = pd.concat(frames, ignore_index=True)
    _require_unique(result, [spec.GRID_KEY, spec.TIME_KEY], "USGS", "combined")
    return result
