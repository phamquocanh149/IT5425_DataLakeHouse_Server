"""Deterministic test configuration; never authenticate with workstation credentials."""

import os
import sys
from pathlib import Path
from unittest.mock import MagicMock
from uuid import uuid4

import pytest

# Resolve the package from the checkout even without an editable install in local runs.
_SRC = Path(__file__).resolve().parents[1] / "src"
if _SRC.is_dir() and str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))


def pytest_configure(config):
    if config.option.basetemp is None:
        parent = config.rootpath / ".test-runs"
        parent.mkdir(exist_ok=True)
        config.option.basetemp = str(parent / uuid4().hex)


os.environ.update(
    S3_ACCESS_KEY="test-only-access",
    S3_SECRET_KEY="test-only-secret",
    S3_ENDPOINT="http://127.0.0.1:9000",
    API_KEYS="[]",
    ENABLE_STATIC_KEYS="True",
    REQUIRE_SSE_KMS="False",
    REQUIRE_OBJECT_LOCK="False",
    RATE_LIMIT_PER_MINUTE="120",
    DAILY_UPLOAD_QUOTA_BYTES="1073741824",
    SQLITE_BUSY_TIMEOUT_SECONDS="0.5",
    READINESS_CACHE_SECONDS="3",
    READINESS_TIMEOUT_SECONDS="0.5",
    DEBUG="False",
    COLLECTOR_API_KEY="test-only-collector",
    ADMIN_API_KEY="test-only-admin",
    CLIENT01_API_KEY="test-only-client01",
    CLIENT02_API_KEY="test-only-client02",
    ENABLE_LEGACY_KEYS="False",
    COLLECTOR_SOURCES='["usdm","noaa","usgs","nldas"]',
)


@pytest.fixture(autouse=True)
def disable_serving_auto_refresh(monkeypatch):
    """Publishers must not rebuild the real serving tree during tests (no host side effects)."""
    from climate_platform.config import settings

    monkeypatch.setattr(settings, "SERVING_AUTO_REFRESH", False)


@pytest.fixture(autouse=True)
def offline_object_store(monkeypatch):
    """Replace MinIO with an in-memory store and a healthy S3 probe for offline tests."""
    from botocore.exceptions import ClientError

    from tests.support.fake_s3 import FakeS3

    store = FakeS3()
    monkeypatch.setattr("climate_platform.s3.minio_repository.S3Storage", lambda: store)

    client = MagicMock()
    client.__enter__.return_value = client
    client.get_bucket_versioning.return_value = {"Status": "Enabled"}
    client.get_bucket_policy.side_effect = ClientError(
        {"Error": {"Code": "NoSuchBucketPolicy"}}, "GetBucketPolicy"
    )
    monkeypatch.setattr("climate_platform.modules.system.readiness.s3_probe_client", lambda: client)
    return store
