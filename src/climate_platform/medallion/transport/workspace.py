"""Dataset-agnostic workspace export: gate, snapshot and package a Bronze tree.

One job: hold a shared workspace lock, run the dataset gate, optionally snapshot a SQLite
checkpoint through the backup API, enumerate the files and hand them to ``bundle.write``.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

from climate_platform.medallion.lock import shared_run
from climate_platform.medallion.transport import bundle
from climate_platform.medallion.transport.spec import WorkspaceSpec


def export(source, output, source_date, spec: WorkspaceSpec, *, gate=None, entries=None):
    """Export ``source`` into ``output`` while holding a shared workspace lock.

    ``gate`` runs first and raises when the workspace is not complete. ``entries`` overrides
    the default inventory and returns ``(name, path)`` pairs (used by datasets whose bundle
    members are produced on the fly).
    """
    source = Path(source).resolve()
    output = Path(output).resolve()
    source_date = bundle.manifest_source_date({"source_date": source_date}, spec.format)
    with shared_run(source / spec.lock_name):
        return _export_locked(source, output, source_date, spec, gate, entries)


def _export_locked(source, output, source_date, spec, gate, entries):
    if gate is not None:
        gate(source)
    output.mkdir(parents=True, exist_ok=False)
    prepared = []
    if spec.checkpoint:
        checkpoint = output / spec.checkpoint
        checkpoint_source = source / spec.checkpoint
        with closing(sqlite3.connect(checkpoint_source.as_uri() + "?mode=ro", uri=True)) as db:
            with closing(sqlite3.connect(checkpoint)) as target:
                db.backup(target)
        prepared.append((spec.checkpoint, checkpoint))
    if entries is not None:
        prepared.extend(entries(source))
    else:
        prepared.extend((name, source / name) for name in spec.entries(source))
    names = {name for name, _ in prepared}
    missing = spec.required - names
    if missing:
        raise ValueError(f"Workspace is missing required files: {sorted(missing)}")
    return bundle.write(prepared, output, spec.format, source_date)
