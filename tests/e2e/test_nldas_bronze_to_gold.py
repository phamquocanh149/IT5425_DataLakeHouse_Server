"""Live NLDAS Bronze -> Gold E2E: upload one reference week, publish, verify Gold objects.

Opt-in: only runs when ``RUN_NLDAS_E2E=1``, ``NLDAS_E2E_BRONZE_ROOT`` (the crawled hourly
NetCDF tree with ``FORA/<YYYY-MM>/*.nc`` and ``NOAH/<YYYY-MM>/*.nc``) and ``SERVER_API_KEY`` are
set and the stack is up. Mirrors ``.agents/temp/upload_nldas_week.py``: upload the 168 hours of
both products for a Tuesday week, run the auto-publish worker once, then assert Gold in MinIO.
"""

from __future__ import annotations

import datetime as dt
import os
from pathlib import Path

import pytest

from tests.e2e import support

BRONZE_ROOT = os.environ.get("NLDAS_E2E_BRONZE_ROOT")
API_KEY = os.environ.get("SERVER_API_KEY")
BASE_URL = os.environ.get("SERVER_BASE_URL", "http://127.0.0.1:8000")
RUN_E2E = os.environ.get("RUN_NLDAS_E2E") == "1"
WEEK_END = os.environ.get("NLDAS_E2E_WEEK_END", "2021-06-22")
PRODUCTS = ("fora", "noah")

pytestmark = pytest.mark.skipif(
    not (RUN_E2E and BRONZE_ROOT and API_KEY),
    reason=(
        "Set RUN_NLDAS_E2E=1, NLDAS_E2E_BRONZE_ROOT and SERVER_API_KEY to run the live NLDAS "
        "E2E flow"
    ),
)


def week_hours(week_end):
    """The 168 source hours ending at ``week_end`` (Tuesday) 00:00, same rule as the Server."""
    end = dt.datetime.combine(week_end, dt.time.min)
    return [end - dt.timedelta(hours=168 - index) for index in range(168)]


def find_file(bronze, product, stamp):
    name = f"nldas_{product}0125_h.a{stamp:%Y%m%d}.{stamp:%H%M}.020_processed.nc"
    direct = bronze / product.upper() / stamp.strftime("%Y-%m") / name
    if direct.is_file():
        return direct
    hits = sorted((bronze / product.upper()).glob(f"*/{name}"))
    return hits[0] if hits else None


def test_upload_reference_week_and_verify_gold():
    root = Path(BRONZE_ROOT).resolve()
    assert root.is_dir(), f"NLDAS Bronze root not found: {root}"
    week_end = dt.date.fromisoformat(WEEK_END)
    assert week_end.weekday() == 1, f"{week_end} is not a Tuesday"

    selected = []
    missing = []
    for product in PRODUCTS:
        for stamp in week_hours(week_end):
            path = find_file(root, product, stamp)
            if path is None:
                missing.append(f"{product} {stamp:%Y-%m-%d %H:%M}")
            else:
                selected.append((path, stamp.date()))
    assert not missing, (
        f"NLDAS Bronze is missing {len(missing)} hours for week {week_end}; e.g. {missing[:5]}"
    )

    statuses = [
        support.upload_file(BASE_URL, API_KEY, path, "nldas", day.isoformat())
        for path, day in selected
    ]
    assert statuses and all(status in ("VERIFIED", "DUPLICATE") for status in statuses)

    result = support.run_publisher(
        "nldas", float(os.environ.get("NLDAS_E2E_TIMEOUT_SECONDS", "3600"))
    )
    assert not result["failures"], result
    assert result["ready"], result.get("reason")
    assert result["gold_objects"] > 0, result

    store = support.gold_store()
    year = str(week_end.year)
    for product in PRODUCTS:
        support.require_gold(
            store,
            "nldas",
            names=(
                f"source=nldas/product={product.upper()}/year={year}/data.parquet",
                f"source=nldas/product={product.upper()}/schema_metadata.json",
            ),
        )
