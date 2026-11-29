"""USGS transport upload: the shared uploader bound to the USGS bundle format."""

from climate_platform.datasets.usgs import bundle
from climate_platform.medallion.transport import upload as _upload


def run(output, url, api_key, log=print):
    """Upload every part then the manifest, skipping parts with a matching marker."""
    return _upload.run(output, url, api_key, bundle.format(), log)
