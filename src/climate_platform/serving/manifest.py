"""Serving artifact manifests (sha256, row count, schema, lineage).

Every serving artifact tree carries a ``manifest.json`` so the dashboard can audit exactly
which Silver/Gold inputs produced a precomputed table. The manifest checksum is the sha256 of
its own canonical JSON minus the ``checksum`` field.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

from climate_platform.medallion.io import file_hash, write_json_atomic

MANIFEST_NAME = "manifest.json"
MANIFEST_VERSION = 2


def _file_entry(path: Path, base: Path) -> dict:
    return {
        "path": path.relative_to(base).as_posix(),
        "sha256": file_hash(path),
        "bytes": path.stat().st_size,
    }


def collect_files(directory: str | Path, *, exclude=(MANIFEST_NAME,)) -> list[dict]:
    base = Path(directory)
    entries = []
    for path in sorted(base.rglob("*")):
        if not path.is_file() or path.name in exclude:
            continue
        entries.append(_file_entry(path, base))
    return entries


def manifest_checksum(manifest: dict) -> str:
    body = {key: value for key, value in manifest.items() if key != "checksum"}
    return hashlib.sha256(
        json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def write_manifest(
    directory: str | Path,
    *,
    layer: str = "serving",
    source: str,
    dataset: str,
    files: list[dict] | None = None,
    rows: int | None = None,
    schema: list[dict] | None = None,
    source_manifest_ids: list[str] | None = None,
    snapshot: str | None = None,
    extra: dict | None = None,
) -> Path:
    """Write ``manifest.json`` last, after the referenced files exist."""
    base = Path(directory)
    base.mkdir(parents=True, exist_ok=True)
    manifest = {
        "manifest_version": MANIFEST_VERSION,
        "layer": layer,
        "source": source,
        "dataset": dataset,
        "snapshot": snapshot,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source_manifest_ids": list(source_manifest_ids or []),
        "files": files if files is not None else collect_files(base),
        "rows": rows,
        "schema": schema or [],
    }
    if extra:
        manifest.update(extra)
    manifest["checksum"] = manifest_checksum(manifest)
    target = base / MANIFEST_NAME
    write_json_atomic(target, manifest)
    return target
