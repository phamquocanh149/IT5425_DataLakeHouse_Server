"""Build the ``climate-serving`` layer (catalog, grid, USDM history, NLDAS cells, feeds, alerts).

Thin entrypoint over :mod:`climate_platform.serving`; the actual aggregation lives in the
package. Run it on a host with the scientific stack (``requirements-serving.txt`` plus
``requirements-nldas.txt`` for the hourly Silver step) installed.

Examples::

    python scripts/process_data/serving/build_serving.py catalog
    python scripts/process_data/serving/build_serving.py grid --adjacency gold/usdm/A.csv
    python scripts/process_data/serving/build_serving.py grid --states-geojson ../TQH-An-Visualize/G7-QLDL/BTL/eda/geo/us-states.json
    python scripts/process_data/serving/build_serving.py hourly-silver --product both --start 2022-05-02 --end 2022-06-28
    python scripts/process_data/serving/build_serving.py usdm --usdmfinal gold/usdm/usdmfinal.csv
    python scripts/process_data/serving/build_serving.py nldas-hourly
    python scripts/process_data/serving/build_serving.py feeds
    python scripts/process_data/serving/build_serving.py alerts
    python scripts/process_data/serving/build_serving.py all --adjacency ... --usdmfinal ...
    python scripts/process_data/serving/build_serving.py publish
"""

from __future__ import annotations

import argparse
import datetime
import json
import sys
from pathlib import Path

_SRC = Path(__file__).resolve().parents[3] / "src"
if _SRC.is_dir() and str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

ALL_FEEDS = ("nldas_hourly", "usdm_weekly", "usgs_daily", "noaa_tele", "noaa_enso")
# Commands that write into the serving tree and therefore run inside a versioned snapshot.
# ``hourly-silver`` writes NLDAS Silver and ``publish`` uploads the active tree, so neither
# is versioned here.
VERSIONED_COMMANDS = frozenset(
    {"catalog", "grid", "usdm", "nldas-hourly", "feeds", "alerts", "all"}
)


def _default_grid_source() -> Path:
    from climate_platform.datasets.nldas import paths as nldas_paths

    return Path(nldas_paths.default_references()) / "grid_reference.parquet"


def _serving_root(value):
    from climate_platform.serving.paths import serving_base

    return serving_base(value)


def _date(value):
    return datetime.date.fromisoformat(value) if value else None


def _read_frame(path, *, recursive=False):
    from climate_platform.serving.parquet_io import _require_pandas, read_rows, read_rows_glob

    pd = _require_pandas()
    rows = read_rows_glob(path) if recursive else read_rows(path)
    return pd.DataFrame(rows)


def cmd_catalog(args):
    from climate_platform.serving.catalog import write_catalog

    return {"catalog": str(write_catalog(args.output, args.version))}


def cmd_grid(args):
    from climate_platform.serving.grid import build_adjacency, build_grid_reference
    from climate_platform.serving.manifest import write_manifest
    from climate_platform.serving.paths import grid_path

    root = _serving_root(args.output)
    source = Path(args.grid) if args.grid else _default_grid_source()
    reference = build_grid_reference(
        source,
        grid_path("reference.parquet", root=root),
        states_geojson=args.states_geojson,
    )
    edges = build_adjacency(args.adjacency, grid_path("adjacency.parquet", root=root))
    write_manifest(
        root / "grid",
        source="nldas",
        dataset="grid",
        files=None,
        extra={
            "inputs": {
                "grid_reference": str(source),
                "adjacency": str(args.adjacency),
                "states_geojson": str(args.states_geojson),
            }
        },
    )
    return {"reference": str(reference), "adjacency": str(edges)}


def cmd_hourly_silver(args):
    """Bronze ``.nc`` -> ``silver/nldas/hourly/product=*/date=/hour=`` (needs netCDF/xarray)."""
    from climate_platform.datasets.nldas import hourly, paths as nldas_paths

    products = ("FORA", "NOAH") if args.product == "both" else (args.product.upper(),)
    bronze_root = Path(args.bronze) if args.bronze else nldas_paths.default_bronze_root()
    references_dir = Path(args.references) if args.references else nldas_paths.default_references()
    silver_root = Path(args.silver)
    reports = []
    for product in products:
        reports.append(
            hourly.build_hourly_silver(
                product,
                bronze_root=bronze_root,
                references_dir=references_dir,
                silver_root=silver_root,
                start=_date(args.start),
                end=_date(args.end),
            )
        )
    return {"products": reports}


def cmd_usdm(args):
    from climate_platform.serving.manifest import write_manifest
    from climate_platform.serving.paths import grid_path
    from climate_platform.serving.usdm import build_usdm_history

    root = _serving_root(args.output)
    cell_order = _grid_cell_order(
        Path(args.grid) if args.grid else grid_path("reference.parquet", root=root)
    )
    report = build_usdm_history(args.usdmfinal, root, cell_order=cell_order)
    for path in report["outputs"]:
        write_manifest(
            Path(path).parent,
            source="usdm",
            dataset="history",
            extra={
                "weeks": report["weeks"],
                "cells": report["cells"],
                "cell_order": "serving/grid/reference.parquet" if cell_order else "sorted",
            },
        )
    return report


def _grid_cell_order(reference_path: Path):
    """Return canonical cell id order from the serving grid, or ``None`` when absent."""
    from climate_platform.serving.parquet_io import read_rows

    if not Path(reference_path).exists():
        return None
    rows = read_rows(reference_path, columns=["cell_id"])
    return [row["cell_id"] for row in rows] if rows else None


def cmd_nldas_hourly(args):
    from climate_platform.serving.nldas_hourly import build_hourly_serving
    from climate_platform.serving.paths import grid_path

    root = _serving_root(args.output)
    reference = Path(args.grid) if args.grid else grid_path("reference.parquet", root=root)
    return build_hourly_serving(
        args.silver,
        root,
        grid_parquet=reference,
        history_root=root,
        start=args.start,
        end=args.end,
    )


def _load_grid(root):
    path = Path(root) / "grid" / "reference.parquet"
    if not path.exists():
        raise FileNotFoundError(
            f"Serving grid reference not found at {path}; run the 'grid' command first"
        )
    return _read_frame(path)


def _empty_grid():
    """Grid-shaped empty frame for global feeds that carry no spatial zones."""
    from climate_platform.serving.refresh import empty_grid

    return empty_grid()


def _selected_feeds(args):
    if not args.feeds:
        return list(ALL_FEEDS)
    return [item.strip() for item in args.feeds.split(",") if item.strip()]


def cmd_feeds(args):
    """Build ``serving/feeds/<feed>/{slots,features,zones}`` for the dashboard feeds."""
    from climate_platform.serving import observations as obs
    from climate_platform.serving.feeds import build_feed_tables

    root = _serving_root(args.output)
    selected = _selected_feeds(args)
    # NOAA indices are global (single ``CONUS`` cell, no zones), so they do not need the
    # NLDAS grid. Only load it when a grid-based feed is selected; otherwise use an empty
    # frame so a NOAA-only deployment can still serve ``/api/batches``.
    needs_grid = any(feed not in ("noaa_tele", "noaa_enso") for feed in selected)
    grid = _load_grid(root) if needs_grid else _empty_grid()
    results = {}

    if "nldas_hourly" in selected:
        frame = obs.nldas_hourly_observations(args.silver, start=args.start, end=args.end)
        results["nldas_hourly"] = build_feed_tables("nldas_hourly", frame, grid, root)

    if "usdm_weekly" in selected:
        history_rows = obs.read_tree(root / "usdm" / "history")
        if history_rows:
            frame = obs.usdm_observations(history_rows)
            levels = _usdm_levels_frame(history_rows)
            results["usdm_weekly"] = build_feed_tables(
                "usdm_weekly", frame, grid, root, levels=levels
            )

    if "usgs_daily" in selected:
        rows = obs.read_tree(Path(args.usgs_gold)) if args.usgs_gold else []
        if rows:
            frame = obs.usgs_observations(rows)
            results["usgs_daily"] = build_feed_tables("usgs_daily", frame, grid, root)

    if "noaa_tele" in selected:
        path = Path(args.noaa_silver) / "climate_daily.parquet" if args.noaa_silver else None
        if path and path.exists():
            frame = obs.noaa_tele_observations(obs.read_table(path))
            results["noaa_tele"] = build_feed_tables("noaa_tele", frame, grid, root)

    if "noaa_enso" in selected:
        path = Path(args.noaa_gold) / "climate_weekly.parquet" if args.noaa_gold else None
        if path and path.exists():
            frame = obs.noaa_enso_observations(obs.read_table(path))
            results["noaa_enso"] = build_feed_tables("noaa_enso", frame, grid, root)

    return {"feeds": results}


def _usdm_levels_frame(history_rows):
    from climate_platform.serving.observations import _epoch_ms
    from climate_platform.serving.parquet_io import _require_pandas

    pd = _require_pandas()
    frame = pd.DataFrame(history_rows)
    frame["slot"] = _epoch_ms(frame["week_date"])
    return frame[["slot", "cell_id", "level"]]


def cmd_alerts(args):
    """Run the dashboard alert rules over the built serving feeds."""
    from climate_platform.modules.monitor import rules

    root = _serving_root(args.output)
    return rules.scan(root=root, feeds=args.feeds.split(",") if args.feeds else None)


def cmd_publish(args):
    from climate_platform.serving.paths import serving_root
    from climate_platform.serving.publish import publish_tree

    receipts = publish_tree(serving_root(args.output), bucket=args.bucket)
    return {"published": len(receipts)}


def cmd_all(args):
    results = {"catalog": cmd_catalog(args)}
    if args.grid or _default_grid_source().exists():
        results["grid"] = cmd_grid(args)
    if args.usdmfinal:
        results["usdm"] = cmd_usdm(args)
    results["nldas"] = cmd_nldas_hourly(args)
    results["feeds"] = cmd_feeds(args)
    if not args.no_alerts:
        results["alerts"] = cmd_alerts(args)
    if args.publish:
        results["publish"] = cmd_publish(args)
    return results


def build_parser() -> argparse.ArgumentParser:
    from climate_platform.config import settings

    parser = argparse.ArgumentParser(description="Build the climate-serving layer.")
    parser.add_argument(
        "command",
        choices=(
            "catalog",
            "grid",
            "usdm",
            "nldas-hourly",
            "hourly-silver",
            "feeds",
            "alerts",
            "publish",
            "all",
        ),
    )
    parser.add_argument(
        "--output", type=Path, default=None, help="Serving root (default: settings)"
    )
    parser.add_argument("--version", default="v1")
    parser.add_argument("--grid", type=Path, help="NLDAS grid_reference.parquet")
    parser.add_argument("--adjacency", type=Path, help="USDM A.csv adjacency matrix")
    parser.add_argument(
        "--states-geojson",
        type=Path,
        help="US states GeoJSON for canonical state/region/corn assignment (needs shapely)",
    )
    parser.add_argument("--usdmfinal", type=Path, help="USDM usdmfinal.csv")
    parser.add_argument(
        "--silver", type=Path, default=settings.silver_path / "nldas", help="NLDAS Silver root"
    )
    parser.add_argument("--bronze", type=Path, help="NLDAS Bronze root (hourly-silver)")
    parser.add_argument("--references", type=Path, help="NLDAS references directory")
    parser.add_argument("--product", choices=("fora", "noah", "both"), default="both")
    parser.add_argument("--usgs-gold", type=Path, help="USGS Gold directory (grid_weekly)")
    parser.add_argument(
        "--noaa-silver",
        type=Path,
        default=settings.silver_path / "noaa",
        help="NOAA Silver directory (climate_daily.parquet for noaa_tele)",
    )
    parser.add_argument(
        "--noaa-gold",
        type=Path,
        default=settings.gold_path / "noaa",
        help="NOAA Gold directory (climate_weekly.parquet for noaa_enso)",
    )
    parser.add_argument("--feeds", help="Comma-separated feed ids (default: all)")
    parser.add_argument("--start", help="First date YYYY-MM-DD")
    parser.add_argument("--end", help="Last date YYYY-MM-DD")
    parser.add_argument("--bucket", help="Override climate-serving bucket")
    parser.add_argument("--publish", action="store_true", help="Publish to S3 after building")
    parser.add_argument(
        "--no-versioned",
        action="store_true",
        help="Write directly to the serving root instead of a versioned snapshot + atomic swap",
    )
    parser.add_argument(
        "--no-alerts", action="store_true", help="Skip the alert scan when running all"
    )
    return parser


def main(argv=None) -> int:
    from climate_platform.config import settings

    args = build_parser().parse_args(argv)
    commands = {
        "catalog": cmd_catalog,
        "grid": cmd_grid,
        "usdm": cmd_usdm,
        "nldas-hourly": cmd_nldas_hourly,
        "hourly-silver": cmd_hourly_silver,
        "feeds": cmd_feeds,
        "alerts": cmd_alerts,
        "publish": cmd_publish,
        "all": cmd_all,
    }
    versioned = settings.SERVING_VERSIONING and not args.no_versioned
    if versioned and args.command in VERSIONED_COMMANDS:
        from climate_platform.serving.publish_version import versioned_build

        with versioned_build(_serving_root(args.output), log=print) as version_dir:
            args.output = version_dir
            result = commands[args.command](args)
    else:
        result = commands[args.command](args)
    print(json.dumps(result, indent=2, sort_keys=True, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
