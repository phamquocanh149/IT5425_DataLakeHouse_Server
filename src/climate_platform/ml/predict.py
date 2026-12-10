"""Batch 1-week-ahead (t+7 days) drought inference from an existing Random Forest checkpoint.

One job: load a pre-trained ``model_checkpoint.joblib`` bundle (cached once per process),
build the exact 130 causal features without requiring USDM ``drought`` labels, score the
requested (or latest) issue week in a single ``predict_proba()`` pass, and produce
cell-level + NOAA-region summaries for the versioned serving layer.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from climate_platform.medallion.io import file_hash, read_json
from climate_platform.ml import features, spec
from climate_platform.serving.grid import nearest_region

# Process-level checkpoint cache keyed by ``(resolved_path, mtime_ns, size_bytes)``.
_MODEL_CACHE: dict[tuple[str, int, int], tuple[object, dict]] = {}


def _joblib_and_sklearn():
    try:
        import joblib
        import sklearn
    except ModuleNotFoundError as exc:
        raise RuntimeError(
            "Loading the drought Random Forest checkpoint requires joblib and scikit-learn; "
            "install requirements-ml.txt or the project's 'ml' extra"
        ) from exc
    return joblib, sklearn


def clear_model_cache() -> None:
    """Clear the process-level checkpoint cache (mainly for tests)."""
    _MODEL_CACHE.clear()


def resolve_model_paths(model_path: str | Path) -> tuple[Path, Path | None]:
    """Resolve a checkpoint directory (containing ``model_checkpoint.joblib``) or file path."""
    target = Path(model_path)
    if target.is_dir():
        model_file = target / spec.CHECKPOINT_FILENAME
        if model_file.is_file():
            card_file = target / spec.MODEL_CARD_FILENAME
            return model_file, card_file if card_file.is_file() else None
        raise FileNotFoundError(f"No {spec.CHECKPOINT_FILENAME} found in {target}")
    if not target.is_file():
        raise FileNotFoundError(f"Checkpoint artifact not found: {target}")
    sibling_card = target.parent / spec.MODEL_CARD_FILENAME
    return target, sibling_card if sibling_card.is_file() else None


def _classifier_step(estimator):
    if hasattr(estimator, "named_steps"):
        return estimator.named_steps.get("classifier") or estimator.named_steps.get("rf")
    return estimator


def _extract_feature_importances(
    estimator, *, feature_columns=spec.FEATURE_COLUMNS, top_k: int = 15
) -> dict | None:
    """Extract per-source and top-K feature importances from a fitted RF pipeline."""
    rf = _classifier_step(estimator)
    raw = getattr(rf, "feature_importances_", None)
    if raw is None:
        return None
    raw_importances = [float(value) for value in raw]
    n_base = len(feature_columns)
    if len(raw_importances) < n_base:
        return None

    totals = {name: raw_importances[idx] for idx, name in enumerate(feature_columns)}
    if len(raw_importances) > n_base and hasattr(estimator, "named_steps"):
        imputer = estimator.named_steps.get("imputer")
        indicator = getattr(imputer, "indicator_", None)
        indicator_indices = getattr(indicator, "features_", ()) if indicator is not None else ()
        extra_scores = raw_importances[n_base:]
        for col_idx, score in zip(indicator_indices, extra_scores):
            if 0 <= int(col_idx) < n_base:
                totals[feature_columns[int(col_idx)]] += score

    ranked = sorted(
        (
            {
                "feature": name,
                "source": spec.FEATURE_TO_SOURCE.get(name, "spatial_temporal"),
                "importance": round(score, 6),
            }
            for name, score in totals.items()
        ),
        key=lambda item: item["importance"],
        reverse=True,
    )
    by_source = {source: 0.0 for source in spec.SOURCE_FEATURE_GROUPS}
    for name, score in totals.items():
        source = spec.FEATURE_TO_SOURCE.get(name, "spatial_temporal")
        by_source[source] = by_source.get(source, 0.0) + score
    by_source = {source: round(value, 6) for source, value in by_source.items()}
    return {
        "top_feature_importances": ranked[:top_k],
        "feature_importance_by_source": by_source,
    }


def _extract_hyperparameters(estimator) -> dict | None:
    rf = _classifier_step(estimator)
    get_params = getattr(rf, "get_params", None)
    if not callable(get_params):
        return None
    params = get_params()
    keys = (
        "n_estimators",
        "max_depth",
        "min_samples_leaf",
        "min_samples_split",
        "max_features",
        "class_weight",
        "random_state",
    )
    return {k: params[k] for k in keys if k in params}


def load_model_bundle(model_path: str | Path) -> tuple[object, dict]:
    """Load the pre-trained Pipeline and metadata from ``model_checkpoint.joblib`` (cached)."""
    joblib, sklearn = _joblib_and_sklearn()
    model_file, card_file = resolve_model_paths(model_path)
    resolved = model_file.resolve()
    stat = resolved.stat()
    cache_key = (str(resolved), stat.st_mtime_ns, stat.st_size)
    cached = _MODEL_CACHE.get(cache_key)
    if cached is not None:
        estimator, cached_card = cached
        return estimator, dict(cached_card)

    loaded = joblib.load(resolved)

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
            "algorithm": type(_classifier_step(estimator)).__name__,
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
            f"Checkpoint expects unsupported features not in 130-feature contract: "
            f"{missing_features[:5]}"
        )
    card["feature_columns"] = expected_features
    card["checkpoint_file"] = model_file.name
    card["checkpoint_sha256"] = file_hash(resolved)

    if not card.get("feature_importance_by_source") or not card.get("top_feature_importances"):
        imp = _extract_feature_importances(estimator, feature_columns=expected_features)
        if imp is not None:
            card.setdefault("feature_importance_by_source", imp["feature_importance_by_source"])
            card.setdefault("top_feature_importances", imp["top_feature_importances"])
    if not card.get("hyperparameters"):
        card["hyperparameters"] = _extract_hyperparameters(estimator)

    trained_sk = checkpoint_meta.get("sklearn_version") or (
        (card.get("runtime_versions") or {}).get("scikit_learn") or card.get("sklearn_version")
    )
    if trained_sk and str(trained_sk) != sklearn.__version__:
        card["sklearn_version_mismatch"] = {
            "trained_with": str(trained_sk),
            "loaded_with": sklearn.__version__,
        }

    _MODEL_CACHE[cache_key] = (estimator, dict(card))
    return estimator, card


def _classifier_classes(estimator):
    classes = getattr(estimator, "classes_", None)
    if classes is None:
        step = _classifier_step(estimator)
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


def _score_latest(
    feature_df, latest_df, estimator, card: dict, source_coverage, *, grid_reference_path=None
):
    """Score one issue-date slice of an already-built feature frame.

    Split out from :func:`_score_frame` so a backfill can build the (expensive) feature frame
    once and score many issue dates without recomputing it per week.
    """
    pd = features._pandas()
    np = features._numpy()

    as_of_ts = latest_df["week_date"].iloc[0]
    history_weeks_available = int((feature_df["week_date"].unique() < as_of_ts).sum())
    insufficient_history = history_weeks_available < spec.RECOMMENDED_HISTORY_WEEKS

    feature_order = list(card["feature_columns"])
    x_latest = latest_df[feature_order]
    # Single pass through the imputer + forest; argmax on aligned probabilities matches predict().
    probs = _aligned_probabilities(estimator, x_latest)
    pred_levels = np.argmax(probs, axis=1).astype(int)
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
        "checkpoint_file": card.get("checkpoint_file"),
        "checkpoint_sha256": card.get("checkpoint_sha256"),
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
        "train_target_end": card.get("train_target_end"),
        "sklearn_version": card.get("sklearn_version"),
        "source_coverage": source_coverage,
        "metrics_summary": card.get("metrics_summary"),
        "baselines": card.get("baselines"),
        "feature_importance_by_source": card.get("feature_importance_by_source"),
        "top_feature_importances": card.get("top_feature_importances"),
        "hyperparameters": card.get("hyperparameters"),
        "runtime_versions": card.get("runtime_versions"),
        "sklearn_version_mismatch": card.get("sklearn_version_mismatch"),
    }
    return cells_df, regions_df, meta


def _score_frame(raw_df, estimator, card: dict, *, grid_reference_path=None, issue_date=None):
    """Core inference routine operating on an in-memory DataFrame (no ``drought`` required)."""
    source_coverage = features.validate_four_sources(raw_df, require_drought=False)
    feature_df = features.build_feature_frame(raw_df, require_drought=False)
    latest_df = features.select_issue_slice(feature_df, issue_date=issue_date)
    return _score_latest(
        feature_df,
        latest_df,
        estimator,
        card,
        source_coverage,
        grid_reference_path=grid_reference_path,
    )


def predict_frame(
    input_df,
    model_path: str | Path,
    *,
    grid_reference_path: str | Path | None = None,
    issue_date=None,
):
    """Shared ``predict(input_df) -> cells_df`` entrypoint using an existing checkpoint."""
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


def predict_weeks(
    warehouse_path: str | Path,
    model_path: str | Path,
    *,
    grid_reference_path: str | Path | None = None,
    start: str | None = None,
    end: str | None = None,
) -> list[tuple[str, object, object, dict]]:
    """Score every warehouse issue week in ``[start, end]`` from one shared feature frame.

    Returns ``[(as_of_week, cells_df, regions_df, meta), ...]`` sorted by week. Building the 130
    causal features once and reusing it across weeks is what makes a full backfill cheap.
    """
    estimator, card = load_model_bundle(model_path)
    raw_df = features.load_warehouse(warehouse_path, require_drought=False)
    source_coverage = features.validate_four_sources(raw_df, require_drought=False)
    feature_df = features.build_feature_frame(raw_df, require_drought=False)

    weeks = sorted(feature_df["week_date"].dt.strftime("%Y-%m-%d").unique())
    if start is not None:
        weeks = [week for week in weeks if week >= str(start)]
    if end is not None:
        weeks = [week for week in weeks if week <= str(end)]

    results: list[tuple[str, object, object, dict]] = []
    for week in weeks:
        latest_df = features.select_issue_slice(feature_df, issue_date=week)
        cells_df, regions_df, meta = _score_latest(
            feature_df,
            latest_df,
            estimator,
            card,
            source_coverage,
            grid_reference_path=grid_reference_path,
        )
        results.append((week, cells_df, regions_df, meta))
    return results
