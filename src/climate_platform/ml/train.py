"""Chronological training and evaluation for the 130-feature drought Random Forest model.

Aligned with ``random_forest_usdm_improved.ipynb``:
- Splits labeled warehouse weeks chronologically (never randomly across time).
- Computes clipped square-root class weights and fits
  ``Pipeline([("imputer", SimpleImputer(median, add_indicator=True)), ("classifier", RF)])``.
- Evaluates accuracy, Macro-F1, Weighted-F1, MAE, within-1-class accuracy, error >= 2 rate,
  6x6 confusion matrix, per-source feature importances, and majority/persistence baselines.
- Saves a unified checkpoint dict in ``model.joblib`` (100% compatible with
  ``model_checkpoint.joblib``) plus ``metrics.json`` and ``model_card.json`` atomically.
"""

from __future__ import annotations

import os
import platform
from datetime import datetime, timezone
from pathlib import Path

from climate_platform.medallion.io import atomic_replace, file_hash, write_json_atomic
from climate_platform.ml import features, spec


def _sklearn():
    try:
        import joblib
        import numpy as np
        import pandas as pd
        import scipy
        import sklearn
        from sklearn.ensemble import RandomForestClassifier
        from sklearn.impute import SimpleImputer
        from sklearn.metrics import (
            accuracy_score,
            confusion_matrix,
            f1_score,
            precision_recall_fscore_support,
        )
        from sklearn.pipeline import Pipeline
    except ModuleNotFoundError as exc:
        raise RuntimeError(
            "Drought Random Forest training requires scikit-learn and joblib; "
            "install requirements-ml.txt or the project's 'ml' extra"
        ) from exc
    return {
        "joblib": joblib,
        "np": np,
        "pd": pd,
        "scipy": scipy,
        "sklearn": sklearn,
        "RandomForestClassifier": RandomForestClassifier,
        "SimpleImputer": SimpleImputer,
        "Pipeline": Pipeline,
        "accuracy_score": accuracy_score,
        "confusion_matrix": confusion_matrix,
        "f1_score": f1_score,
        "precision_recall_fscore_support": precision_recall_fscore_support,
    }


def _runtime_versions(sk: dict) -> dict[str, str]:
    return {
        "python": platform.python_version(),
        "scikit_learn": sk["sklearn"].__version__,
        "numpy": sk["np"].__version__,
        "pandas": sk["pd"].__version__,
        "scipy": sk["scipy"].__version__,
        "joblib": sk["joblib"].__version__,
    }


def compute_class_weights(y_train) -> dict[int, float]:
    """Clipped square-root inverse frequency weights matching notebook cell 5."""
    sk = _sklearn()
    np = sk["np"]
    values, counts = np.unique(np.asarray(y_train, dtype=int), return_counts=True)
    total = float(len(y_train))
    weights = {}
    for cls, count in zip(values, counts):
        w = float(np.clip(np.sqrt(total / (spec.NUM_CLASSES * float(count))), 0.5, 3.0))
        weights[int(cls)] = w
    return weights


def chronological_split(
    labeled_df,
    *,
    min_train_weeks: int = spec.MIN_TRAIN_WEEKS,
    min_val_weeks: int = spec.MIN_VAL_WEEKS,
    val_fraction: float = spec.VAL_FRACTION,
):
    """Split ``labeled_df`` strictly by unique Tuesday weeks (oldest -> train, newest -> val)."""
    if min_train_weeks < 2:
        raise ValueError("min_train_weeks must be at least 2")
    if min_val_weeks < 1 or min_val_weeks >= min_train_weeks:
        raise ValueError("min_val_weeks must be >= 1 and < min_train_weeks")

    weeks = sorted(labeled_df["week_date"].unique())
    if len(weeks) < min_train_weeks:
        raise ValueError(
            f"Not enough labeled weeks to train drought RF: have {len(weeks)}, "
            f"need at least {min_train_weeks}"
        )

    val_count = max(min_val_weeks, int(round(len(weeks) * val_fraction)))
    val_count = min(val_count, len(weeks) - 1)
    train_weeks = weeks[:-val_count]
    val_weeks = weeks[-val_count:]

    train_df = labeled_df[labeled_df["week_date"].isin(train_weeks)].copy()
    val_df = labeled_df[labeled_df["week_date"].isin(val_weeks)].copy()

    split_info = {
        "total_labeled_weeks": len(weeks),
        "train_weeks": len(train_weeks),
        "val_weeks": len(val_weeks),
        "train_rows": int(len(train_df)),
        "val_rows": int(len(val_df)),
        "train_range": [
            train_weeks[0].strftime("%Y-%m-%d"),
            train_weeks[-1].strftime("%Y-%m-%d"),
        ],
        "val_range": [
            val_weeks[0].strftime("%Y-%m-%d"),
            val_weeks[-1].strftime("%Y-%m-%d"),
        ],
    }
    return train_df, val_df, split_info


def build_estimator(params: dict | None = None, *, class_weight=None):
    """Build the median-imputer (with missingness indicators) + RandomForestClassifier pipeline."""
    sk = _sklearn()
    rf_params = dict(spec.DEFAULT_RF_PARAMS)
    if params:
        rf_params.update(params)
    if class_weight is not None and "class_weight" not in (params or {}):
        rf_params["class_weight"] = class_weight
    return sk["Pipeline"](
        [
            (
                "imputer",
                sk["SimpleImputer"](
                    strategy="median", add_indicator=True, keep_empty_features=True
                ),
            ),
            ("classifier", sk["RandomForestClassifier"](**rf_params)),
        ]
    )


def _classifier_step(estimator):
    if hasattr(estimator, "named_steps"):
        return estimator.named_steps.get("classifier") or estimator.named_steps.get("rf")
    return estimator


def feature_importances_summary(
    estimator, *, feature_columns=spec.FEATURE_COLUMNS, top_k: int = 15
) -> dict:
    """Summarize feature importances individually and aggregated across the climate sources.

    When ``SimpleImputer(add_indicator=True)`` appends extra missingness indicator columns,
    their importances are folded back onto the corresponding base feature and source so the
    per-source breakdown always sums to 1.0.
    """
    rf = _classifier_step(estimator)
    raw_importances = [float(value) for value in rf.feature_importances_]
    n_base = len(feature_columns)
    if len(raw_importances) < n_base:
        raise ValueError(f"Feature importance count {len(raw_importances)} < {n_base}")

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


def _baseline_metrics(sk: dict, y_true, y_pred) -> dict:
    labels = list(range(spec.NUM_CLASSES))
    abs_err = abs(y_pred - y_true)
    return {
        "accuracy": round(float(sk["accuracy_score"](y_true, y_pred)), 6),
        "macro_f1": round(
            float(sk["f1_score"](y_true, y_pred, labels=labels, average="macro", zero_division=0)),
            6,
        ),
        "mae_level": round(float(abs_err.mean()), 6),
        "within_1_class_accuracy": round(float((abs_err <= 1).mean()), 6),
        "error_ge_2_rate": round(float((abs_err >= 2).mean()), 6),
    }


def evaluate(estimator, val_df, *, train_df=None) -> dict:
    """Compute classification, ordinal-level, confusion matrix, baseline, and source metrics."""
    sk = _sklearn()
    np = sk["np"]
    x_val = val_df[list(spec.FEATURE_COLUMNS)]
    y_true = val_df["target_drought_t1"].to_numpy(dtype=int)
    y_pred = estimator.predict(x_val).astype(int)

    labels = list(range(spec.NUM_CLASSES))
    acc = float(sk["accuracy_score"](y_true, y_pred))
    macro_f1 = float(
        sk["f1_score"](y_true, y_pred, labels=labels, average="macro", zero_division=0)
    )
    weighted_f1 = float(
        sk["f1_score"](y_true, y_pred, labels=labels, average="weighted", zero_division=0)
    )
    abs_err = abs(y_pred - y_true)
    mae_level = float(abs_err.mean())
    within_1 = float((abs_err <= 1).mean())
    error_ge_2 = float((abs_err >= 2).mean())

    cm = sk["confusion_matrix"](y_true, y_pred, labels=labels).tolist()
    precision, recall, f1, support = sk["precision_recall_fscore_support"](
        y_true, y_pred, labels=labels, zero_division=0
    )
    per_class = {}
    for index, label in enumerate(spec.LEVEL_LABELS):
        per_class[label] = {
            "level": index,
            "precision": round(float(precision[index]), 6),
            "recall": round(float(recall[index]), 6),
            "f1": round(float(f1[index]), 6),
            "support": int(support[index]),
        }

    baselines = {}
    if train_df is not None and not train_df.empty:
        values, counts = np.unique(
            train_df["target_drought_t1"].to_numpy(dtype=int), return_counts=True
        )
        majority_cls = int(values[int(np.argmax(counts))])
        baselines["majority_class"] = {
            "class": spec.label_of(majority_cls),
            **_baseline_metrics(sk, y_true, np.full_like(y_true, majority_cls)),
        }
    if "drought_level" in val_df.columns and val_df["drought_level"].notna().all():
        persistence = val_df["drought_level"].to_numpy(dtype=int)
        baselines["persistence_usdm"] = _baseline_metrics(sk, y_true, persistence)

    return {
        "samples": int(len(y_true)),
        "accuracy": round(acc, 6),
        "macro_f1": round(macro_f1, 6),
        "weighted_f1": round(weighted_f1, 6),
        "mae_level": round(mae_level, 6),
        "within_1_class_accuracy": round(within_1, 6),
        "error_ge_2_rate": round(error_ge_2, 6),
        "labels": list(spec.LEVEL_LABELS),
        "confusion_matrix": cm,
        "per_class": per_class,
        "baselines": baselines,
        **feature_importances_summary(estimator),
    }


def _save_joblib_atomic(obj, target: Path) -> Path:
    sk = _sklearn()
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(target.name + ".tmp")
    try:
        sk["joblib"].dump(obj, temporary, compress=3)
        with temporary.open("rb+") as handle:
            os.fsync(handle.fileno())
        atomic_replace(temporary, target)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    return target


def train_and_save(
    warehouse_path: str | Path,
    output_dir: str | Path,
    *,
    warehouse_fingerprint: str | None = None,
    params: dict | None = None,
    min_train_weeks: int = spec.MIN_TRAIN_WEEKS,
    min_val_weeks: int = spec.MIN_VAL_WEEKS,
    val_fraction: float = spec.VAL_FRACTION,
    refit_full: bool = True,
    log=print,
) -> dict:
    """Train, chronologically evaluate, and atomically save the 130-feature drought RF bundle."""
    sk = _sklearn()
    resolved_warehouse = features.resolve_warehouse_file(warehouse_path)
    raw_df = features.load_warehouse(resolved_warehouse, require_drought=True)
    source_coverage = features.validate_four_sources(raw_df, require_drought=True)
    feature_df = features.build_feature_frame(raw_df, require_drought=True)
    labeled_df, latest_df = features.split_supervised_and_latest(feature_df)

    train_df, val_df, split_info = chronological_split(
        labeled_df,
        min_train_weeks=min_train_weeks,
        min_val_weeks=min_val_weeks,
        val_fraction=val_fraction,
    )

    y_train = train_df["target_drought_t1"].to_numpy(dtype=int)
    eval_weights = compute_class_weights(y_train)
    rf_params = dict(spec.DEFAULT_RF_PARAMS)
    if params:
        rf_params.update(params)

    log(
        f"[ml-train] fitting {spec.MODEL_NAME} ({len(spec.FEATURE_COLUMNS)} features) on "
        f"{split_info['train_weeks']} weeks ({split_info['train_rows']} rows), "
        f"validating on {split_info['val_weeks']} weeks ({split_info['val_rows']} rows)"
    )
    eval_estimator = build_estimator(rf_params, class_weight=eval_weights)
    eval_estimator.fit(train_df[list(spec.FEATURE_COLUMNS)], y_train)
    metrics = evaluate(eval_estimator, val_df, train_df=train_df)
    log(
        f"[ml-train] val accuracy={metrics['accuracy']:.4f} macro_f1={metrics['macro_f1']:.4f} "
        f"mae={metrics['mae_level']:.4f} err>=2={metrics['error_ge_2_rate']:.2%}"
    )

    if refit_full:
        y_all = labeled_df["target_drought_t1"].to_numpy(dtype=int)
        full_weights = compute_class_weights(y_all)
        final_estimator = build_estimator(rf_params, class_weight=full_weights)
        final_estimator.fit(labeled_df[list(spec.FEATURE_COLUMNS)], y_all)
        final_importances = feature_importances_summary(final_estimator)
        metrics["top_feature_importances"] = final_importances["top_feature_importances"]
        metrics["feature_importance_by_source"] = final_importances["feature_importance_by_source"]
        effective_weights = full_weights
        train_target_end = split_info["val_range"][1]
    else:
        final_estimator = eval_estimator
        effective_weights = eval_weights
        train_target_end = split_info["train_range"][1]

    trained_at = datetime.now(timezone.utc)
    model_id = f"{spec.MODEL_NAME}_{trained_at.strftime('%Y%m%dT%H%M%SZ')}"
    versions = _runtime_versions(sk)

    checkpoint = {
        "features": list(spec.FEATURE_COLUMNS),
        "labels": list(spec.LEVEL_LABELS),
        "forecast_days": spec.FORECAST_DAYS,
        "train_target_end": train_target_end,
        "history_columns": list(spec.HISTORY_COLUMNS),
        "rolling_weeks": list(spec.ROLLING_WEEKS),
        "sklearn_version": versions["scikit_learn"],
        "model_id": model_id,
        "pipeline": final_estimator,
    }

    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    model_path = _save_joblib_atomic(checkpoint, output_dir / spec.MODEL_FILENAME)
    model_sha256 = file_hash(model_path)

    metrics_payload = {
        "schema_version": spec.MODEL_VERSION_SCHEMA,
        "model_name": spec.MODEL_NAME,
        "model_id": model_id,
        "horizon_weeks": spec.HORIZON_WEEKS,
        "forecast_days": spec.FORECAST_DAYS,
        "trained_at": trained_at.isoformat(timespec="seconds"),
        "runtime_versions": versions,
        "split": split_info,
        "refit_full": bool(refit_full),
        "sources": source_coverage,
        "validation": metrics,
    }
    metrics_path = output_dir / spec.METRICS_FILENAME
    write_json_atomic(metrics_path, metrics_payload)

    classes = [int(c) for c in _classifier_step(final_estimator).classes_]
    latest_week = latest_df["week_date"].max().strftime("%Y-%m-%d")
    model_card = {
        "schema_version": spec.MODEL_VERSION_SCHEMA,
        "model_name": spec.MODEL_NAME,
        "model_id": model_id,
        "algorithm": "RandomForestClassifier",
        "horizon_weeks": spec.HORIZON_WEEKS,
        "forecast_days": spec.FORECAST_DAYS,
        "required_sources": list(spec.REQUIRED_SOURCES),
        "inference_sources": list(spec.INFERENCE_SOURCES),
        "requires_drought_at_inference": False,
        "source_coverage": source_coverage,
        "feature_columns": list(spec.FEATURE_COLUMNS),
        "feature_count": len(spec.FEATURE_COLUMNS),
        "history_columns": list(spec.HISTORY_COLUMNS),
        "rolling_weeks": list(spec.ROLLING_WEEKS),
        "source_feature_groups": {
            source: list(cols) for source, cols in spec.SOURCE_FEATURE_GROUPS.items()
        },
        "classes": classes,
        "labels": list(spec.LEVEL_LABELS),
        "hyperparameters": {**rf_params, "class_weight": effective_weights},
        "runtime_versions": versions,
        "refit_full": bool(refit_full),
        "split": split_info,
        "train_target_end": train_target_end,
        "latest_warehouse_week": latest_week,
        "warehouse_path": str(resolved_warehouse),
        "warehouse_fingerprint": warehouse_fingerprint,
        "trained_at": trained_at.isoformat(timespec="seconds"),
        "metrics_summary": {
            "accuracy": metrics["accuracy"],
            "macro_f1": metrics["macro_f1"],
            "weighted_f1": metrics["weighted_f1"],
            "mae_level": metrics["mae_level"],
            "within_1_class_accuracy": metrics["within_1_class_accuracy"],
            "error_ge_2_rate": metrics["error_ge_2_rate"],
        },
        "baselines": metrics.get("baselines", {}),
        "feature_importance_by_source": metrics["feature_importance_by_source"],
        "top_feature_importances": metrics["top_feature_importances"],
        "artifacts": {
            spec.MODEL_FILENAME: {
                "size_bytes": model_path.stat().st_size,
                "sha256": model_sha256,
            },
            spec.METRICS_FILENAME: {
                "size_bytes": metrics_path.stat().st_size,
                "sha256": file_hash(metrics_path),
            },
        },
    }
    card_path = output_dir / spec.MODEL_CARD_FILENAME
    write_json_atomic(card_path, model_card)

    return {
        "status": "complete",
        "model_id": model_id,
        "output_dir": str(output_dir),
        "split": split_info,
        "metrics": metrics_payload["validation"],
        "model_card": model_card,
        "outputs": {
            spec.MODEL_FILENAME: str(model_path),
            spec.METRICS_FILENAME: str(metrics_path),
            spec.MODEL_CARD_FILENAME: str(card_path),
        },
    }
