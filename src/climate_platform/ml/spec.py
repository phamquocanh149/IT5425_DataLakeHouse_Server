"""Canonical contract for the 130-feature Random Forest drought prediction model.

Matches the shared feature schema of ``random_forest_usdm_improved.ipynb`` and
``model_checkpoint.joblib``:
- Uses all 42 base numeric columns from the merged weekly warehouse (lon, lat, 12 NLDAS,
  21 USGS, 7 NOAA) — does NOT require USDM ``drought`` labels at inference time.
- Adds 2 cyclical seasonality features (``season_sin``, ``season_cos``).
- Adds 44 strictly causal history features (``lag1``, ``delta1``, ``mean4``, ``mean12``)
  across the 11 NLDAS/USGS ``HISTORY_COLUMNS``.
- Adds 42 missingness indicator flags (``<col>_missing``) matching the exact base column order.

No IO, no pandas/scikit-learn imports.
"""

from __future__ import annotations

from climate_platform.datamart import spec as datamart_spec

MODEL_NAME = "drought_rf"
MODEL_VERSION_SCHEMA = 2
HORIZON_WEEKS = 1
FORECAST_DAYS = 7
REQUIRED_SOURCES = ("nldas", "usgs", "noaa", "usdm")
INFERENCE_SOURCES = ("nldas", "usgs", "noaa")

# USDM labels 0,D0..D4 map onto ordinal severity levels 0..5 (aligned with serving/usdm.py).
LEVEL_LABELS = ("0", "D0", "D1", "D2", "D3", "D4")
LEVEL_MAP = {label: index for index, label in enumerate(LEVEL_LABELS)}
NUM_CLASSES = len(LEVEL_LABELS)
PROBABILITY_COLUMNS = ("prob_0", "prob_d0", "prob_d1", "prob_d2", "prob_d3", "prob_d4")

# Base 42 numeric columns in exact warehouse / checkpoint order.
BASE_NUMERIC_COLUMNS = tuple(datamart_spec.NUMERIC_COLUMNS)
NLDAS_BASE_FEATURES = tuple(datamart_spec.NLDAS_VARIABLES)
USGS_FEATURES = (*datamart_spec.USGS_DIRECT, *datamart_spec.HUC_COLUMNS)
NOAA_FEATURES = tuple(datamart_spec.NOAA_OUTPUT_COLUMNS)
SPATIAL_BASE_FEATURES = ("lon", "lat")

# 11 climate/hydrology columns with 1-week lag/delta and 4/12-week causal rolling means.
HISTORY_COLUMNS = (
    "apcp",
    "evp",
    "pevap",
    "pevpr",
    "soilm",
    "ssrun",
    "tsoil",
    "lai",
    "percFlow7day",
    "percFlow14day",
    "percFlow28day",
)
ROLLING_WEEKS = (4, 12)
RECOMMENDED_HISTORY_WEEKS = 12

SEASONAL_FEATURES = ("season_sin", "season_cos")
HISTORY_FEATURES = tuple(
    name
    for col in HISTORY_COLUMNS
    for name in (
        f"{col}_lag1",
        f"{col}_delta1",
        *(f"{col}_mean{weeks}" for weeks in ROLLING_WEEKS),
    )
)
MISSING_FLAG_FEATURES = tuple(f"{col}_missing" for col in BASE_NUMERIC_COLUMNS)

# Exact 130-feature order matching ``model_checkpoint.joblib["features"]``.
FEATURE_COLUMNS = (
    *BASE_NUMERIC_COLUMNS,
    *SEASONAL_FEATURES,
    *HISTORY_FEATURES,
    *MISSING_FLAG_FEATURES,
)

# Raw warehouse columns required from each of the 4 datasets.
RAW_SOURCE_COLUMNS = {
    "nldas": NLDAS_BASE_FEATURES,
    "usgs": USGS_FEATURES,
    "noaa": NOAA_FEATURES,
    "usdm": ("drought",),
}


def _source_of_base_column(column: str) -> str:
    if column in NLDAS_BASE_FEATURES:
        return "nldas"
    if column in USGS_FEATURES:
        return "usgs"
    if column in NOAA_FEATURES:
        return "noaa"
    return "spatial_temporal"


def _source_of_feature(feature: str) -> str:
    if feature in SEASONAL_FEATURES:
        return "spatial_temporal"
    if feature.endswith("_missing"):
        return _source_of_base_column(feature[: -len("_missing")])
    for suffix in ("_lag1", "_delta1", "_mean4", "_mean12"):
        if feature.endswith(suffix):
            return _source_of_base_column(feature[: -len(suffix)])
    return _source_of_base_column(feature)


FEATURE_TO_SOURCE = {feature: _source_of_feature(feature) for feature in FEATURE_COLUMNS}
SOURCE_FEATURE_GROUPS = {
    source: tuple(f for f in FEATURE_COLUMNS if FEATURE_TO_SOURCE[f] == source)
    for source in ("nldas", "usgs", "noaa", "spatial_temporal")
}

# Training & chronological evaluation defaults (matching random_forest_usdm_improved.ipynb).
MIN_TRAIN_WEEKS = 12
MIN_VAL_WEEKS = 4
VAL_FRACTION = 0.2

DEFAULT_RF_PARAMS = {
    "n_estimators": 200,
    "max_depth": 24,
    "min_samples_leaf": 5,
    "max_features": "sqrt",
    "random_state": 42,
    "n_jobs": -1,
}

# Artifact and state file names.
MODEL_FILENAME = "model.joblib"
CHECKPOINT_FILENAME = "model_checkpoint.joblib"
METRICS_FILENAME = "metrics.json"
MODEL_CARD_FILENAME = "model_card.json"
TRAIN_STATE_FILENAME = "_drought_rf_train_state.json"
TRAIN_LOCK_FILENAME = ".drought-rf-train.lock"
FORECAST_LOCK_FILENAME = ".drought-rf-forecast.lock"
MODELS_S3_ROOT = "models"


def label_of(level: int) -> str:
    idx = int(level)
    if idx < 0 or idx >= NUM_CLASSES:
        raise ValueError(f"Unknown drought severity level: {level!r}")
    return LEVEL_LABELS[idx]


def level_of(label) -> int:
    key = str(label).strip().upper()
    if key not in LEVEL_MAP:
        raise ValueError(f"Unknown USDM drought label: {label!r}")
    return LEVEL_MAP[key]
