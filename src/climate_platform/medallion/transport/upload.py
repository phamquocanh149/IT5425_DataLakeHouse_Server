"""Dataset-agnostic resumable bundle upload to the collector API.

One job: verify each local part, POST it to the Server's ``/upload`` endpoint, and record a
marker only after an accepted receipt (``VERIFIED``/``DUPLICATE``) whose SHA-256 matches the
local bytes. Retries transient transport errors and 429/503 responses with backoff; the
manifest is uploaded last.
"""

from __future__ import annotations

import time
from pathlib import Path

import httpx

from climate_platform.common.hashing import file_hash
from climate_platform.medallion.transport import bundle
from climate_platform.medallion.transport.spec import BundleFormat

RETRY_ATTEMPTS = 4
MAX_RETRY_AFTER = 60


def run(output, url, api_key, fmt: BundleFormat, log=print):
    """Upload every part then the manifest, skipping parts with a matching marker."""
    output = Path(output)
    manifest = output / bundle.MANIFEST_NAME
    data = bundle.load_manifest(manifest, fmt)
    source_date = bundle.manifest_source_date(data, fmt)
    bundle_id = file_hash(manifest)
    pending = [
        (output / f"part-{i:04d}.bin", fmt.part_key(bundle_id, i), entry["sha256"], entry["size"])
        for i, entry in enumerate(data["parts"])
    ]
    pending.append((manifest, fmt.manifest_key, bundle_id, manifest.stat().st_size))
    with httpx.Client(headers={"X-API-Key": api_key}, timeout=120) as client:
        for path, key, digest, size in pending:
            if path.stat().st_size != size or file_hash(path) != digest:
                raise ValueError(f"Invalid local part: {path.name}")
            marker = output / f"{path.name}.uploaded"
            marker_value = f"{url}\n{digest}\n"
            if marker.is_file() and marker.read_text() == marker_value:
                continue
            _upload_one(
                client, url, fmt.source, source_date, path, key, digest, marker, marker_value, log
            )


def _upload_one(client, url, source, source_date, path, key, digest, marker, marker_value, log):
    for attempt in range(RETRY_ATTEMPTS):
        try:
            with path.open("rb") as stream:
                response = client.post(
                    url.rstrip("/") + "/upload",
                    data={"source": source, "source_date": source_date, "dataset_key": key},
                    files={"file": (path.name, stream)},
                )
        except httpx.TransportError:
            if attempt == RETRY_ATTEMPTS - 1:
                raise
            time.sleep(2**attempt)
            continue
        retry_after = response.headers.get("Retry-After", "")
        if response.status_code in (429, 503):
            delay = int(retry_after) if retry_after.isdecimal() else 2**attempt
            if attempt == RETRY_ATTEMPTS - 1 or delay > MAX_RETRY_AFTER:
                raise RuntimeError(f"Upload paused at {path.name}, retry after {delay}s")
            time.sleep(delay)
            continue
        response.raise_for_status()
        payload = response.json()
        if (
            payload["status"] not in ("VERIFIED", "DUPLICATE")
            or payload["metadata"]["sha256"] != digest
        ):
            raise ValueError(f"Upload receipt mismatch: {path.name}")
        marker.write_text(marker_value)
        log(f"Accepted {path.name}")
        return
    raise RuntimeError(f"Upload failed at {path.name}")
