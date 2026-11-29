"""Export a paused USGS Bronze workspace into a transport bundle directory.

One job: gate the source workspace (workflow/quality/audit reports), snapshot the checkpoint
through the SQLite backup API, enumerate the workspace files, and hand them to
``bundle.write``. It writes only bundle artifacts; transport to the Server lives in ``upload``.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

from climate_platform.datasets.usgs.bundle import (
    OPTIONAL,
    REQUIRED,
    manifest_source_date,
    write,
)
from climate_platform.medallion.lock import shared_run

REPORTS = (
    ("workflow_status", "status", "complete"),
    ("quality", "all_jobs_successful", True),
    ("raw_audit", "passed", True),
)


def export(source, output, source_date):
    """Export ``source`` into ``output`` while holding a shared (reader) workspace lock."""
    source = Path(source).resolve()
    output = Path(output).resolve()
    source_date = manifest_source_date({"source_date": source_date})
    with shared_run(source / ".pipeline.lock"):
        return _export_locked(source, output, source_date)


def _export_locked(source, output, source_date):
    for name, field, expected in REPORTS:
        data = json.loads((source / f"reports/{name}.json").read_text())
        if data.get(field) != expected:
            raise ValueError(f"Source report {name} has not passed")
    output.mkdir(parents=True, exist_ok=False)
    checkpoint = output / "checkpoint.sqlite"
    # SQLite backup API (documented exception to the ORM rule): snapshot the live checkpoint
    # consistently instead of copying the file and its WAL.
    with closing(sqlite3.connect((source / checkpoint.name).as_uri() + "?mode=ro", uri=True)) as db:
        with closing(sqlite3.connect(checkpoint)) as target:
            db.backup(target)
    names = sorted(
        REQUIRED
        | {name for name in OPTIONAL if (source / name).is_file()}
        | {
            path.relative_to(source).as_posix()
            for folder in ("raw", "normalized")
            for path in (source / folder).rglob("*")
            if path.is_file() and path.name != ".DS_Store"
        }
    )
    entries = []
    for name in names:
        path = checkpoint if name == checkpoint.name else source / name
        if path.is_symlink() or not path.resolve().is_relative_to(
            path.parent if path == checkpoint else source
        ):
            raise ValueError(f"Invalid source file: {name}")
        entries.append((name, path))
    return write(entries, output, source_date)
