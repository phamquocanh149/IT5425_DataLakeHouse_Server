"""Tests for chronological RF training, 6-class aligned prediction, and MinIO publication."""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path

import joblib
import numpy as np
import pytest

from climate_platform.ml import features, predict, publish, spec, train
from tests.ml.conftest import (
    make_synthetic_warehouse_df,
    write_synthetic_grid_reference,
    write_synthetic_warehouse,
)


class _FakeLayerStore:
    def __init__(self, root: Path):
        self.root = root
        self.calls: list[dict] = []

    def publish(self, path, key, *, content_type="application/octet-stream"):
        source = Path(path)
        data = source.read_bytes()
        dest = self.root / key
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, dest)
        self.calls.append({"path": source, "key": key, "content_type": content_type})
        return {
            "key": key,
            "sha256": hashlib.sha256(data).hexdigest(),
            "size_bytes": len(data),
            "uploaded": True,
        }

    def download(self, key, destination, *, expected_size=None, expected_sha256=None):
        source = self.root / key
        data = source.read_bytes()
        if expected_size is not None and len(data) != expected_size:
            raise ValueError("size mismatch")
        if expected_sha256 is not None and hashlib.sha256(data).hexdigest() != expected_sha256:
            raise ValueError("sha256 mismatch")
        dest = Path(destination)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        return dest


def test_chronological_split_strictly_orders_weeks_without_leakage():
    df = make_synthetic_warehouse_df(num_weeks=18)
    feat = features.build_feature_frame(df)
    labeled, _latest = features.split_supervised_and_latest(feat)

    train_df, val_df, info = train.chronological_split(
        labeled, min_train_weeks=12, min_val_weeks=4, val_fraction=0.2
    )

    assert train_df["week_date"].max() < val_df["week_date"].min()
    assert set(train_df["week_date"]).isdisjoint(set(val_df["week_date"]))
    assert info["train_weeks"] + info["val_weeks"] == info["total_labeled_weeks"]
    assert info["val_weeks"] >= 4


def test_chronological_split_rejects_insufficient_weeks():
    df = make_synthetic_warehouse_df(num_weeks=6)
    feat = features.build_feature_frame(df)
    labeled, _ = features.split_supervised_and_latest(feat)

    with pytest.raises(ValueError, match="Not enough labeled weeks"):
        train.chronological_split(labeled, min_train_weeks=12, min_val_weeks=4)


def test_train_and_save_writes_unified_checkpoint_baselines_and_source_importances(tmp_path):
    warehouse = write_synthetic_warehouse(
        tmp_path / "warehouse" / "gold_merged.parquet", num_weeks=18
    )
    model_dir = tmp_path / "models" / "drought_rf"

    report = train.train_and_save(
        warehouse,
        model_dir,
        warehouse_fingerprint="fp-abc",
        params={"n_estimators": 25, "max_depth": 8, "min_samples_leaf": 1, "n_jobs": 1},
        log=lambda *_: None,
    )

    assert report["status"] == "complete"
    assert (model_dir / spec.MODEL_FILENAME).is_file()
    assert (model_dir / spec.METRICS_FILENAME).is_file()
    assert (model_dir / spec.MODEL_CARD_FILENAME).is_file()

    # Unified checkpoint dict matches notebook ``model_checkpoint.joblib`` contract.
    ckpt = joblib.load(model_dir / spec.MODEL_FILENAME)
    assert isinstance(ckpt, dict)
    assert ckpt["features"] == list(spec.FEATURE_COLUMNS)
    assert ckpt["labels"] == list(spec.LEVEL_LABELS)
    assert ckpt["forecast_days"] == 7
    assert "pipeline" in ckpt

    card = json.loads((model_dir / spec.MODEL_CARD_FILENAME).read_text(encoding="utf-8"))
    assert card["required_sources"] == ["nldas", "usgs", "noaa", "usdm"]
    assert card["requires_drought_at_inference"] is False
    assert card["feature_count"] == 130
    assert card["warehouse_fingerprint"] == "fp-abc"

    by_source = card["feature_importance_by_source"]
    assert set(by_source) == {"nldas", "usgs", "noaa", "spatial_temporal"}
    assert sum(by_source.values()) == pytest.approx(1.0, abs=1e-3)

    metrics = json.loads((model_dir / spec.METRICS_FILENAME).read_text(encoding="utf-8"))
    val = metrics["validation"]
    assert 0.0 <= val["accuracy"] <= 1.0
    assert 0.0 <= val["error_ge_2_rate"] <= 1.0
    assert "majority_class" in val["baselines"]
    assert "persistence_usdm" in val["baselines"]
    assert len(val["confusion_matrix"]) == 6
    assert all(len(row) == 6 for row in val["confusion_matrix"])


def test_predict_next_week_works_without_drought_column_and_aligns_six_classes(tmp_path):
    warehouse = write_synthetic_warehouse(
        tmp_path / "warehouse" / "gold_merged.parquet",
        num_weeks=16,
        allowed_levels=(0, 1, 2),
    )
    model_dir = tmp_path / "models" / "drought_rf"
    grid_ref = write_synthetic_grid_reference(tmp_path / "grid" / "reference.parquet")

    train.train_and_save(
        warehouse,
        model_dir,
        params={"n_estimators": 20, "max_depth": 6, "min_samples_leaf": 1, "n_jobs": 1},
        log=lambda *_: None,
    )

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
    assert meta["requires_drought_at_inference"] is False
    assert meta["insufficient_history_warning"] is False
    assert meta["as_of_week"] < meta["target_week"]
    assert set(regions_df["region_id"]) == {"ENC", "NE", "NW", "SE", "W"}


def test_predict_frame_supports_notebook_model_checkpoint_filename(tmp_path):
    warehouse = write_synthetic_warehouse(
        tmp_path / "warehouse" / "gold_merged.parquet", num_weeks=16
    )
    model_dir = tmp_path / "models" / "drought_rf"
    train.train_and_save(
        warehouse,
        model_dir,
        params={"n_estimators": 15, "max_depth": 6, "min_samples_leaf": 1, "n_jobs": 1},
        log=lambda *_: None,
    )
    # Copy as notebook-style ``model_checkpoint.joblib`` without a sibling model_card.json.
    notebook_dir = tmp_path / "notebook_artifacts"
    notebook_dir.mkdir()
    shutil.copy2(model_dir / spec.MODEL_FILENAME, notebook_dir / spec.CHECKPOINT_FILENAME)

    df_no_drought = make_synthetic_warehouse_df(num_weeks=16).drop(columns=["drought"])
    preds = predict.predict_frame(df_no_drought, notebook_dir)
    assert len(preds) == 6
    assert set(preds["predicted_label"]) <= set(spec.LEVEL_LABELS)


def test_publish_and_download_model_uploads_pointer_last(tmp_path):
    warehouse = write_synthetic_warehouse(
        tmp_path / "warehouse" / "gold_merged.parquet", num_weeks=16
    )
    model_dir = tmp_path / "models" / "drought_rf"
    report = train.train_and_save(
        warehouse,
        model_dir,
        params={"n_estimators": 15, "max_depth": 6, "min_samples_leaf": 1, "n_jobs": 1},
        log=lambda *_: None,
    )
    store = _FakeLayerStore(tmp_path / "s3")

    pub = publish.publish_model(model_dir, store, log=lambda *_: None)

    keys = [call["key"] for call in store.calls]
    prefix = f"models/drought_rf/version={report['model_id']}"
    assert keys[:3] == [
        f"{prefix}/model.joblib",
        f"{prefix}/metrics.json",
        f"{prefix}/model_card.json",
    ]
    assert keys[-1] == "models/drought_rf/current.json"
    assert pub["pointer"] == "models/drought_rf/current.json"

    restored_dir = tmp_path / "restored"
    dl = publish.download_current_model(store, restored_dir, log=lambda *_: None)
    assert dl["model_id"] == report["model_id"]
    assert (restored_dir / spec.MODEL_FILENAME).is_file()
    assert (restored_dir / spec.MODEL_CARD_FILENAME).is_file()
