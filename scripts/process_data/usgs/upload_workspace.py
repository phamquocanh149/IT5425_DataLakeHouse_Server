"""CLI: export a paused USGS Bronze workspace to a bundle, then upload it via the API."""

import argparse
import os
from pathlib import Path

from climate_platform.datasets.usgs import upload, workspace


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["export", "upload"])
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--bronze", type=Path)
    parser.add_argument(
        "--source-date",
        help="Snapshot date for this USGS Bronze workspace (YYYY-MM-DD)",
    )
    parser.add_argument("--url", default="http://127.0.0.1:8000")
    args = parser.parse_args()
    if args.command == "export":
        if args.bronze is None:
            parser.error("export requires --bronze")
        if args.source_date is None:
            parser.error("export requires --source-date YYYY-MM-DD")
        workspace.export(args.bronze, args.output, args.source_date)
    else:
        api_key = os.environ.get("SERVER_API_KEY")
        if not api_key:
            parser.error("upload requires SERVER_API_KEY")
        upload.run(args.output, args.url, api_key)


if __name__ == "__main__":
    main()
