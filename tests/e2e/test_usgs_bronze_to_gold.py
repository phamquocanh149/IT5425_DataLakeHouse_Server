from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tempfile
import time
from datetime import date
from pathlib import Path

import pytest

BRONZE_ROOT = os.environ.get("USGS_E2E_BRONZE_ROOT")
API_KEY = os.environ.get("SERVER_API_KEY")
BASE_URL = os.environ.get("SERVER_BASE_URL", "http://127.0.0.1:8000")
RUN_E2E = os.environ.get("RUN_USGS_E2E") == "1"
TEMP_ROOT = Path(__file__).resolve().parents[2] / ".agents" / "temp"

pytestmark = pytest.mark.skipif(
    not (RUN_E2E and BRONZE_ROOT and API_KEY),
    reason=(
        "Set RUN_USGS_E2E=1, USGS_E2E_BRONZE_ROOT and SERVER_API_KEY to run the live USGS E2E flow"
    ),
)


@pytest.fixture
def e2e_temp_root():
    TEMP_ROOT.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="usgs-e2e-", dir=TEMP_ROOT) as directory:
        yield Path(directory)


def test_upload_bronze_workspace_and_verify_gold(e2e_temp_root):
    from climate_platform.config import settings
    from climate_platform.datasets.usgs import bundle, workspace
    from climate_platform.medallion.transport import upload
    from climate_platform.s3.layers import LayerStore

    source_date = os.environ.get("USGS_E2E_SOURCE_DATE", date.today().isoformat())
    bronze_root = Path(BRONZE_ROOT).resolve()
    required = (
        "catalog.json",
        "checkpoint.sqlite",
        "grid_huc_inputs/grid.csv",
        "grid_huc_inputs/wbd/WBDHU8.gpkg",
        "reports/workflow_status.json",
        "reports/quality.json",
        "reports/raw_audit.json",
    )
    missing = [name for name in required if not (bronze_root / name).is_file()]
    assert not missing, (
        f"{bronze_root} is not a complete USGS workspace; missing: {', '.join(missing)}"
    )
    assert any(path.is_file() for path in (bronze_root / "raw").rglob("*")), (
        "USGS workspace is missing raw files"
    )
    assert any(path.is_file() for path in (bronze_root / "normalized").rglob("*.parquet")), (
        "USGS workspace is missing normalized Parquet files"
    )
    bundle_root = e2e_temp_root / "bundle"
    manifest_path = workspace.export(bronze_root, bundle_root, source_date)
    inventory = bundle.load_manifest(manifest_path)
    bundle_sha256 = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
    regions = sorted(
        path.name.removeprefix("region=")
        for path in (Path(BRONZE_ROOT) / "normalized").glob("region=*")
        if path.is_dir()
    )
    site_count = len(
        {
            path.stem
            for path in (Path(BRONZE_ROOT) / "normalized").glob("region=*/year=*/*.parquet")
            if path.is_file()
        }
    )
    assert regions and site_count, "USGS Bronze must contain normalized site Parquet files"

    upload.run(bundle_root, BASE_URL, API_KEY, bundle.format())

    bundle_prefix = (
        f"source=usgs/snapshot={inventory['source_date']}/region={'-'.join(regions)}"
        f"/bundle={site_count}sites-{bundle_sha256[:16]}/medallion/gold/"
    )
    timeout = float(os.environ.get("USGS_E2E_TIMEOUT_SECONDS", "3600"))
    interval = float(os.environ.get("USGS_E2E_POLL_SECONDS", "15"))
    if timeout <= 0 or interval <= 0:
        pytest.fail("USGS_E2E_TIMEOUT_SECONDS and USGS_E2E_POLL_SECONDS must be positive")
    worker = subprocess.run(
        [
            "docker",
            "compose",
            "exec",
            "-T",
            "dagster-daemon",
            "climate-medallion-publish",
            "--once",
            "--source",
            "usgs",
        ],
        cwd=Path(__file__).resolve().parents[2],
        capture_output=True,
        check=False,
        text=True,
        timeout=timeout,
    )
    assert worker.returncode == 0, f"USGS publisher failed:\n{worker.stdout}\n{worker.stderr}"
    worker_payload = json.loads(worker.stdout.strip().splitlines()[-1])
    result = next(item for item in worker_payload["results"] if item["source"] == "usgs")
    assert not result["failures"], json.dumps(result, sort_keys=True)
    assert result["ready"], result["reason"]
    assert result["gold_objects"] > 0, json.dumps(result, sort_keys=True)

    gold_store = LayerStore(settings.S3_BUCKET_GOLD)
    deadline = time.monotonic() + timeout
    gold_objects = {}
    manifest_key = None
    while time.monotonic() < deadline:
        gold_objects = dict(gold_store.list(bundle_prefix))
        manifest_key = next((key for key in gold_objects if key.endswith("/manifest.json")), None)
        if manifest_key:
            break
        time.sleep(min(interval, max(0, deadline - time.monotonic())))
    assert manifest_key, f"Gold manifest not found under {bundle_prefix} within {timeout}s"

    gold_manifest_path = e2e_temp_root / "gold-manifest.json"
    gold_store.download(
        manifest_key,
        gold_manifest_path,
        expected_size=gold_objects[manifest_key],
    )
    gold_manifest = json.loads(gold_manifest_path.read_text(encoding="utf-8"))
    assert gold_manifest["status"] == "complete", gold_manifest
    assert gold_manifest["stage"] == "gold", gold_manifest
    run_prefix = manifest_key.removesuffix("/manifest.json")
    expected_artifacts = {
        f"{run_prefix}/{item['path']}": item["sha256"] for item in gold_manifest["outputs"]
    }
    assert expected_artifacts, "Gold manifest has no output artifacts"
    assert set(expected_artifacts) <= gold_objects.keys(), (
        set(expected_artifacts) - gold_objects.keys()
    )
    parquet_key = next((key for key in expected_artifacts if key.endswith(".parquet")), None)
    assert parquet_key, expected_artifacts
    parquet_path = e2e_temp_root / "gold-artifacts" / Path(parquet_key).relative_to(run_prefix)
    gold_store.download(parquet_key, parquet_path, expected_size=gold_objects[parquet_key])
    assert hashlib.sha256(parquet_path.read_bytes()).hexdigest() == expected_artifacts[parquet_key]
