"""Publish the local serving tree to the ``climate-serving`` bucket.

Keys are the relative paths under the local serving root (the same layout the monitor API
reads), so publishing is a straight, idempotent, checksum-verified upload through
:class:`climate_platform.s3.layers.LayerStore`.
"""

from __future__ import annotations

from pathlib import Path

from climate_platform.config import settings

_CONTENT_TYPES = {
    ".json": "application/json",
    ".parquet": "application/octet-stream",
    ".csv": "text/csv",
}


def _content_type(path: Path) -> str:
    return _CONTENT_TYPES.get(path.suffix.lower(), "application/octet-stream")


def publish_tree(
    root: str | Path,
    *,
    bucket: str | None = None,
    store=None,
    key_prefix: str = "",
    log=print,
) -> list[dict]:
    """Upload every file under ``root`` to ``bucket``; returns publish receipts."""
    if store is None:
        from climate_platform.s3.layers import LayerStore

        store = LayerStore(bucket or settings.S3_BUCKET_SERVING)
    base = Path(root)
    if not base.exists():
        raise FileNotFoundError(f"Serving root does not exist: {base}")
    receipts = []
    for path in sorted(base.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(base).as_posix()
        key = f"{key_prefix}/{relative}".lstrip("/") if key_prefix else relative
        result = store.publish(path, key, content_type=_content_type(path))
        receipts.append(result)
        log(f"[serving-publish] {key} ({result.get('size_bytes')} bytes)")
    return receipts
