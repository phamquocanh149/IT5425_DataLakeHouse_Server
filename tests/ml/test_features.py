"""Tests for source validation and strictly causal 130-feature engineering for inference."""

from __future__ import annotations

import numpy as np
import pytest

from climate_platform.ml import features, spec
from tests.ml.conftest import make_synthetic_warehouse_df


def test_validate_four_sources_passes_when_all_four_present():
    df = make_synthetic_warehouse_df(num_weeks=10)
    coverage = features.validate_four_sources(df, require_drought=True)

    assert set(coverage) == set(spec.REQUIRED_SOURCES)
    assert all(entry["non_null_ratio"] > 0.0 for entry in coverage.values())


def test_validate_inference_sources_allows_missing_drought_column():
    df = make_synthetic_warehouse_df(num_weeks=6).drop(columns=["drought"])
    coverage = features.validate_four_sources(df, require_drought=False)

    assert set(coverage) == set(spec.INFERENCE_SOURCES)


@pytest.mark.parametrize(
    ("drop_col", "expected_source"),
    [
        ("soilm", "nldas"),
        ("percFlow7day", "usgs"),
        ("enso", "noaa"),
        ("drought", "usdm"),
    ],
)
def test_validate_four_sources_fails_closed_when_any_source_column_missing(
    drop_col, expected_source
):
    df = make_synthetic_warehouse_df(num_weeks=6).drop(columns=[drop_col])
    with pytest.raises(ValueError, match=expected_source):
        features.validate_four_sources(df, require_drought=True)


@pytest.mark.parametrize("source", ["nldas", "usgs", "noaa"])
def test_validate_four_sources_fails_closed_when_any_source_all_nan(source):
    df = make_synthetic_warehouse_df(num_weeks=6)
    for col in spec.RAW_SOURCE_COLUMNS[source]:
        df[col] = np.nan
    with pytest.raises(ValueError, match=source):
        features.validate_four_sources(df, require_drought=False)


def test_build_features_produces_exact_130_columns_without_drought():
    df = make_synthetic_warehouse_df(num_weeks=15).drop(columns=["drought"])
    x = features.build_features(df)

    assert len(spec.FEATURE_COLUMNS) == 130
    assert list(x.columns) == list(spec.FEATURE_COLUMNS)
    assert all(str(dtype) == "float32" for dtype in x.dtypes)
    assert x["percFlow7day_missing"].isin([0.0, 1.0]).all()


def test_causal_lags_respect_exact_7_day_spacing():
    # Drop week index 5 so week 4 -> week 6 is a 14-day gap.
    df = make_synthetic_warehouse_df(num_weeks=10, drop_week_index=5)
    feat = features.build_feature_frame(df, require_drought=False)

    cell = feat[feat["grid"] == "M20"].sort_values("week_date").reset_index(drop=True)
    # Row 0 has no prior lag1; row 1 has soilm_lag1 == row 0 soilm.
    assert np.isnan(cell.loc[0, "soilm_lag1"])
    assert cell.loc[1, "soilm_lag1"] == pytest.approx(cell.loc[0, "soilm"], rel=1e-5)
    assert cell.loc[1, "soilm_delta1"] == pytest.approx(
        cell.loc[1, "soilm"] - cell.loc[0, "soilm"], rel=1e-5
    )

    # Across the dropped week (row index 4 is week 4, row index 5 is week 6):
    # week 6 must NOT get week 4 as soilm_lag1 (14-day gap != 7 days).
    assert np.isnan(cell.loc[5, "soilm_lag1"])
    assert np.isnan(cell.loc[5, "soilm_delta1"])
    # Week 6's causal mean4 still averages valid calendar offsets -2, -3, -4 (weeks 4, 3, 2).
    expected_mean4 = np.mean([cell.loc[4, "soilm"], cell.loc[3, "soilm"], cell.loc[2, "soilm"]])
    assert cell.loc[5, "soilm_mean4"] == pytest.approx(expected_mean4, rel=1e-5)


def test_select_issue_slice_picks_latest_or_requested_week():
    df = make_synthetic_warehouse_df(num_weeks=8)
    feat = features.build_feature_frame(df, require_drought=False)

    latest = features.select_issue_slice(feat)
    assert len(latest) == df["grid"].nunique()
    assert latest["week_date"].nunique() == 1
    assert latest["week_date"].iloc[0] == feat["week_date"].max()

    third_week = sorted(feat["week_date"].unique())[2]
    chosen = features.select_issue_slice(feat, issue_date=third_week.strftime("%Y-%m-%d"))
    assert len(chosen) == df["grid"].nunique()
    assert chosen["week_date"].iloc[0] == third_week
