"""Command line entry point for the Gold -> warehouse merge."""

from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import date
from pathlib import Path

from climate_platform.datamart import spec
from climate_platform.datamart.paths import default_output_dir, resolve_roots
from climate_platform.datamart.pipeline import build, plan


def _date(value):
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"expected YYYY-MM-DD, got {value!r}") from exc


def _parser():
    parser = argparse.ArgumentParser(
        prog="climate-datamart-build",
        description="Merge NLDAS/NOAA/USDM/USGS Gold products into one weekly grid warehouse.",
    )
    parser.add_argument(
        "--nldas-gold", type=Path, help="NLDAS Gold root (default: data_lake/gold/nldas)"
    )
    parser.add_argument(
        "--noaa-gold", type=Path, help="NOAA Gold root (default: data_lake/gold/noaa)"
    )
    parser.add_argument(
        "--usdm-root", type=Path, help="USDM replay/release root containing gold/source=usdm"
    )
    parser.add_argument(
        "--usgs-gold", type=Path, help="USGS Gold root (default: data_lake/gold/usgs)"
    )
    parser.add_argument("--usgs-run", type=Path, help="Explicit USGS Gold run directory")
    parser.add_argument("--output-dir", type=Path, help="Output directory (default: warehouse/)")
    parser.add_argument("--name", default=spec.DEFAULT_NAME, help="Output base name")
    parser.add_argument("--start-date", type=_date, help="First Tuesday (YYYY-MM-DD)")
    parser.add_argument("--end-date", type=_date, help="Last Tuesday (YYYY-MM-DD)")
    parser.add_argument("--format", choices=spec.FORMATS, default="both", help="Output format")
    parser.add_argument(
        "--allow-missing-weeks",
        action="store_true",
        help="Build only weeks present in every source instead of failing on gaps",
    )
    parser.add_argument("--keep-r25", action="store_true", help="Keep the R25 reference cell")
    parser.add_argument(
        "--overwrite", action="store_true", help="Rebuild an existing complete output"
    )
    parser.add_argument("--dry-run", action="store_true", help="Plan and validate without writing")
    parser.add_argument("--json", action="store_true", help="Print the report as JSON")
    parser.add_argument("--log-level", default="INFO", help="Logging level (default: INFO)")
    return parser


def main(argv=None):
    args = _parser().parse_args(argv)
    if args.start_date and args.end_date and args.start_date > args.end_date:
        print("--start-date must be before --end-date", file=sys.stderr)
        return 2
    logging.basicConfig(
        level=getattr(logging, str(args.log_level).upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(message)s",
        stream=sys.stdout,
    )
    try:
        roots = resolve_roots(
            nldas=args.nldas_gold,
            noaa=args.noaa_gold,
            usdm=args.usdm_root,
            usgs=args.usgs_gold,
        )
        output_dir = Path(args.output_dir) if args.output_dir else default_output_dir()
        if args.dry_run:
            report = plan(
                roots,
                start=args.start_date,
                end=args.end_date,
                strict=not args.allow_missing_weeks,
                keep_r25=args.keep_r25,
                usgs_run=args.usgs_run,
            ).report()
        else:
            report = build(
                roots,
                output_dir,
                name=args.name,
                output_format=args.format,
                start=args.start_date,
                end=args.end_date,
                strict=not args.allow_missing_weeks,
                keep_r25=args.keep_r25,
                overwrite=args.overwrite,
                usgs_run=args.usgs_run,
            )
    except (FileNotFoundError, RuntimeError, ValueError) as exc:
        logging.error("%s", exc)
        return 1
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(json.dumps(report, sort_keys=True))
    return 0
