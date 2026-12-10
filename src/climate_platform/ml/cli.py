"""Command-line entrypoint for batch drought Random Forest forecasting from a checkpoint."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from climate_platform.ml import pipeline


def _parse_predict(argv=None):
    parser = argparse.ArgumentParser(
        prog="climate-drought-predict",
        description=(
            "Run batch 1-week-ahead (t+7d) drought inference using a pre-trained "
            "model_checkpoint.joblib and publish predictions into the versioned serving layer."
        ),
    )
    parser.add_argument(
        "--warehouse",
        type=Path,
        default=None,
        help="Path to gold_merged.parquet/.csv or warehouse directory.",
    )
    parser.add_argument(
        "--checkpoint",
        "--model-dir",
        dest="checkpoint",
        type=Path,
        default=None,
        help=(
            "Path to model_checkpoint.joblib or directory containing it "
            "(default: ML_CHECKPOINT_PATH or ML_MODEL_DIR/drought_rf or ./models/drought_rf)."
        ),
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
        "--issue-date",
        default=None,
        help="Optional issue week (YYYY-MM-DD) to score instead of the latest warehouse week.",
    )
    parser.add_argument(
        "--backfill",
        action="store_true",
        help=(
            "Score one history snapshot per warehouse week (optionally limited by "
            "--start/--end) into <serving>/forecast_history/ instead of a single latest week."
        ),
    )
    parser.add_argument(
        "--start",
        default=None,
        help="Backfill: first issue week (YYYY-MM-DD), inclusive.",
    )
    parser.add_argument(
        "--end",
        default=None,
        help="Backfill: last issue week (YYYY-MM-DD), inclusive.",
    )
    parser.add_argument(
        "--force", action="store_true", help="Rebuild serving forecast even if inputs unchanged."
    )
    return parser.parse_args(argv)


def predict_main(argv=None) -> int:
    args = _parse_predict(argv)
    if args.backfill:
        report = pipeline.run_forecast_range(
            warehouse_path=args.warehouse,
            model_path=args.checkpoint,
            serving_dir=args.serving_dir,
            grid_reference_path=args.grid_reference,
            start=args.start,
            end=args.end,
            log=lambda message: print(message, file=sys.stderr),
        )
    else:
        report = pipeline.run_forecast(
            warehouse_path=args.warehouse,
            model_path=args.checkpoint,
            serving_dir=args.serving_dir,
            grid_reference_path=args.grid_reference,
            issue_date=args.issue_date,
            force=args.force,
            log=lambda message: print(message, file=sys.stderr),
        )
    print(json.dumps(report, indent=2, default=str))
    return 0 if report.get("status") in {"complete", "SKIPPED"} else 1


if __name__ == "__main__":
    raise SystemExit(predict_main())
