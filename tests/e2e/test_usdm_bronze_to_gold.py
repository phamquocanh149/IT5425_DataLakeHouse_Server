"""Live USDM Bronze -> Gold E2E: upload one weekly shapefile package, publish, verify Gold.

Opt-in: only runs when ``RUN_USDM_E2E=1`` and ``SERVER_API_KEY`` are set and the stack is up.
Mirrors ``.agents/temp/upload_usdm_week.py``: package a ``USDM_YYYYMMDD_M`` folder into the
deterministic ZIP the replay expects, upload it as ``usdm/gis/CONUS/M/weekly`` for that Tuesday,
run the auto-publish worker once, then assert the Gold CSV for the week in MinIO.
"""

from __future__ import annotations

import datetime as dt
import os
import re
from pathlib import Path

import pytest

from tests.e2e import support

DEFAULT_SHP_ROOT = support.SERVER_ROOT / ".agents" / "temp" / "bronze_data_USDM" / "shp"
SHP_ROOT = Path(os.environ.get("USDM_E2E_BRONZE_ROOT", str(DEFAULT_SHP_ROOT)))
API_KEY = os.environ.get("SERVER_API_KEY")
BASE_URL = os.environ.get("SERVER_BASE_URL", "http://127.0.0.1:8000")
RUN_E2E = os.environ.get("RUN_USDM_E2E") == "1"
WEEK = os.environ.get("USDM_E2E_WEEK")
DATASET_KEY = "usdm/gis/CONUS/M/weekly"
FOLDER_PATTERN = re.compile(r"USDM_(\d{8})_M")

pytestmark = pytest.mark.skipif(
    not (RUN_E2E and API_KEY),
    reason="Set RUN_USDM_E2E=1 and SERVER_API_KEY to run the live USDM E2E flow",
)


def discover_weeks(shp_root):
    """Return ``[(date, folder)]`` for every Tuesday ``USDM_YYYYMMDD_M`` folder, sorted."""
    weeks = []
    for folder in sorted(path for path in shp_root.glob("USDM_*_M") if path.is_dir()):
        match = FOLDER_PATTERN.fullmatch(folder.name)
        if not match:
            continue
        day = dt.datetime.strptime(match.group(1), "%Y%m%d").date()
        if day.weekday() != 1:
            continue
        weeks.append((day, folder))
    return weeks


def test_package_week_and_verify_gold():
    from climate_platform.datasets.usdm import bronze

    root = SHP_ROOT.resolve()
    assert root.is_dir(), f"USDM shapefile root not found: {root}"
    weeks = discover_weeks(root)
    assert weeks, f"no Tuesday USDM_*_M folders under {root}"
    if WEEK:
        wanted = dt.date.fromisoformat(WEEK)
        weeks = [item for item in weeks if item[0] == wanted]
        assert weeks, f"no USDM week {WEEK} under {root}"
    day, folder = weeks[0]
    shapefile = folder / f"USDM_{day:%Y%m%d}.shp"
    assert shapefile.is_file(), f"{folder} is missing {shapefile.name}"

    with support.temp_workdir("usdm-e2e") as staging:
        package = staging / f"USDM_{day:%Y%m%d}_M.zip"
        bronze.package_raw(shapefile, package)
        status = support.upload_file(
            BASE_URL, API_KEY, package, "usdm", day.isoformat(), dataset_key=DATASET_KEY
        )
    assert status in ("VERIFIED", "DUPLICATE")

    result = support.run_publisher(
        "usdm", float(os.environ.get("USDM_E2E_TIMEOUT_SECONDS", "3600"))
    )
    assert not result["failures"], result
    assert result["ready"], result.get("reason")
    assert result["gold_objects"] > 0, result

    store = support.gold_store()
    objects = support.require_gold(store, "usdm", suffixes=(".csv",))
    week_prefix = f"source=usdm/week_date={day.isoformat()}/"
    assert any(key.startswith(week_prefix) for key in objects), (
        f"no Gold objects for week {day.isoformat()} under {week_prefix} "
        f"(found: {', '.join(sorted(objects)[:8]) or '<none>'})"
    )
