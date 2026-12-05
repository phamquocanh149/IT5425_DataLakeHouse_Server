"""Tests for checkpoint loading, caching, metadata extraction, and 6-class aligned prediction."""

from __future__ import annotations

import numpy as np
import pytest

from climate_platform.ml import predict, spec
from tests.ml.conftest import (
    make_synthetic_warehouse_df,
    write_synthetic_checkpoint,
    write_synthetic_grid_reference,
    write_synthetic_warehouse,
)


def test_load_model_bundle_reads_checkpoint_caches_and_extracts_metadata(tmp_path):
    predict.clear_model_cache()
    model_dir = tmp_path / "models" / "drought_rf"
    ckpt_path = write_synthetic_checkpoint(
        model_dir / spec.CHECKPOINT_FILENAME, sklearn_version="1.6.1"
    )

    est1, card1 = predict.load_model_bundle(model_dir)
    est2, card2 = predict.load_model_bundle(ckpt_path)

    # Same cached estimator instance within process.
    assert est1 is est2
    assert card1["checkpoint_file"] == spec.CHECKPOINT_FILENAME
    assert len(card1["checkpoint_sha256"]) == 64
    assert card1["feature_columns"] == list(spec.FEATURE_COLUMNS)
    assert card1["hyperparameters"]["n_estimators"] == 15

    by_source = card1["feature_importance_by_source"]
    assert set(by_source) == {"nldas", "usgs", "noaa", "spatial_temporal"}
    assert sum(by_source.values()) == pytest.approx(1.0, abs=1e-3)
    assert len(card1["top_feature_importances"]) == 15
    assert card1 == card2


def test_predict_next_week_works_without_drought_column_and_aligns_six_classes(tmp_path):
    predict.clear_model_cache()
    model_dir = tmp_path / "models" / "drought_rf"
    write_synthetic_checkpoint(
        model_dir / spec.CHECKPOINT_FILENAME,
        num_weeks=16,
        allowed_levels=(0, 1, 2),
    )
    grid_ref = write_synthetic_grid_reference(tmp_path / "grid" / "reference.parquet")

    # Inference input without any ``drought`` column must succeed.
    no_drought_df = make_synthetic_warehouse_df(num_weeks=16, allowed_levels=(0, 1, 2)).drop(
        columns=["drought"]
    )
    no_drought_path = tmp_path / "inference_only.parquet"
    no_drought_df.to_parquet(no_drought_path, index=False)

    cells_df, regions_df, meta = predict.predict_next_week(
        no_drought_path, model_dir, grid_reference_path=grid_ref
    )

    assert len(cells_df) == 6
    assert cells_df["current_level"].isna().all()
    assert set(spec.PROBABILITY_COLUMNS) <= set(cells_df.columns)
    prob_sums = cells_df[list(spec.PROBABILITY_COLUMNS)].sum(axis=1).to_numpy()
    assert np.allclose(prob_sums, 1.0, atol=1e-4)
    assert (cells_df[["prob_d2", "prob_d3", "prob_d4"]].to_numpy() == 0.0).all()

    assert meta["horizon_weeks"] == 1
    assert meta["forecast_days"] == 7
    assert meta["requires_drought_at_inference"] is False
    assert meta["insufficient_history_warning"] is False
    assert meta["as_of_week"] < meta["target_week"]
    assert meta["checkpoint_file"] == spec.CHECKPOINT_FILENAME
    assert set(regions_df["region_id"]) == {"ENC", "NE", "NW", "SE", "W"}


def test_predict_flags_insufficient_history_and_supports_issue_date(tmp_path):
    predict.clear_model_cache()
    ckpt_path = write_synthetic_checkpoint(tmp_path / spec.CHECKPOINT_FILENAME, num_weeks=16)
    wh_path = write_synthetic_warehouse(tmp_path / "short.parquet", num_weeks=5)

    cells_df, _regions_df, meta = predict.predict_next_week(wh_path, ckpt_path)
    assert len(cells_df) == 6
    assert meta["history_weeks_available"] == 4
    assert meta["insufficient_history_warning"] is True

    # Score an explicit historical issue_date.
    cells_early, _regions_early, meta_early = predict.predict_next_week(
        wh_path, ckpt_path, issue_date="2024-01-16"
    )
    assert meta_early["as_of_week"] == "2024-01-16"
    assert meta_early["target_week"] == "2024-01-23"
    assert len(cells_early) == 6


def test_predict_frame_scores_in_memory_dataframe(tmp_path):
    predict.clear_model_cache()
    ckpt_path = write_synthetic_checkpoint(tmp_path / spec.CHECKPOINT_FILENAME, num_weeks=16)
    df_no_drought = make_synthetic_warehouse_df(num_weeks=16).drop(columns=["drought"])

    preds = predict.predict_frame(df_no_drought, ckpt_path)
    assert len(preds) == 6
    assert set(preds["predicted_label"]) <= set(spec.LEVEL_LABELS)
