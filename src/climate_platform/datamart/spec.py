"""Gold -> warehouse merge contract.

One job: hold the canonical grain, source column maps and output column order shared by the
readers, the merge and the tests. No IO, no pandas import, no dataset science.
"""

from __future__ import annotations

GRID_KEY = "grid_id"
TIME_KEY = "week_date"
R25 = "R25"

DEFAULT_NAME = "gold_merged"
COMPLETE_MARKER = "_complete.json"

NLDAS_PRODUCT_COLUMNS = {
    "FORA": ("apcp", "pevap"),
    "NOAH": (
        "evp",
        "pevpr",
        "soilm",
        "ssrun",
        "tsoil",
        "lai",
        "snod",
        "snom",
        "snowc",
        "weasd",
    ),
}
NLDAS_VARIABLES = (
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
)

NOAA_SOURCE_COLUMNS = ("ao", "nao", "pna", "enso", "enso14", "enso28", "enso84")
NOAA_OUTPUT_COLUMNS = ("pna", "nao", "ao", "enso", "enso14", "enso28", "enso84")

USGS_WINDOWS = (7, 14, 28)
USGS_HUC_LEVELS = (8, 6, 4)
USGS_DIRECT = {f"percFlow{window}day": f"p{window}" for window in USGS_WINDOWS}

USGS_HUC_MEAN = {}
USGS_HUC_IDW = {}
for _window in USGS_WINDOWS:
    for _level in USGS_HUC_LEVELS:
        USGS_HUC_MEAN[f"avg.HUC{_level}.{_window}day"] = f"mean_huc{_level}_{_window}"
        USGS_HUC_IDW[f"avgDist.HUC{_level}.{_window}day"] = f"idw_huc{_level}_{_window}"
HUC_COLUMNS = tuple(
    column
    for window in USGS_WINDOWS
    for level in USGS_HUC_LEVELS
    for column in (f"avg.HUC{level}.{window}day", f"avgDist.HUC{level}.{window}day")
)

USDM_REQUIRED = ("time", "grid", "drought")
NOAA_REQUIRED = (TIME_KEY, *NOAA_SOURCE_COLUMNS)
USGS_REQUIRED = (
    GRID_KEY,
    TIME_KEY,
    "p7",
    "p14",
    "p28",
    *USGS_HUC_MEAN.values(),
    *USGS_HUC_IDW.values(),
)

OUTPUT_COLUMNS = (
    "time",
    "grid",
    "lon",
    "lat",
    "drought",
    *NLDAS_VARIABLES,
    *USGS_DIRECT,
    *HUC_COLUMNS,
    *NOAA_OUTPUT_COLUMNS,
)
NUMERIC_COLUMNS = (
    "lon",
    "lat",
    *NLDAS_VARIABLES,
    *USGS_DIRECT,
    *HUC_COLUMNS,
    *NOAA_OUTPUT_COLUMNS,
)

FORMATS = ("csv", "parquet", "both")
