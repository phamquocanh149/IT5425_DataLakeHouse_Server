"""Pure merge of one year of Gold frames into the reference warehouse grain.

One job: join NLDAS (grid + climate), USDM (drought), USGS (streamflow percentiles) and NOAA
(weekly teleconnection indices) on ``(week_date, grid_id)`` and return the exact column order
used by the reference ``USDMDataAvg.csv`` manifest.
"""

from __future__ import annotations

import re

from climate_platform.datamart import spec

_GRID_PATTERN = re.compile(r"^([A-Z]+)(\d+)$")


def grid_order(grid_ids):
    """Natural order used by the reference grid listing: C6..C61, D2..., Z..., AA10..."""
    ids = sorted({str(value) for value in grid_ids})

    def key(value):
        match = _GRID_PATTERN.match(value)
        if not match:
            return (99, value, 0)
        prefix, number = match.groups()
        return (len(prefix), prefix, int(number))

    return sorted(ids, key=key)


def _require_weeks(frame, weeks, source):
    observed = set(frame[spec.TIME_KEY].dt.date)
    expected = set(weeks)
    missing = sorted(expected - observed)
    extra = sorted(observed - expected)
    if missing or extra:
        raise ValueError(
            f"{source} Gold week coverage mismatch; missing={missing[:5]} extra={extra[:5]}"
        )


def _require_grid(frame, weeks, grid, source):
    present = frame[spec.GRID_KEY].astype(str)
    expected = set(grid)
    observed = set(present)
    missing = sorted(expected - observed)
    if missing:
        raise ValueError(f"{source} Gold is missing grid cells: {missing[:5]}")
    counts = frame.groupby(spec.TIME_KEY)[spec.GRID_KEY].nunique()
    if not counts.eq(len(expected)).all():
        raise ValueError(f"{source} Gold grid is incomplete for at least one week")


def merge_year(nldas, usdm, usgs, noaa, *, weeks, grid, keep_r25=False):
    """Join one year of normalized Gold frames; inputs are already validated by readers."""
    pd = _pandas()
    weeks = sorted(weeks)
    grid = list(grid)
    expected_columns = list(spec.OUTPUT_COLUMNS)

    nldas = nldas[nldas[spec.TIME_KEY].dt.date.isin(weeks)].copy()
    if not keep_r25:
        nldas = nldas[nldas[spec.GRID_KEY].astype(str) != spec.R25]
    _require_weeks(nldas, weeks, "NLDAS")
    _require_grid(nldas, weeks, grid, "NLDAS")

    usdm = usdm[usdm[spec.TIME_KEY].dt.date.isin(weeks)].copy()
    if not keep_r25:
        usdm = usdm[usdm[spec.GRID_KEY].astype(str) != spec.R25]
    _require_weeks(usdm, weeks, "USDM")
    _require_grid(usdm, weeks, grid, "USDM")

    usgs = usgs[usgs[spec.TIME_KEY].dt.date.isin(weeks)].copy()
    if not keep_r25:
        usgs = usgs[usgs[spec.GRID_KEY].astype(str) != spec.R25]
    _require_weeks(usgs, weeks, "USGS")
    _require_grid(usgs, weeks, grid, "USGS")

    noaa = noaa[noaa[spec.TIME_KEY].dt.date.isin(weeks)].copy()
    _require_weeks(noaa, weeks, "NOAA")

    frame = nldas.merge(
        usdm[[spec.TIME_KEY, spec.GRID_KEY, "drought"]],
        on=[spec.TIME_KEY, spec.GRID_KEY],
        how="left",
        validate="one_to_one",
        indicator=True,
    )
    if (frame["_merge"] != "both").any():
        raise ValueError("USDM Gold does not cover every NLDAS week/grid row")
    frame = frame.drop(columns=["_merge"])

    frame = frame.merge(
        usgs,
        on=[spec.TIME_KEY, spec.GRID_KEY],
        how="left",
        validate="one_to_one",
        indicator=True,
    )
    if (frame["_merge"] != "both").any():
        raise ValueError("USGS Gold does not cover every NLDAS week/grid row")
    frame = frame.drop(columns=["_merge"])

    frame = frame.merge(
        noaa[[spec.TIME_KEY, *spec.NOAA_SOURCE_COLUMNS]],
        on=spec.TIME_KEY,
        how="left",
        validate="many_to_one",
        indicator=True,
    )
    if (frame["_merge"] != "both").any():
        raise ValueError("NOAA Gold does not cover every warehouse week")
    frame = frame.drop(columns=["_merge"])

    if frame["drought"].isna().any():
        raise ValueError("USDM Gold contains missing drought values")
    output = pd.DataFrame(
        {
            "time": frame[spec.TIME_KEY].dt.strftime("%Y%m%d").astype("int64"),
            "grid": frame[spec.GRID_KEY].astype(str),
            "lon": frame["lon"],
            "lat": frame["lat"],
            "drought": frame["drought"].astype(str),
        }
    )
    for column in spec.NLDAS_VARIABLES:
        output[column] = frame[column]
    for target, source in spec.USGS_DIRECT.items():
        output[target] = frame[source]
    for target in spec.HUC_COLUMNS:
        source = spec.USGS_HUC_MEAN.get(target, spec.USGS_HUC_IDW.get(target))
        output[target] = frame[source]
    for target in spec.NOAA_OUTPUT_COLUMNS:
        output[target] = frame[target]

    if list(output.columns) != expected_columns:
        raise ValueError("Warehouse merge produced an unexpected column order")
    if output[list(spec.NLDAS_VARIABLES)].isna().any().any():
        raise ValueError("NLDAS Gold contains missing weekly values")
    if output[["drought"]].isna().any().any():
        raise ValueError("USDM Gold contains missing drought values")
    if output[list(spec.NOAA_OUTPUT_COLUMNS)].isna().any().any():
        raise ValueError("NOAA Gold contains missing weekly indices")

    for column in spec.NUMERIC_COLUMNS:
        output[column] = pd.to_numeric(output[column], errors="raise").astype("float64")
    ranks = {grid_id: rank for rank, grid_id in enumerate(grid)}
    output["_grid_rank"] = output["grid"].astype(str).map(ranks)
    if output["_grid_rank"].isna().any():
        raise ValueError("Warehouse merge contains a grid outside the NLDAS reference")
    output = output.sort_values(["time", "_grid_rank"], ignore_index=True).drop(
        columns=["_grid_rank"]
    )
    return output


def _pandas():
    from climate_platform.datamart.readers import _pandas as pandas

    return pandas()
