"""Decide when a source's serving snapshot must be rebuilt, and build it once per input change.

Publishers call :func:`maybe_refresh` after a medallion run. The trigger fingerprints the
source's local Silver/Gold inputs (path, size, mtime-ns), compares it with the last built
fingerprint stored in ``_build_state.json`` and skips when nothing changed. A changed (or
missing) fingerprint runs a **versioned** rebuild, so ``/api/*`` keeps the previous snapshot
until the new one verifies and swaps in.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from climate_platform.serving import paths, publish_version, refresh


def fingerprint(*inputs) -> str:
    """A deterministic content-shape hash over input files/dirs (size + mtime-ns, no reads)."""
    items = []
    for raw in inputs:
        if not raw:
            continue
        path = Path(raw)
        if path.is_file():
            stat = path.stat()
            items.append((str(path), stat.st_size, stat.st_mtime_ns))
        elif path.is_dir():
            for child in sorted(path.rglob("*")):
                if child.is_file():
                    stat = child.stat()
                    items.append((str(child.relative_to(path)), stat.st_size, stat.st_mtime_ns))
    return hashlib.sha256(json.dumps(items, sort_keys=True).encode("utf-8")).hexdigest()


def maybe_build_versioned(
    key: str,
    builder,
    *,
    fingerprint_paths=(),
    serving_dir=None,
    requires=(),
    force: bool = False,
    build_id: str | None = None,
    keep: int | None = None,
    log=print,
) -> dict:
    """Build a source-agnostic serving artifact (catalog, grid) once per input change.

    ``builder(version_dir)`` must write into the version directory (the caller passes
    ``publish_version.build_version`` semantics: verify + atomic swap + prune). ``requires``
    lists paths that must exist first; when none does, the build is skipped instead of writing
    an incomplete snapshot.
    """
    if requires and not any(Path(item).exists() for item in requires):
        log(f"[serving-trigger] {key} inputs missing; skip")
        return {"key": key, "skipped": True, "reason": "inputs missing", "fingerprint": None}

    base = paths.serving_base(serving_dir)
    shape = fingerprint(*fingerprint_paths)
    state = publish_version.read_build_state(base)
    if not force and state.get("sources", {}).get(key) == shape:
        log(f"[serving-trigger] {key} unchanged ({shape[:12]}); skip")
        return {"key": key, "skipped": True, "fingerprint": shape}

    report = publish_version.build_version(
        base,
        builder,
        build_id=build_id,
        keep=keep,
        seed=True,
        log=log,
    )
    publish_version.update_build_state(base, source=key, fingerprint=shape)
    return {"key": key, "skipped": False, "fingerprint": shape, "report": report}


def maybe_refresh(
    source: str,
    *,
    fingerprint_paths,
    serving_dir=None,
    force: bool = False,
    build_id: str | None = None,
    keep: int | None = None,
    log=print,
    **refresh_kwargs,
) -> dict:
    """Rebuild ``source`` only when its inputs changed; return the build report or a skip."""
    base = paths.serving_base(serving_dir)
    shape = fingerprint(*fingerprint_paths)
    state = publish_version.read_build_state(base)
    if not force and state.get("sources", {}).get(source) == shape:
        log(f"[serving-trigger] {source} unchanged ({shape[:12]}); skip")
        return {"source": source, "skipped": True, "fingerprint": shape}

    report = refresh.refresh_source(
        source,
        serving_dir=serving_dir,
        versioned=True,
        build_id=build_id,
        keep=keep,
        log=log,
        **refresh_kwargs,
    )
    publish_version.update_build_state(base, source=source, fingerprint=shape)
    return {"source": source, "skipped": False, "fingerprint": shape, **report}
