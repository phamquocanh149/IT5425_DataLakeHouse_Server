"""Live NOAA Bronze -> Gold E2E: upload a CPC snapshot, publish, verify Gold objects.

Opt-in: only runs when ``RUN_NOAA_E2E=1`` and ``SERVER_API_KEY`` (collector key) are set and
the Server + MinIO stack is up. Mirrors ``.agents/temp/upload_noaa_snapshot.py``: upload the
four required CPC files plus a synthesized ``_manifest.json`` so Bronze holds a complete
snapshot, run the auto-publish worker once, then assert the Gold layer in MinIO.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
from pathlib import Path

import pytest

from tests.e2e import support

BRONZE_ROOT = os.environ.get(
    "NOAA_E2E_BRONZE_ROOT", str(support.SERVER_ROOT / ".agents" / "temp" / "bronze_data_NOAA")
)
API_KEY = os.environ.get("SERVER_API_KEY")
BASE_URL = os.environ.get("SERVER_BASE_URL", "http://127.0.0.1:8000")
RUN_E2E = os.environ.get("RUN_NOAA_E2E") == "1"
SOURCE_DATE = os.environ.get("NOAA_E2E_SOURCE_DATE", "2021-06-22")
REQUIRED_FILES = (
    "norm.daily.ao.cdas.z1000.19500101_current.csv",
    "norm.daily.nao.cdas.z500.19500101_current.csv",
    "norm.daily.pna.cdas.z500.19500101_current.csv",
    "wksst9120.for",
)
GOLD_NAMES = ("source=noaa/climate_weekly.parquet", "source=noaa/climate_weekly.csv")

pytestmark = pytest.mark.skipif(
    not (RUN_E2E and API_KEY),
    reason="Set RUN_NOAA_E2E=1 and SERVER_API_KEY to run the live NOAA E2E flow",
)


def _manifest(folder, ingest_date, staging):
    """Write a deterministic staging ``_manifest.json`` describing the uploaded snapshot."""
    entries = []
    for path in sorted(item for item in folder.iterdir() if item.is_file()):
        if path.name == "_manifest.json":
            continue
        payload = path.read_bytes()
        entries.append(
            {
                "file": path.name,
                "ingest_date": ingest_date.isoformat(),
                "saved_sha256": hashlib.sha256(payload).hexdigest(),
                "source_size_bytes": len(payload),
                "saved_size_bytes": len(payload),
                "note": "synthesized by tests/e2e/test_noaa_bronze_to_gold.py",
            }
        )
    target = staging / "_manifest.json"
    target.write_text(json.dumps(entries, indent=2) + "\n", encoding="utf-8")
    return target


def test_upload_bronze_snapshot_and_verify_gold():
    root = Path(BRONZE_ROOT).resolve()
    assert root.is_dir(), f"NOAA Bronze root not found: {root}"
    missing = [name for name in REQUIRED_FILES if not (root / name).is_file()]
    assert not missing, f"{root} is not a NOAA snapshot; missing: {', '.join(missing)}"
    ingest_date = dt.date.fromisoformat(SOURCE_DATE)

    uploads = [root / name for name in REQUIRED_FILES]
    uploads += sorted(
        item
        for item in root.iterdir()
        if item.is_file() and item.name not in REQUIRED_FILES and item.name != "_manifest.json"
    )
    with support.temp_workdir("noaa-e2e") as staging:
        uploads.append(_manifest(root, ingest_date, staging))
        statuses = [
            support.upload_file(BASE_URL, API_KEY, path, "noaa", ingest_date.isoformat())
            for path in uploads
        ]
    assert statuses and all(status in ("VERIFIED", "DUPLICATE") for status in statuses)

    result = support.run_publisher(
        "noaa", float(os.environ.get("NOAA_E2E_TIMEOUT_SECONDS", "1800"))
    )
    assert not result["failures"], result
    assert result["ready"], result.get("reason")
    assert result["gold_objects"] > 0, result

    store = support.gold_store()
    support.require_gold(store, "noaa", names=GOLD_NAMES)
