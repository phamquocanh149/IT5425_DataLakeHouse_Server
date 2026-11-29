"""Export a paused USGS Bronze workspace and upload it through the collector API."""

import argparse
import fcntl
import hashlib
import json
import os
import sqlite3
import time
from contextlib import closing
from pathlib import Path

import httpx

from climate_platform.datasets.usgs.bundle import (
    MANIFEST,
    MAX_PARTS,
    OPTIONAL,
    PART_SIZE,
    REQUIRED,
    load_manifest,
    manifest_source_date,
    part_key,
)


def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def export(source, output, source_date):
    source_date = manifest_source_date({"source_date": source_date})
    with (source / ".pipeline.lock").open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        export_locked(source, output, source_date)


def export_locked(source, output, source_date):
    for name, field, expected in (
        ("workflow_status", "status", "complete"),
        ("quality", "all_jobs_successful", True),
        ("raw_audit", "passed", True),
    ):
        data = json.loads((source / f"reports/{name}.json").read_text())
        if data.get(field) != expected:
            raise ValueError(f"Source report {name} has not passed")
    output.mkdir(parents=True, exist_ok=False)
    checkpoint = output / "checkpoint.sqlite"
    with closing(sqlite3.connect((source / checkpoint.name).as_uri() + "?mode=ro", uri=True)) as db:
        with closing(sqlite3.connect(checkpoint)) as target:
            db.backup(target)
    paths = sorted(
        REQUIRED
        | {name for name in OPTIONAL if (source / name).is_file()}
        | {
            path.relative_to(source).as_posix()
            for folder in ("raw", "normalized")
            for path in (source / folder).rglob("*")
            if path.is_file() and path.name != ".DS_Store"
        }
    )
    inventory = {"version": 1, "source_date": source_date, "files": [], "parts": []}
    buffer = bytearray()

    def flush():
        index = len(inventory["parts"])
        if index >= MAX_PARTS:
            raise ValueError("USGS bundle exceeds maximum part count")
        (output / f"part-{index:04d}.bin").write_bytes(buffer)
        inventory["parts"].append(
            {"size": len(buffer), "sha256": hashlib.sha256(buffer).hexdigest()}
        )
        buffer.clear()

    for name in paths:
        path = checkpoint if name == checkpoint.name else source / name
        if path.is_symlink() or not path.resolve().is_relative_to(
            path.parent if path == checkpoint else source
        ):
            raise ValueError(f"Invalid source file: {name}")
        digest = hashlib.sha256()
        size = 0
        with path.open("rb") as stream:
            while block := stream.read(PART_SIZE - len(buffer)):
                digest.update(block)
                size += len(block)
                buffer.extend(block)
                if len(buffer) == PART_SIZE:
                    flush()
        inventory["files"].append({"path": name, "size": size, "sha256": digest.hexdigest()})
    if buffer:
        flush()
    manifest = output / "manifest.json"
    manifest.write_text(json.dumps(inventory, separators=(",", ":")) + "\n")
    load_manifest(manifest)
    if manifest.stat().st_size > PART_SIZE:
        raise ValueError("USGS manifest exceeds upload budget")


def upload(output, url, api_key):
    manifest = output / "manifest.json"
    data = load_manifest(manifest)
    source_date = manifest_source_date(data)
    bundle_id = sha(manifest)
    pending = [
        (output / f"part-{i:04d}.bin", part_key(bundle_id, i), e["sha256"], e["size"])
        for i, e in enumerate(data["parts"])
    ]
    pending.append((manifest, MANIFEST, bundle_id, manifest.stat().st_size))
    with httpx.Client(headers={"X-API-Key": api_key}, timeout=120) as client:
        for path, key, digest, size in pending:
            if path.stat().st_size != size or sha(path) != digest:
                raise ValueError(f"Invalid local part: {path.name}")
            marker = output / f"{path.name}.uploaded"
            marker_value = f"{url}\n{digest}\n"
            if marker.is_file() and marker.read_text() == marker_value:
                continue
            for attempt in range(4):
                try:
                    with path.open("rb") as stream:
                        response = client.post(
                            url.rstrip("/") + "/upload",
                            data={"source": "usgs", "source_date": source_date, "dataset_key": key},
                            files={"file": (path.name, stream)},
                        )
                except httpx.TransportError:
                    if attempt == 3:
                        raise
                    time.sleep(2**attempt)
                    continue
                retry_after = response.headers.get("Retry-After", "")
                if response.status_code in (429, 503):
                    delay = int(retry_after) if retry_after.isdecimal() else 2**attempt
                    if attempt == 3 or delay > 60:
                        raise RuntimeError(f"Upload paused at {path.name}, retry after {delay}s")
                    time.sleep(delay)
                    continue
                response.raise_for_status()
                payload = response.json()
                if (
                    payload["status"] not in ("VERIFIED", "DUPLICATE")
                    or payload["metadata"]["sha256"] != digest
                ):
                    raise ValueError(f"Upload receipt mismatch: {path.name}")
                marker.write_text(marker_value)
                print(f"Accepted {path.name}", flush=True)
                break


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
        export(args.bronze.resolve(), args.output.resolve(), args.source_date)
    else:
        api_key = os.environ.get("SERVER_API_KEY")
        if not api_key:
            parser.error("upload requires SERVER_API_KEY")
        upload(args.output.resolve(), args.url, api_key)


if __name__ == "__main__":
    main()
