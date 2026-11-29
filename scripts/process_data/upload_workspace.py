"""CLI: export any dataset Bronze workspace to a bundle, then upload it via the API.

Entrypoint only: the per-dataset export/upload functions live in
``climate_platform.datasets.<source>.workspace`` and share ``medallion.transport``.
"""

import argparse
import os
from pathlib import Path

from climate_platform.datasets.nldas import workspace as nldas_workspace
from climate_platform.datasets.noaa import workspace as noaa_workspace
from climate_platform.datasets.usdm import workspace as usdm_workspace
from climate_platform.datasets.usgs import upload as usgs_upload
from climate_platform.datasets.usgs import workspace as usgs_workspace

EXPORTERS = {
    "usgs": usgs_workspace.export,
    "nldas": nldas_workspace.export,
    "noaa": noaa_workspace.export,
    "usdm": usdm_workspace.export,
}
UPLOADERS = {
    "usgs": usgs_upload.run,
    "nldas": nldas_workspace.upload,
    "noaa": noaa_workspace.upload,
    "usdm": usdm_workspace.upload,
}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["export", "upload"])
    parser.add_argument("--source", default="usgs", choices=sorted(EXPORTERS))
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--bronze", type=Path)
    parser.add_argument(
        "--source-date",
        help="Snapshot date for this workspace (YYYY-MM-DD); NOAA selects the ingest_date",
    )
    parser.add_argument("--url", default="http://127.0.0.1:8000")
    args = parser.parse_args()
    if args.command == "export":
        if args.bronze is None:
            parser.error("export requires --bronze")
        if args.source_date is None:
            parser.error("export requires --source-date YYYY-MM-DD")
        EXPORTERS[args.source](args.bronze, args.output, args.source_date)
    else:
        api_key = os.environ.get("SERVER_API_KEY")
        if not api_key:
            parser.error("upload requires SERVER_API_KEY")
        UPLOADERS[args.source](args.output, args.url, api_key)


if __name__ == "__main__":
    main()
