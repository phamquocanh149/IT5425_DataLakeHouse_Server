"""Publish a completed Gold->warehouse merge to the ``climate-warehouse`` bucket.

The datamart writes one immutable build ``<name>.{csv,parquet,manifest.json}`` locally. This
module uploads that build under ``snapshots/<name>/build=<stamp>/`` (data files first, the
manifest last) and then flips the small ``snapshots/<name>/current.json`` pointer, so a reader
that follows the pointer never sees a manifest before the data it describes. Uploads reuse
:class:`~climate_platform.s3.layers.LayerStore`, which verifies every object's SHA-256 and size.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from climate_platform.datamart import spec
from climate_platform.medallion.io import file_hash, read_json, write_json_atomic

SNAPSHOT_ROOT = "snapshots"

_CONTENT_TYPES = {
    ".csv": "text/csv",
    ".parquet": "application/vnd.apache.parquet",
    ".json": "application/json",
}


def snapshot_prefix(name: str = spec.DEFAULT_NAME) -> str:
    return f"{SNAPSHOT_ROOT}/{name}"


def pointer_key(name: str = spec.DEFAULT_NAME) -> str:
    return f"{snapshot_prefix(name)}/current.json"


def build_id(manifest: dict, manifest_path) -> str:
    """A sortable, filesystem-safe id derived from the manifest's ``generated_at``."""
    raw = str(manifest.get("generated_at") or "")
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return file_hash(manifest_path)[:16]
    return parsed.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _content_type(path: Path) -> str:
    return _CONTENT_TYPES.get(path.suffix.lower(), "application/octet-stream")


def _publish(store, path: Path, key: str) -> dict:
    result = store.publish(path, key, content_type=_content_type(path))
    return {
        "key": result["key"],
        "sha256": result["sha256"],
        "size_bytes": result["size_bytes"],
        "uploaded": result["uploaded"],
    }


def publish_snapshot(output_dir, store, *, name: str = spec.DEFAULT_NAME, log=print) -> dict:
    """Upload ``name``'s completed build and point ``current.json`` at it last."""
    output_dir = Path(output_dir)
    manifest_path = output_dir / f"{name}.manifest.json"
    manifest = read_json(manifest_path)
    identifier = build_id(manifest, manifest_path)
    prefix = f"{snapshot_prefix(name)}/build={identifier}"

    published = {}
    for suffix in (".csv", ".parquet"):
        path = output_dir / f"{name}{suffix}"
        if path.is_file():
            published[path.name] = _publish(store, path, f"{prefix}/{path.name}")
    published[manifest_path.name] = _publish(store, manifest_path, f"{prefix}/{manifest_path.name}")
    log(f"[warehouse-publish] uploaded {len(published)} objects under {prefix}")

    pointer = {
        "name": name,
        "build": identifier,
        "manifest": published[manifest_path.name]["key"],
        "files": {
            filename: entry["key"]
            for filename, entry in published.items()
            if filename != manifest_path.name
        },
        "rows": manifest.get("rows"),
        "weeks": manifest.get("weeks"),
        "generated_at": manifest.get("generated_at"),
    }
    pointer_path = output_dir / f"{name}.current.json"
    write_json_atomic(pointer_path, pointer)
    pointer_entry = _publish(store, pointer_path, pointer_key(name))
    return {
        "prefix": prefix,
        "build": identifier,
        "pointer": pointer_entry["key"],
        "objects": published,
    }
