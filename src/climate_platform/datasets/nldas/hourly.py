"""NLDAS Bronze -> Silver ``hourly`` (per-hour cells), the tầng mới the dashboard needs.

One job: run ``silver.read_hour`` (block 4x4 -> 0.5 degree) for each Bronze hour *without*
dividing by 168, and write one Parquet per hour at
``<silver>/nldas/hourly/product=<p>/date=/hour=/data.parquet``. This is the input for the
serving spatial table; the weekly scientific Silver/Gold policy is untouched.
"""

from __future__ import annotations

from pathlib import Path

from climate_platform.datasets.nldas import bronze, references, spec
from climate_platform.datasets.nldas.deps import require
from climate_platform.datasets.nldas.silver import read_hour
from climate_platform.medallion.io import atomic_write, file_hash, write_json_atomic

HOURLY_INCOMPATIBLE = ("product", "grid_reference_sha256", "time_rule")


def _target(silver_root, product, stamp):
    return (
        Path(silver_root)
        / "hourly"
        / f"product={product.lower()}"
        / f"date={stamp.date().isoformat()}"
        / f"hour={stamp.hour:02d}"
        / "data.parquet"
    )


def build_hourly_silver(
    product,
    *,
    bronze_root,
    references_dir,
    silver_root,
    start=None,
    end=None,
    hours=None,
    overwrite=False,
    log=print,
):
    """Build per-hour Silver Parquet for one product between ``start``/``end`` (dates)."""
    import pandas as pd

    require(["numpy", "pandas", "pyarrow", "xarray", "netCDF4"], "NLDAS hourly Silver")

    product = product.upper()
    if product not in spec.PRODUCTS:
        raise ValueError(f"Unknown NLDAS product: {product}")
    grid_path = Path(references_dir) / "grid_reference.parquet"
    grid = references.load_references_grid(grid_path)
    grid_hash = file_hash(grid_path)

    inventory = bronze.inventory(bronze_root, product)
    selected = sorted(inventory)
    if start is not None:
        selected = [stamp for stamp in selected if stamp.date() >= start]
    if end is not None:
        selected = [stamp for stamp in selected if stamp.date() <= end]
    wanted = {int(hour) for hour in hours} if hours is not None else None
    if wanted is not None:
        selected = [stamp for stamp in selected if stamp.hour in wanted]

    outputs = []
    rows = 0
    for stamp in selected:
        target = _target(silver_root, product, stamp)
        if target.exists() and not overwrite:
            continue
        values, coverage, _version = read_hour(inventory[stamp], product, pd.Timestamp(stamp), grid)
        frame = grid.copy()
        frame["slot"] = int(pd.Timestamp(stamp).timestamp() * 1000)
        for name, values_array in values.items():
            frame[name] = values_array
        for name, coverage_array in coverage.items():
            frame[f"{name}_coverage"] = coverage_array
        target.parent.mkdir(parents=True, exist_ok=True)
        with atomic_write(target) as temporary:
            frame.to_parquet(temporary, index=False)
        outputs.append(target)
        rows += len(frame)

    metadata = {
        "product": product,
        "version": "1.0",
        "grid_reference_sha256": grid_hash,
        "time_rule": "one hour per file; slot = source hour epoch ms UTC",
        "spatial_rule": "block 4x4 -> 0.5 degree; apcp sum, others mean; >0.7 missing -> null",
        "variables": list(spec.VARIABLES[product]),
    }
    if outputs:
        write_json_atomic(
            Path(silver_root) / "hourly" / f"product={product.lower()}" / "schema_metadata.json",
            metadata,
        )
        log(f"[{product.lower()}] hourly silver: {len(outputs)} hour file(s)")
    return {
        "product": product,
        "hours": len(outputs),
        "rows": rows,
        "outputs": [str(path) for path in outputs],
    }
