"""Batch 1-week-ahead (t+7 days) drought inference from the trained Random Forest checkpoint.

One job: load either a server-trained ``model.joblib`` bundle or a notebook
``model_checkpoint.joblib`` dict, build the exact 130 causal features without requiring USDM
``drought`` labels, score the requested (or latest) issue week via ``pipeline.predict_proba()``,
and produce cell-level + NOAA-region summaries for the versioned serving layer.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from climate_platform.medallion.io import read_json
from climate_platform.ml import features, spec
from climate_platform.serving.grid import nearest_region


def _joblib_and_sklearn():
    try:
        import joblib
        import sklearn
    except ModuleNotFoundError as exc:
        raise RuntimeError(
            "Loading the drought Random Forest model requires joblib and scikit-learn; "
            "install requirements-ml.txt or the project's 'ml' extra"
        ) from exc
    return joblib, sklearn


def resolve_model_paths(model_path: str | Path) -> tuple[Path, Path | None]:
    """Resolve a model directory (``model.joblib`` or ``model_checkpoint.joblib``) or file."""
    target = Path(model_path)
    if target.is_dir():
        for candidate_name in (spec.MODEL_FILENAME, spec.CHECKPOINT_FILENAME):
            model_file = target / candidate_name
            if model_file.is_file():
                card_file = target / spec.MODEL_CARD_FILENAME
                return model_file, card_file if card_file.is_file() else None
        raise FileNotFoundError(
            f"No {spec.MODEL_FILENAME} or {spec.CHECKPOINT_FILENAME} found in {target}"
        )
    if not target.is_file():
        raise FileNotFoundError(f"Model artifact not found: {target}")
    sibling_card = target.parent / spec.MODEL_CARD_FILENAME
    return target, sibling_card if sibling_card.is_file() else None


def load_model_bundle(model_path: str | Path) -> tuple[object, dict]:
    """Load the serialized Pipeline (from unified checkpoint dict or bare pipeline) and metadata."""
    joblib, sklearn = _joblib_and_sklearn()
    model_file, card_file = resolve_model_paths(model_path)
    loaded = joblib.load(model_file)

    checkpoint_meta: dict = {}
    if isinstance(loaded, dict) and "pipeline" in loaded:
        estimator = loaded["pipeline"]
        checkpoint_meta = {k: v for k, v in loaded.items() if k != "pipeline"}
    else:
        estimator = loaded

    if card_file is not None:
        card = read_json(card_file)
    else:
        card = {
            "model_name": spec.MODEL_NAME,
            "model_id": str(checkpoint_meta.get("model_id") or model_file.stem),
            "algorithm": "RandomForestClassifier",
            "horizon_weeks": spec.HORIZON_WEEKS,
            "forecast_days": int(checkpoint_meta.get("forecast_days") or spec.FORECAST_DAYS),
            "required_sources": list(spec.REQUIRED_SOURCES),
            "inference_sources": list(spec.INFERENCE_SOURCES),
            "requires_drought_at_inference": False,
            "feature_columns": list(checkpoint_meta.get("features") or spec.FEATURE_COLUMNS),
            "labels": list(checkpoint_meta.get("labels") or spec.LEVEL_LABELS),
            "train_target_end": checkpoint_meta.get("train_target_end"),
            "sklearn_version": checkpoint_meta.get("sklearn_version"),
        }

    expected_features = list(
        checkpoint_meta.get("features") or card.get("feature_columns") or spec.FEATURE_COLUMNS
    )
    missing_features = [col for col in expected_features if col not in spec.FEATURE_COLUMNS]
    if missing_features:
        raise ValueError(
            f"Model expects unsupported features not in 130-feature contract: "
            f"{missing_features[:5]}"
        )
    card["feature_columns"] = expected_features

    trained_sk = checkpoint_meta.get("sklearn_version") or (
        (card.get("runtime_versions") or {}).get("scikit_learn") or card.get("sklearn_version")
    )
    if trained_sk and str(trained_sk) != sklearn.__version__:
        card["sklearn_version_mismatch"] = {
            "trained_with": str(trained_sk),
            "loaded_with": sklearn.__version__,
        }
    return estimator, card


def _classifier_classes(estimator):
    classes = getattr(estimator, "classes_", None)
    if classes is None and hasattr(estimator, "named_steps"):
        step = estimator.named_steps.get("classifier") or estimator.named_steps.get("rf")
        classes = getattr(step, "classes_", None)
    if classes is None:
        raise ValueError("Loaded estimator does not expose classes_")
    return classes


def _aligned_probabilities(estimator, x_frame):
    """Return an (N, 6) probability array aligned to USDM severity levels 0..5."""
    np = features._numpy()
    raw = estimator.predict_proba(x_frame)
    classes = _classifier_classes(estimator)
    probs = np.zeros((len(x_frame), spec.NUM_CLASSES), dtype="float64")
    for col_index, cls in enumerate(classes):
        idx = int(cls)
        if 0 <= idx < spec.NUM_CLASSES:
            probs[:, idx] = raw[:, col_index]
    return probs


def _annotate_regions(cells_df, grid_reference_path: str | Path | None):
    """Attach canonical region/state/corn metadata from ``serving/grid/reference.parquet``."""
    pd = features._pandas()
    frame = cells_df.copy()
    if grid_reference_path is not None and Path(grid_reference_path).is_file():
        ref = pd.read_parquet(grid_reference_path)
        keep = [c for c in ("cell_id", "region", "state", "corn") if c in ref.columns]
        if "cell_id" in keep:
            ref = ref[keep].copy()
            ref["cell_id"] = ref["cell_id"].astype(str)
            frame = frame.merge(ref, on="cell_id", how="left")
    if "region" not in frame.columns:
        frame["region"] = [
            nearest_region(float(lo), float(la)) for lo, la in zip(frame["lon"], frame["lat"])
        ]
    else:
        missing_region = frame["region"].isna()
        if missing_region.any():
            frame.loc[missing_region, "region"] = [
                nearest_region(float(lo), float(la))
                for lo, la in zip(
                    frame.loc[missing_region, "lon"], frame.loc[missing_region, "lat"]
                )
            ]
    if "state" not in frame.columns:
        frame["state"] = None
    if "corn" not in frame.columns:
        frame["corn"] = False
    else:
        frame["corn"] = frame["corn"].fillna(False).astype(bool)
    return frame


def _summarize_regions(cells_df):
    """Aggregate cell-level t+1 predictions into NOAA climate region outlook summaries."""
    pd = features._pandas()
    rows = []
    for region_id, group in cells_df.groupby("region", sort=True):
        if not region_id or pd.isna(region_id):
            continue
        count = int(len(group))
        pred = group["predicted_level"]
        curr = group["current_level"]
        has_curr = curr.notna().all()
        rows.append(
            {
                "region_id": str(region_id),
                "as_of_week": str(group["as_of_week"].iloc[0]),
                "target_week": str(group["target_week"].iloc[0]),
                "horizon_weeks": int(group["horizon_weeks"].iloc[0]),
                "cells": count,
                "mean_current_level": round(float(curr.mean()), 6) if has_curr else None,
                "mean_predicted_level": round(float(pred.mean()), 6),
                "mean_expected_level": round(float(group["expected_level"].mean()), 6),
                "d2_plus_share": round(float((pred >= 3).mean()), 6),
                "worsening_share": round(float((pred > curr).mean()), 6) if has_curr else None,
                "improving_share": round(float((pred < curr).mean()), 6) if has_curr else None,
                "model_id": str(group["model_id"].iloc[0]),
            }
        )
    if not rows:
        return pd.DataFrame(
            columns=[
                "region_id",
                "as_of_week",
                "target_week",
                "horizon_weeks",
                "cells",
                "mean_current_level",
                "mean_predicted_level",
                "mean_expected_level",
                "d2_plus_share",
                "worsening_share",
                "improving_share",
                "model_id",
            ]
        )
    return pd.DataFrame(rows).sort_values("region_id", kind="mergesort").reset_index(drop=True)


def _score_frame(raw_df, estimator, card: dict, *, grid_reference_path=None, issue_date=None):
    """Core inference routine operating on an in-memory DataFrame (no ``drought`` required)."""
    pd = features._pandas()
    np = features._numpy()

    source_coverage = features.validate_four_sources(raw_df, require_drought=False)
    feature_df = features.build_feature_frame(raw_df, require_drought=False)
    _labeled, latest_df = features.split_supervised_and_latest(feature_df, issue_date=issue_date)

    as_of_ts = latest_df["week_date"].iloc[0]
    history_weeks_available = int((feature_df["week_date"].unique() < as_of_ts).sum())
    insufficient_history = history_weeks_available < spec.RECOMMENDED_HISTORY_WEEKS

    feature_order = list(card["feature_columns"])
    x_latest = latest_df[feature_order]
    probs = _aligned_probabilities(estimator, x_latest)
    pred_levels = estimator.predict(x_latest).astype(int)
    weights = np.arange(spec.NUM_CLASSES, dtype="float64")
    expected_levels = probs @ weights
    confidences = probs.max(axis=1)

    as_of_week = as_of_ts.strftime("%Y-%m-%d")
    target_week = latest_df["target_week"].iloc[0].strftime("%Y-%m-%d")
    model_id = str(card.get("model_id") or spec.MODEL_NAME)

    has_drought = "drought_level" in latest_df.columns and latest_df["drought_level"].notna().all()
    if has_drought:
        current_levels = latest_df["drought_level"].to_numpy(dtype=int)
        current_level_col = current_levels.tolist()
        current_label_col = [spec.label_of(level) for level in current_levels]
        delta_level_col = (pred_levels - current_levels).tolist()
    else:
        current_level_col = [None] * len(latest_df)
        current_label_col = [None] * len(latest_df)
        delta_level_col = [None] * len(latest_df)

    payload = {
        "as_of_week": as_of_week,
        "target_week": target_week,
        "horizon_weeks": int(spec.HORIZON_WEEKS),
        "cell_id": latest_df["grid"].astype(str).tolist(),
        "lon": latest_df["lon"].astype("float64").tolist(),
        "lat": latest_df["lat"].astype("float64").tolist(),
        "current_level": current_level_col,
        "current_label": current_label_col,
        "predicted_level": pred_levels.tolist(),
        "predicted_label": [spec.label_of(level) for level in pred_levels],
        "delta_level": delta_level_col,
        "expected_level": [round(float(v), 6) for v in expected_levels],
        "confidence": [round(float(v), 6) for v in confidences],
    }
    for index, col in enumerate(spec.PROBABILITY_COLUMNS):
        payload[col] = [round(float(v), 6) for v in probs[:, index]]
    payload["model_id"] = model_id

    cells_df = pd.DataFrame(payload)
    cells_df = _annotate_regions(cells_df, grid_reference_path)
    regions_df = _summarize_regions(cells_df)

    meta = {
        "schema_version": spec.MODEL_VERSION_SCHEMA,
        "model_name": card.get("model_name", spec.MODEL_NAME),
        "model_id": model_id,
        "algorithm": card.get("algorithm", "RandomForestClassifier"),
        "horizon_weeks": int(spec.HORIZON_WEEKS),
        "forecast_days": int(spec.FORECAST_DAYS),
        "required_sources": list(spec.REQUIRED_SOURCES),
        "inference_sources": list(spec.INFERENCE_SOURCES),
        "requires_drought_at_inference": False,
        "as_of_week": as_of_week,
        "target_week": target_week,
        "history_weeks_available": history_weeks_available,
        "recommended_history_weeks": spec.RECOMMENDED_HISTORY_WEEKS,
        "insufficient_history_warning": insufficient_history,
        "cells": int(len(cells_df)),
        "regions": int(len(regions_df)),
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "trained_at": card.get("trained_at"),
        "train_target_end": card.get("train_target_end"),
        "warehouse_fingerprint": card.get("warehouse_fingerprint"),
        "source_coverage": source_coverage,
        "split": card.get("split"),
        "metrics_summary": card.get("metrics_summary"),
        "baselines": card.get("baselines"),
        "feature_importance_by_source": card.get("feature_importance_by_source"),
        "top_feature_importances": card.get("top_feature_importances"),
        "hyperparameters": card.get("hyperparameters"),
        "runtime_versions": card.get("runtime_versions"),
        "sklearn_version_mismatch": card.get("sklearn_version_mismatch"),
    }
    return cells_df, regions_df, meta


def predict_frame(
    input_df,
    model_path: str | Path,
    *,
    grid_reference_path: str | Path | None = None,
    issue_date=None,
):
    """Shared ``predict(input_df) -> cells_df`` entrypoint for both notebooks and server."""
    estimator, card = load_model_bundle(model_path)
    cells_df, _regions_df, _meta = _score_frame(
        input_df,
        estimator,
        card,
        grid_reference_path=grid_reference_path,
        issue_date=issue_date,
    )
    return cells_df


def predict_next_week(
    warehouse_path: str | Path,
    model_path: str | Path,
    *,
    grid_reference_path: str | Path | None = None,
    issue_date=None,
) -> tuple[object, object, dict]:
    """Run batch t+7d drought inference from a warehouse file (``drought`` column optional)."""
    estimator, card = load_model_bundle(model_path)
    raw_df = features.load_warehouse(warehouse_path, require_drought=False)
    return _score_frame(
        raw_df,
        estimator,
        card,
        grid_reference_path=grid_reference_path,
        issue_date=issue_date,
    )
