"""Dataset-agnostic server-side bundle restore into a Bronze cache root.

One job: given the manifest receipt and its sibling part records, download the manifest and
every part, verify them against the inventory, restore the workspace into a staging
directory and atomically rename it into place. A missing part raises ``WaitingForParts`` so
the publisher reports progress instead of failing.
"""

from __future__ import annotations

import shutil
from pathlib import Path

from climate_platform.common.hashing import file_hash
from climate_platform.medallion.transport import bundle
from climate_platform.medallion.transport.spec import BundleFormat


class WaitingForParts(Exception):
    """Raised when the manifest arrived but one or more parts have not been uploaded yet."""

    def __init__(self, index):
        super().__init__(f"Waiting for part {index}")
        self.index = index


def manifest_records(records, fmt: BundleFormat):
    """Return the current manifest records for ``fmt`` in oldest-to-newest order."""
    return [r for r in records if getattr(r, "dataset_key", "") == fmt.manifest_key]


def restore_bundle(receipt, records, store, target, fmt: BundleFormat, log=print):
    """Download and restore ``receipt``'s bundle into ``target``; return the target path."""
    target = Path(target).resolve()
    staging = target.parent / (target.name + ".staging")
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(parents=True)
    inventory = staging / bundle.MANIFEST_NAME
    store.download(
        receipt.s3_object_key,
        inventory,
        expected_size=receipt.size_bytes,
        expected_sha256=receipt.sha256,
    )
    data = bundle.load_manifest(inventory, fmt)
    if bundle.manifest_source_date(data, fmt) != receipt.source_date:
        raise ValueError(f"{fmt.source} bundle source date does not match its registry record")
    client_id = getattr(receipt, "client_id", None)
    source_date = receipt.source_date
    candidates = {
        getattr(record, "dataset_key", ""): record
        for record in records
        if getattr(record, "client_id", None) == client_id
        and getattr(record, "source_date", None) == source_date
    }
    parts = []
    for index, entry in enumerate(data["parts"]):
        record = candidates.get(fmt.part_key(receipt.sha256, index))
        if record is None:
            shutil.rmtree(staging, ignore_errors=True)
            raise WaitingForParts(index)
        if (record.sha256, record.size_bytes) != (entry["sha256"], entry["size"]):
            raise ValueError(f"{fmt.source} part {index} does not match manifest")
        path = staging / f"{index:04d}"
        if (
            path.is_file()
            and path.stat().st_size == record.size_bytes
            and file_hash(path) == record.sha256
        ):
            parts.append(path)
            continue
        if shutil.disk_usage(staging).free < record.size_bytes:
            raise ValueError(f"Insufficient space to download {fmt.source} Bronze")
        store.download(
            record.s3_object_key,
            path,
            expected_size=record.size_bytes,
            expected_sha256=record.sha256,
        )
        log(f"[{fmt.source}] downloaded part {index}")
        parts.append(path)
    bronze = staging / "bronze"
    bronze.mkdir()
    bundle.restore(data["files"], parts, bronze)
    if target.exists():
        shutil.rmtree(target)
    bronze.rename(target)
    shutil.rmtree(staging, ignore_errors=True)
    return target
