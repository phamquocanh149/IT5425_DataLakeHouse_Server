"""Versioned transport for the historical USGS Bronze workspace."""

import hashlib
import json
import re
import shutil
from datetime import date

from climate_platform.modules.processing.auto_publish import safe_archive_parts

DATE = "2022-12-31"
PREFIX = "usgs/workspace-v1/"
MANIFEST = PREFIX + "manifest"
PART_SIZE = 16 * 1024**2
MAX_PARTS = 256
MAX_FILES = 150_000
REQUIRED = {
    "catalog.json",
    "checkpoint.sqlite",
    "grid_huc_inputs/grid.csv",
    "grid_huc_inputs/wbd/WBDHU8.gpkg",
}
OPTIONAL = {
    "grid_huc_inputs/grid.source.json",
    "grid_huc_inputs/wbd/wbd_source.json",
}


def allowed(name):
    return name in REQUIRED | OPTIONAL or name.startswith(("raw/", "normalized/"))


def part_key(bundle_id, index):
    return f"{PREFIX}{bundle_id}/{index:04d}"


def manifest_source_date(data):
    """Return the snapshot date, accepting the original v1 date for older bundles."""
    value = data.get("source_date", DATE)
    if not isinstance(value, str):
        raise ValueError("Invalid USGS bundle source date")
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("Invalid USGS bundle source date") from exc
    if parsed.isoformat() != value:
        raise ValueError("Invalid USGS bundle source date")
    return value


def _check_entry(entry, limit):
    if (
        type(entry["size"]) is not int
        or not 0 <= entry["size"] <= limit
        or not re.fullmatch(r"[a-f0-9]{64}", entry["sha256"])
    ):
        raise ValueError("Invalid USGS bundle inventory entry")


def load_manifest(path):
    data = json.loads(path.read_bytes())
    files, parts = data["files"], data["parts"]
    if data["version"] != 1 or not (0 < len(parts) <= MAX_PARTS and 0 < len(files) <= MAX_FILES):
        raise ValueError("Unsupported USGS bundle or inventory size")
    manifest_source_date(data)
    names = set()
    for entry in files:
        name = entry["path"]
        if name != "/".join(safe_archive_parts(name)) or not allowed(name):
            raise ValueError("Invalid USGS workspace path")
        if name.casefold() in names:
            raise ValueError("Duplicate USGS workspace path")
        names.add(name.casefold())
        _check_entry(entry, PART_SIZE * MAX_PARTS)
    for index, entry in enumerate(parts):
        _check_entry(entry, PART_SIZE)
        if not entry["size"] or (index < len(parts) - 1 and entry["size"] != PART_SIZE):
            raise ValueError("Invalid USGS part length")
    if (
        not {name.casefold() for name in REQUIRED} <= names
        or not all(any(n.startswith(prefix) for n in names) for prefix in ("raw/", "normalized/"))
        or sum(e["size"] for e in files) != sum(e["size"] for e in parts)
    ):
        raise ValueError("Incomplete USGS workspace inventory")
    return data


def restore(files, parts, root):
    """Copy the ordered byte stream into the verified workspace inventory."""
    total = sum(p.stat().st_size for p in parts)
    if shutil.disk_usage(root).free < total:
        raise ValueError("Insufficient space to reconstruct USGS Bronze")

    def blocks():
        for part in parts:
            with part.open("rb") as stream:
                yield from iter(lambda: stream.read(1024**2), b"")

    blocks_iter = blocks()
    pending = b""
    for entry in files:
        target = root / entry["path"]
        target.parent.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256()
        remaining = entry["size"]
        with target.open("xb") as output:
            while remaining:
                if not pending:
                    pending = next(blocks_iter, b"")
                    if not pending:
                        raise ValueError("Truncated USGS bundle")
                block, pending = pending[:remaining], pending[remaining:]
                output.write(block)
                digest.update(block)
                remaining -= len(block)
        if digest.hexdigest() != entry["sha256"]:
            raise ValueError("USGS workspace file checksum mismatch")
    if pending or next(blocks_iter, b""):
        raise ValueError("Trailing bytes in USGS bundle")
