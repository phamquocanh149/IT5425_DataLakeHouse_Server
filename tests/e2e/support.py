"""Shared helpers for the live Bronze -> Gold E2E tests (NOAA / NLDAS / USDM).

Heavy imports (``httpx``, ``climate_platform``) stay inside the helpers so collecting
``tests/e2e`` never needs a live stack or S3 credentials. Each test drives the real flow:
upload fixture bytes through the Server ``POST /upload`` API, run the auto-publish worker once
inside ``dagster-daemon``, then read the published Gold objects from MinIO.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

SERVER_ROOT = Path(__file__).resolve().parents[2]
TEMP_ROOT = SERVER_ROOT / ".agents" / "temp"
PUBLISHER_COMMAND = (
    "docker",
    "compose",
    "exec",
    "-T",
    "dagster-daemon",
    "climate-medallion-publish",
    "--once",
)
UPLOAD_ATTEMPTS = 4


def sha256_file(path) -> str:
    """Return the SHA-256 hex digest of ``path`` (streamed, never loads the whole file)."""
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def upload_file(base_url, api_key, path, source, source_date, dataset_key=None):
    """POST one file to ``/upload`` and assert a checksum-matching VERIFIED/DUPLICATE receipt."""
    import httpx

    path = Path(path)
    digest = sha256_file(path)
    form = {"source": source, "source_date": source_date}
    if dataset_key is not None:
        form["dataset_key"] = dataset_key
    url = base_url.rstrip("/") + "/upload"

    for attempt in range(UPLOAD_ATTEMPTS):
        try:
            with path.open("rb") as stream:
                response = httpx.post(
                    url,
                    headers={"X-API-Key": api_key},
                    data=form,
                    files={"file": (path.name, stream, "application/octet-stream")},
                    timeout=300.0,
                )
        except httpx.TransportError:
            if attempt == UPLOAD_ATTEMPTS - 1:
                raise
            time.sleep(2**attempt)
            continue
        if response.status_code in (429, 503) and attempt < UPLOAD_ATTEMPTS - 1:
            time.sleep(2**attempt)
            continue
        assert response.status_code == 200, (
            f"upload rejected for {path.name}: HTTP {response.status_code} {response.text}"
        )
        payload = response.json()
        status = payload.get("status")
        assert status in ("VERIFIED", "DUPLICATE"), f"unexpected status for {path.name}: {payload}"
        server_sha = (payload.get("metadata") or {}).get("sha256")
        assert server_sha == digest, (
            f"server checksum mismatch for {path.name}: {server_sha} != {digest}"
        )
        return status
    raise RuntimeError(f"upload failed for {path.name}")


def run_publisher(source, timeout_seconds):
    """Run ``climate-medallion-publish --once --source <source>`` once and return its result."""
    completed = subprocess.run(
        (*PUBLISHER_COMMAND, "--source", source),
        cwd=SERVER_ROOT,
        capture_output=True,
        check=False,
        text=True,
        timeout=timeout_seconds,
    )
    detail = f"\nstdout:\n{completed.stdout}\nstderr:\n{completed.stderr}"
    assert completed.returncode == 0, f"publisher ({source}) exited {completed.returncode}{detail}"
    lines = [line for line in completed.stdout.splitlines() if line.strip()]
    assert lines, f"publisher ({source}) produced no JSON output{detail}"
    payload = json.loads(lines[-1])
    result = next(
        (item for item in payload.get("results", []) if item.get("source") == source), None
    )
    assert result is not None, f"publisher did not report source={source}{detail}"
    return result


def gold_store():
    """Open the Gold bucket as the medallion publisher identity."""
    from climate_platform.config import settings
    from climate_platform.s3.layers import LayerStore

    return LayerStore(settings.S3_BUCKET_GOLD)


def gold_objects(store, source):
    """Return ``{key: size}`` for every object under ``source=<source>/`` in Gold."""
    return dict(store.list(f"source={source}/"))


def require_gold(store, source, *, names=(), suffixes=()):
    """Assert the source's Gold prefix holds the expected objects; return ``{key: size}``."""
    objects = gold_objects(store, source)
    sample = ", ".join(sorted(objects)[:8]) or "<none>"
    assert objects, f"no Gold objects under source={source}/ (found: {sample})"
    for name in names:
        assert name in objects, f"missing Gold object {name} (found: {sample})"
    for suffix in suffixes:
        assert any(key.endswith(suffix) for key in objects), (
            f"no '*{suffix}' Gold object under source={source}/ (found: {sample})"
        )
    return objects


@contextmanager
def temp_workdir(prefix):
    """Yield a cleaned-up working directory under ``.agents/temp``."""
    TEMP_ROOT.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=f"{prefix}-", dir=TEMP_ROOT) as directory:
        yield Path(directory)
