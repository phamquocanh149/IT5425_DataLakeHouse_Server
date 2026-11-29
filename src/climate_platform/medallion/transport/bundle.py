"""Dataset-agnostic bundle encoding: fixed-size parts plus a validated manifest.

One job: turn ordered ``(name, path)`` entries into ``part-0000.bin`` files and a JSON
manifest, then verify and restore that byte stream. The dataset-specific policy (which
paths are allowed, part sizing, snapshot date) lives in a ``BundleFormat``.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
from datetime import date
from pathlib import Path

from climate_platform.common.fs import safe_archive_parts
from climate_platform.medallion.transport.spec import BundleFormat

MANIFEST_NAME = "manifest.json"


def manifest_source_date(data, fmt: BundleFormat) -> str:
    """Return the snapshot date, accepting the format default for older bundles."""
    value = data.get("source_date", fmt.default_date)
    if not isinstance(value, str):
        raise ValueError("Invalid bundle source date")
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("Invalid bundle source date") from exc
    if parsed.isoformat() != value:
        raise ValueError("Invalid bundle source date")
    return value


def build(entries, output, fmt: BundleFormat, source_date):
    """Stream ``(name, path)`` entries into fixed-size parts; return the inventory dict."""
    source_date = manifest_source_date({"source_date": source_date}, fmt)
    output = Path(output)
    inventory = {"version": 1, "source_date": source_date, "files": [], "parts": []}
    buffer = bytearray()

    def flush():
        index = len(inventory["parts"])
        if index >= fmt.max_parts:
            raise ValueError(f"{fmt.source} bundle exceeds maximum part count")
        (output / f"part-{index:04d}.bin").write_bytes(buffer)
        inventory["parts"].append(
            {"size": len(buffer), "sha256": hashlib.sha256(buffer).hexdigest()}
        )
        buffer.clear()

    for name, path in entries:
        digest = hashlib.sha256()
        size = 0
        with Path(path).open("rb") as stream:
            while block := stream.read(fmt.part_size - len(buffer)):
                digest.update(block)
                size += len(block)
                buffer.extend(block)
                if len(buffer) == fmt.part_size:
                    flush()
        inventory["files"].append({"path": name, "size": size, "sha256": digest.hexdigest()})
    if buffer:
        flush()
    return inventory


def write(entries, output, fmt: BundleFormat, source_date):
    """Encode ``(name, path)`` entries into parts plus a validated ``manifest.json``."""
    output = Path(output)
    inventory = build(entries, output, fmt, source_date)
    manifest = output / MANIFEST_NAME
    manifest.write_text(json.dumps(inventory, separators=(",", ":")) + "\n")
    load_manifest(manifest, fmt)
    if manifest.stat().st_size > fmt.part_size:
        raise ValueError(f"{fmt.source} manifest exceeds upload budget")
    return manifest


def _check_entry(entry, limit):
    if (
        type(entry["size"]) is not int
        or not 0 <= entry["size"] <= limit
        or not _is_sha256(entry["sha256"])
    ):
        raise ValueError("Invalid bundle inventory entry")


def _is_sha256(value):
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value) is not None


def load_manifest(path, fmt: BundleFormat, *, required=frozenset(), required_prefixes=()):
    """Load and validate a manifest; optionally require named files or path prefixes."""
    data = json.loads(Path(path).read_bytes())
    files, parts = data["files"], data["parts"]
    if data["version"] != 1 or not (
        0 < len(parts) <= fmt.max_parts and 0 < len(files) <= fmt.max_files
    ):
        raise ValueError("Unsupported bundle or inventory size")
    manifest_source_date(data, fmt)
    names = set()
    for entry in files:
        name = entry["path"]
        if name != "/".join(safe_archive_parts(name)) or not fmt.allowed(name):
            raise ValueError("Invalid workspace path")
        if name.casefold() in names:
            raise ValueError("Duplicate workspace path")
        names.add(name.casefold())
        _check_entry(entry, fmt.part_size * fmt.max_parts)
    for index, entry in enumerate(parts):
        _check_entry(entry, fmt.part_size)
        if not entry["size"] or (index < len(parts) - 1 and entry["size"] != fmt.part_size):
            raise ValueError("Invalid part length")
    if sum(e["size"] for e in files) != sum(e["size"] for e in parts):
        raise ValueError("Incomplete workspace inventory")
    if not {name.casefold() for name in required} <= names:
        raise ValueError("Incomplete workspace inventory")
    if not all(any(name.startswith(prefix) for name in names) for prefix in required_prefixes):
        raise ValueError("Incomplete workspace inventory")
    return data


def restore(files, parts, root):
    """Copy the ordered byte stream into the verified workspace inventory."""
    total = sum(p.stat().st_size for p in parts)
    if shutil.disk_usage(root).free < total:
        raise ValueError("Insufficient space to reconstruct workspace")

    def blocks():
        for part in parts:
            with part.open("rb") as stream:
                yield from iter(lambda: stream.read(1024**2), b"")

    blocks_iter = blocks()
    pending = b""
    for entry in files:
        target = Path(root) / entry["path"]
        target.parent.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256()
        remaining = entry["size"]
        with target.open("xb") as output:
            while remaining:
                if not pending:
                    pending = next(blocks_iter, b"")
                    if not pending:
                        raise ValueError("Truncated bundle")
                block, pending = pending[:remaining], pending[remaining:]
                output.write(block)
                digest.update(block)
                remaining -= len(block)
        if digest.hexdigest() != entry["sha256"]:
            raise ValueError("Workspace file checksum mismatch")
    if pending or next(blocks_iter, b""):
        raise ValueError("Trailing bytes in bundle")
