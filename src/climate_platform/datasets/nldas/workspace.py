"""NLDAS Bronze workspace transport: gate, snapshot and upload the hourly NetCDF tree.

One job: bind the shared transport layer to NLDAS. A workspace bundle is every ``*.nc`` hour
under the Bronze root, so a consistent snapshot can be shipped and restored without the
per-file upload path.
"""

from __future__ import annotations

from climate_platform.datasets.nldas import bronze
from climate_platform.medallion.transport import upload as _upload
from climate_platform.medallion.transport import workspace as _workspace
from climate_platform.medallion.transport.spec import BundleFormat, WorkspaceSpec

SOURCE = "nldas"
PREFIX = "nldas/workspace-v1/"
PRODUCTS = ("FORA", "NOAH")


def format():
    return BundleFormat(
        source=SOURCE,
        prefix=PREFIX,
        default_date="2022-12-31",
        allowed=lambda name: name.lower().endswith(".nc"),
    )


def spec():
    return WorkspaceSpec(
        source=SOURCE,
        format=format(),
        include_prefixes=("",),
    )


def _gate(root):
    hours = sum(len(bronze.inventory(root, product)) for product in PRODUCTS)
    if hours == 0:
        raise ValueError("NLDAS Bronze workspace has no hourly NetCDF files")


def export(source, output, source_date):
    """Package every hourly NetCDF under ``source`` into a transport bundle."""
    return _workspace.export(source, output, source_date, spec(), gate=_gate)


def upload(output, url, api_key, log=print):
    """Upload a previously exported NLDAS bundle, resuming from ``*.uploaded`` markers."""
    return _upload.run(output, url, api_key, format(), log)
