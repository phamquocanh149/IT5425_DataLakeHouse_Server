"""NOAA Bronze workspace transport: snapshot one complete ``ingest_date`` partition.

One job: bind the shared transport layer to NOAA. A workspace bundle is a single complete
crawl snapshot (``_manifest.json`` plus every kept source file), which the publisher can
restore under ``ingest_date=<date>/``.
"""

from __future__ import annotations

from pathlib import Path

from climate_platform.datasets.noaa import bronze
from climate_platform.datasets.noaa import spec as noaa_spec
from climate_platform.medallion.transport import upload as _upload
from climate_platform.medallion.transport import workspace as _workspace
from climate_platform.medallion.transport.spec import BundleFormat, WorkspaceSpec

SOURCE = "noaa"
PREFIX = "noaa/workspace-v1/"
REQUIRED = frozenset({"_manifest.json", *noaa_spec.REQUIRED_BRONZE_FILES})


def format():
    return BundleFormat(
        source=SOURCE,
        prefix=PREFIX,
        default_date="2022-12-31",
        allowed=lambda name: "/" not in name and not name.startswith("."),
    )


def _snapshot(root, source_date):
    candidate = Path(root) / f"ingest_date={source_date}"
    if candidate.is_dir():
        return candidate
    complete = [
        path
        for path in sorted(Path(root).glob("ingest_date=*"))
        if bronze.is_snapshot_complete(path)
    ]
    if not complete:
        raise ValueError("No complete NOAA Bronze snapshot found")
    return complete[-1]


def _gate(snapshot):
    readiness = bronze.inspect(snapshot)
    if not readiness.ready:
        raise ValueError(readiness.reason)


def _entries(snapshot):
    return [
        (path.name, path)
        for path in sorted(Path(snapshot).iterdir())
        if path.is_file() and path.name != ".DS_Store"
    ]


def export(source, output, source_date):
    """Package one complete NOAA snapshot (selected by date, else newest complete)."""
    root = Path(source).resolve()
    snapshot = _snapshot(root, source_date)
    date = snapshot.name.removeprefix("ingest_date=")
    spec = WorkspaceSpec(source=SOURCE, format=format(), required=REQUIRED)
    return _workspace.export(
        root,
        output,
        date,
        spec,
        gate=lambda _: _gate(snapshot),
        entries=lambda _: _entries(snapshot),
    )


def upload(output, url, api_key, log=print):
    """Upload a previously exported NOAA bundle, resuming from ``*.uploaded`` markers."""
    return _upload.run(output, url, api_key, format(), log)
