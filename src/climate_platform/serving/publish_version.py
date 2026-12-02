"""Versioned serving builds: immutable snapshot + atomic ``current`` swap.

One job: turn a serving build into a zero-downtime deploy. A build writes a brand-new tree
under ``<base>/versions/<build_id>``, verifies it, then flips ``<base>/current`` (a symlink)
with ``os.replace`` so a reader either sees the whole old version or the whole new one, never a
mix and never a missing path. A failed build leaves ``current`` untouched; old versions are
pruned by retention after a successful swap.

The builders themselves are unchanged: :func:`build_version` hands the version directory to a
callable, and :func:`versioned_build` exposes the same as a context manager for multi-command
entrypoints such as ``build_serving.py``.
"""

from __future__ import annotations

import os
import shutil
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from climate_platform.config import settings
from climate_platform.medallion.io import read_json, write_json_atomic
from climate_platform.medallion.lock import exclusive_run
from climate_platform.serving import paths

BUILD_STATE_NAME = "_build_state.json"
BUILD_LOCK_NAME = ".serving-build.lock"
# Never prune a version this young: a reader may have resolved it just before a swap.
PRUNE_MIN_AGE_SECONDS = 300


def new_build_id(now: datetime | None = None) -> str:
    """A sortable, filesystem-safe build id: UTC timestamp plus a short uniqueness suffix."""
    stamp = (now or datetime.now(timezone.utc)).strftime("%Y%m%dT%H%M%S.%fZ")
    return f"{stamp}-{uuid.uuid4().hex[:6]}"


def current_target(base: str | Path | None = None) -> Path | None:
    """The directory ``current`` points at, or ``None`` when versioning is not in effect."""
    pointer = paths.current_pointer(base)
    try:
        if pointer.is_dir():
            return pointer.resolve()
    except OSError:
        return None
    return None


def verify_version(version_dir: str | Path) -> dict:
    """Fail closed when a version is empty, has leftover temp files, or a feed lacks a manifest."""
    base = Path(version_dir)
    files = [path for path in base.rglob("*") if path.is_file()]
    if not files:
        raise ValueError(f"Serving version {base} has no files")
    leftovers = [path for path in base.rglob("*.tmp")]
    if leftovers:
        raise ValueError(f"Serving version {base} has leftover temp files: {leftovers[:3]}")
    feed_names = []
    feeds = base / "feeds"
    if feeds.is_dir():
        for feed in sorted(feeds.iterdir()):
            if feed.is_dir():
                feed_names.append(feed.name)
                if not (feed / "manifest.json").is_file():
                    raise ValueError(f"Serving feed {feed.name} is missing manifest.json")
    return {"files": len(files), "feeds": feed_names}


def seed_from_current(base: str | Path | None, version_dir: str | Path) -> int:
    """Populate ``version_dir`` from the active version so an incremental build is complete.

    Files are hardlinked (cheap, same filesystem) and copied otherwise. A later overwrite via
    ``os.replace`` allocates a new inode, so the previous version keeps its own bytes.
    """
    base = paths.serving_base(base)
    source = current_target(base)
    if source is None:
        return 0
    destination = Path(version_dir)
    seeded = 0
    for path in sorted(source.rglob("*")):
        if path.is_symlink() or not path.is_file():
            continue
        target = destination / path.relative_to(source)
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.link(path, target)
        except OSError:
            shutil.copy2(path, target)
        seeded += 1
    return seeded


def _swap_current(base: Path, version_dir: Path) -> None:
    """Atomically repoint ``current`` at ``version_dir`` (symlink + ``os.replace``)."""
    base.mkdir(parents=True, exist_ok=True)
    pointer = paths.current_pointer(base)
    relative = os.path.relpath(version_dir, base)
    temporary = base / f".current.{uuid.uuid4().hex}.tmp"
    try:
        temporary.symlink_to(relative, target_is_directory=True)
        os.replace(temporary, pointer)
    finally:
        if temporary.is_symlink():
            temporary.unlink(missing_ok=True)


def prune_versions(base: str | Path | None = None, keep: int | None = None) -> list[str]:
    """Remove old version directories, never the active one; return the removed build ids."""
    base = paths.serving_base(base)
    vroot = paths.versions_root(base)
    if not vroot.is_dir():
        return []
    retention = keep if keep is not None else settings.SERVING_VERSION_RETENTION
    versions = sorted((path for path in vroot.iterdir() if path.is_dir()), key=lambda p: p.name)
    active = current_target(base)
    keep_set = set(versions[-retention:])
    now = time.time()
    removed = []
    for version in versions:
        if active is not None and version.resolve() == active:
            continue
        if version in keep_set:
            continue
        try:
            if now - version.stat().st_mtime < PRUNE_MIN_AGE_SECONDS:
                continue
        except OSError:
            pass
        shutil.rmtree(version, ignore_errors=True)
        removed.append(version.name)
    return removed


@contextmanager
def versioned_build(
    base: str | Path | None = None,
    *,
    build_id: str | None = None,
    keep: int | None = None,
    seed: bool = False,
    log=print,
):
    """Yield a fresh version directory; verify + swap + prune on clean exit, clean up on error.

    Set ``seed=True`` for incremental builds: the new version starts as a hardlink copy of the
    active one, so feeds not rebuilt by this source still resolve, then the build overwrites
    only its own artifacts. A full build (every artifact) can leave ``seed`` off.
    """
    base = paths.serving_base(base)
    build_id = build_id or new_build_id()
    version_dir = paths.versions_root(base) / build_id
    if version_dir.exists():
        raise FileExistsError(f"Serving version already exists: {version_dir}")
    lock = base / BUILD_LOCK_NAME
    base.mkdir(parents=True, exist_ok=True)
    with exclusive_run(lock):
        version_dir.mkdir(parents=True, exist_ok=False)
        try:
            if seed:
                seeded = seed_from_current(base, version_dir)
                log(f"[serving-version] seeded {seeded} files from current")
            yield version_dir
            report = verify_version(version_dir)
            _swap_current(base, version_dir)
            removed = prune_versions(base, keep=keep)
            update_build_state(base, build_id=build_id, extra={"verify": report, "pruned": removed})
            log(f"[serving-version] active {build_id}; pruned={removed}")
        except Exception:
            shutil.rmtree(version_dir, ignore_errors=True)
            raise


def build_version(base, builder, *, build_id=None, keep=None, seed=False, log=print) -> dict:
    """Run ``builder(version_dir)`` inside :func:`versioned_build`; return its result."""
    with versioned_build(base, build_id=build_id, keep=keep, seed=seed, log=log) as version_dir:
        result = builder(version_dir)
    return result


def build_state_path(base: str | Path | None = None) -> Path:
    return paths.serving_base(base) / BUILD_STATE_NAME


def read_build_state(base: str | Path | None = None) -> dict:
    path = build_state_path(base)
    if not path.is_file():
        return {}
    return read_json(path)


def update_build_state(
    base: str | Path | None,
    *,
    build_id: str | None = None,
    source: str | None = None,
    fingerprint: str | None = None,
    extra: dict | None = None,
) -> dict:
    """Merge a build record into ``_build_state.json`` (per-source fingerprints survive)."""
    state = read_build_state(base)
    sources = dict(state.get("sources") or {})
    if source is not None and fingerprint is not None:
        sources[source] = fingerprint
    payload = {
        **state,
        "build_id": build_id or state.get("build_id"),
        "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "sources": sources,
    }
    if extra:
        payload.update(extra)
    write_json_atomic(build_state_path(base), payload)
    return payload
