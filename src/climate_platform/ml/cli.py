"""Command-line entrypoints for 4-source drought Random Forest training and forecasting."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from climate_platform.config import settings
from climate_platform.ml import pipeline, spec


def _parse_train(argv=None):
    parser = argparse.ArgumentParser(
        prog="climate-drought-train",
        description=(
            "Train and chronologically evaluate the 1-week-ahead USDM drought Random Forest "
            "model using all four Gold datasets (NLDAS, USGS, NOAA, USDM) from the warehouse."
        ),
    )
    parser.add_argument(
        "--warehouse",
        type=Path,
        default=None,
        help="Path to gold_merged.parquet/.csv or warehouse directory (default: WAREHOUSE_OUTPUT_DIR).",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help="Directory to write model.joblib, metrics.json, model_card.json.",
    )
    parser.add_argument("--min-train-weeks", type=int, default=spec.MIN_TRAIN_WEEKS)
    parser.add_argument("--min-val-weeks", type=int, default=spec.MIN_VAL_WEEKS)
    parser.add_argument("--val-fraction", type=float, default=spec.VAL_FRACTION)
    parser.add_argument("--n-estimators", type=int, default=spec.DEFAULT_RF_PARAMS["n_estimators"])
    parser.add_argument("--max-depth", type=int, default=spec.DEFAULT_RF_PARAMS["max_depth"])
    parser.add_argument(
        "--min-samples-leaf", type=int, default=spec.DEFAULT_RF_PARAMS["min_samples_leaf"]
    )
    parser.add_argument(
        "--no-refit", action="store_true", help="Skip full-history refit after val."
    )
    parser.add_argument("--force", action="store_true", help="Retrain even if warehouse unchanged.")
    parser.add_argument(
        "--publish",
        action="store_true",
        help="Upload versioned model bundle to MinIO climate-warehouse bucket.",
    )
    return parser.parse_args(argv)


def train_main(argv=None) -> int:
    args = _parse_train(argv)
    store = None
    if args.publish:
        from climate_platform.s3.layers import LayerStore

        store = LayerStore(settings.S3_BUCKET_WAREHOUSE)
    params = {
        "n_estimators": args.n_estimators,
        "max_depth": args.max_depth,
        "min_samples_leaf": args.min_samples_leaf,
    }
    report = pipeline.run_train(
        warehouse_path=args.warehouse,
        model_dir=args.output_dir,
        force=args.force,
        store=store,
        params=params,
        min_train_weeks=args.min_train_weeks,
        min_val_weeks=args.min_val_weeks,
        val_fraction=args.val_fraction,
        refit_full=not args.no_refit,
        log=lambda message: print(message, file=sys.stderr),
    )
    print(json.dumps(report, indent=2, default=str))
    return 0 if report.get("status") in {"complete", "SKIPPED"} else 1


def _parse_predict(argv=None):
    parser = argparse.ArgumentParser(
        prog="climate-drought-predict",
        description=(
            "Run batch 1-week-ahead (t+1) drought inference on the latest 4-source warehouse "
            "week and publish predictions into the versioned serving layer."
        ),
    )
    parser.add_argument(
        "--warehouse",
        type=Path,
        default=None,
        help="Path to gold_merged.parquet/.csv or warehouse directory.",
    )
    parser.add_argument(
        "--model-dir",
        type=Path,
        default=None,
        help="Model directory (or direct .joblib file) to score with.",
    )
    parser.add_argument(
        "--serving-dir",
        type=Path,
        default=None,
        help="Serving base directory (default: settings.serving_path).",
    )
    parser.add_argument(
        "--grid-reference",
        type=Path,
        default=None,
        help="Optional serving grid reference.parquet for canonical region/state/corn mapping.",
    )
    parser.add_argument(
        "--force", action="store_true", help="Rebuild serving forecast even unchanged."
    )
    return parser.parse_args(argv)


def predict_main(argv=None) -> int:
    args = _parse_predict(argv)
    report = pipeline.run_forecast(
        warehouse_path=args.warehouse,
        model_path=args.model_dir,
        serving_dir=args.serving_dir,
        grid_reference_path=args.grid_reference,
        force=args.force,
        log=lambda message: print(message, file=sys.stderr),
    )
    print(json.dumps(report, indent=2, default=str))
    return 0 if report.get("status") in {"complete", "SKIPPED"} else 1
