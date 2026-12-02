"""Readers resolving ``current`` never observe a mixed snapshot during an atomic swap."""

from __future__ import annotations

import json
import threading
import time

from climate_platform.serving import paths, publish_version


def _writer(version):
    def build(version_dir):
        feed = version_dir / "feeds" / "x"
        feed.mkdir(parents=True, exist_ok=True)
        (feed / "manifest.json").write_text(json.dumps({"v": version}), encoding="utf-8")
        (feed / "payload.txt").write_text(str(version), encoding="utf-8")
        return version

    return build


def test_reads_never_see_mixed_versions(tmp_path):
    base = tmp_path / "serving"
    publish_version.build_version(base, _writer(1), build_id="v1", keep=10, log=lambda *_: None)

    errors: list[object] = []
    stop = threading.Event()

    def reader():
        while not stop.is_set():
            root = paths.serving_root(base)
            try:
                manifest = json.loads((root / "feeds" / "x" / "manifest.json").read_text())
                payload = (root / "feeds" / "x" / "payload.txt").read_text()
            except OSError as exc:  # a mixed/missing tree would surface here
                errors.append((type(exc).__name__, str(exc), str(root)))
                return
            if str(manifest["v"]) != payload:
                errors.append((manifest, payload))
                return

    threads = [threading.Thread(target=reader) for _ in range(4)]
    for thread in threads:
        thread.start()
    try:
        for version in range(2, 8):
            publish_version.build_version(
                base, _writer(version), build_id=f"v{version}", keep=10, log=lambda *_: None
            )
            time.sleep(0.01)
    finally:
        stop.set()
        for thread in threads:
            thread.join()

    assert errors == []
    assert publish_version.current_target(base).name == "v7"
