"""USGS transport bundle: the shared transport layer bound to the USGS workspace format.

One job: keep the USGS bundle contract (prefix, allowed paths, required files, part sizing)
and delegate the encoding/validation to ``medallion.transport.bundle``. The module globals
stay mutable so callers/tests can tune part sizing at runtime.
"""

from climate_platform.medallion.transport import bundle as _bundle
from climate_platform.medallion.transport.spec import BundleFormat

DATE = "2022-12-31"
PREFIX = "usgs/workspace-v1/"
MANIFEST = PREFIX + "manifest"
PART_SIZE = 16 * 1024**2
MAX_PARTS = 256
MAX_FILES = 150_000
REQUIRED = {
    "catalog.json",
    "checkpoint.sqlite",
    "grid_huc_inputs/grid.csv",
    "grid_huc_inputs/wbd/WBDHU8.gpkg",
}
OPTIONAL = {
    "grid_huc_inputs/grid.source.json",
    "grid_huc_inputs/wbd/wbd_source.json",
}


def allowed(name):
    return name in REQUIRED | OPTIONAL or name.startswith(("raw/", "normalized/"))


def format():
    """Build the current USGS bundle format from the mutable module globals."""
    return BundleFormat(
        source="usgs",
        prefix=PREFIX,
        default_date=DATE,
        allowed=allowed,
        part_size=PART_SIZE,
        max_parts=MAX_PARTS,
        max_files=MAX_FILES,
    )


def manifest_source_date(data):
    return _bundle.manifest_source_date(data, format())


def build(entries, output, source_date):
    return _bundle.build(entries, output, format(), source_date)


def write(entries, output, source_date):
    return _bundle.write(entries, output, format(), source_date)


def load_manifest(path):
    return _bundle.load_manifest(
        path, format(), required=REQUIRED, required_prefixes=("raw/", "normalized/")
    )


def restore(files, parts, root):
    return _bundle.restore(files, parts, root)


def part_key(bundle_id, index):
    return format().part_key(bundle_id, index)
