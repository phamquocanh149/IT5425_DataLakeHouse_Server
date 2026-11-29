"""Bronze workspace transport: export -> bundle -> upload -> restore.

One layer for moving a dataset Bronze workspace as a content-addressed snapshot instead of
per-file uploads. Datasets describe their workspace with a ``WorkspaceSpec`` (allowed paths,
required files, whether a SQLite checkpoint is snapshotted) and reuse the same bundle,
upload and restore plumbing that USGS previously kept privately.

Modules:
- ``spec``      — ``BundleFormat`` / ``WorkspaceSpec`` contract
- ``bundle``    — fixed-size parts + validated manifest (build/write/load/restore)
- ``workspace`` — gate, snapshot and package a Bronze tree
- ``upload``    — resumable upload with per-part markers
- ``restore``   — server-side download and atomic restore into a Bronze cache root
"""

from climate_platform.medallion.transport import bundle, restore, spec, upload, workspace
from climate_platform.medallion.transport.spec import BundleFormat, WorkspaceSpec

__all__ = [
    "BundleFormat",
    "WorkspaceSpec",
    "bundle",
    "restore",
    "spec",
    "upload",
    "workspace",
]
