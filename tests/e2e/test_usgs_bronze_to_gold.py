from __future__ import annotations

import json
import os
from datetime import date

import pytest

BRONZE_ROOT = os.environ.get("USGS_E2E_BRONZE_ROOT")
API_KEY = os.environ.get("SERVER_API_KEY")
BASE_URL = os.environ.get("SERVER_BASE_URL", "http://127.0.0.1:8000")

pytestmark = pytest.mark.skipif(
    not BRONZE_ROOT or not API_KEY,
    reason="Set USGS_E2E_BRONZE_ROOT and SERVER_API_KEY to run the live USGS E2E flow",
)


def test_upload_bronze_workspace_and_verify_gold(tmp_path, monkeypatch):
    from climate_platform.config import settings
    from climate_platform.datasets.usgs import bundle, workspace
    from climate_platform.medallion.transport import upload
    from climate_platform.modules.processing.publish_worker import run_cycle
    from climate_platform.s3.layers import LayerStore

    monkeypatch.setenv("USGS_START", "2020-01-01")
    monkeypatch.setenv("USGS_END", "2022-12-31")
    bundle_root = tmp_path / "usgs-bundle"
    source_date = os.environ.get("USGS_E2E_SOURCE_DATE", date.today().isoformat())
    manifest = workspace.export(BRONZE_ROOT, bundle_root, source_date)

    upload.run(bundle_root, BASE_URL, API_KEY, bundle.format())

    results = run_cycle(
        sources=("usgs",),
        cache_root=tmp_path / "publish-cache",
        log=lambda message: print(message, flush=True),
    )
    result = next(item for item in results if item["source"] == "usgs")
    assert not result["failures"], json.dumps(result, sort_keys=True)
    assert result["ready"], result["reason"]
    assert result["gold_objects"] > 0, json.dumps(result, sort_keys=True)

    prefix = f"source=usgs/snapshot={source_date}/"
    gold_keys = [
        key
        for key, _ in LayerStore(settings.S3_BUCKET_GOLD).list(prefix)
        if "/medallion/gold/" in key
    ]
    assert any(key.endswith("/manifest.json") for key in gold_keys), gold_keys
    assert any(key.endswith(".parquet") for key in gold_keys), gold_keys
    print(
        json.dumps(
            {
                "status": "passed",
                "source_date": source_date,
                "bundle_manifest": str(manifest),
                "gold_objects": len(gold_keys),
                "gold_manifest": next(key for key in gold_keys if key.endswith("/manifest.json")),
            },
            sort_keys=True,
        ),
        flush=True,
    )
