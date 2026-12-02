"""Versioned serving builds: atomic swap, fail-closed verify, retention and build state."""

from __future__ import annotations

import json
import os
import time

import pytest

from climate_platform.serving import paths, publish_version


def _writer(name):
    def build(version_dir):
        feed = version_dir / "feeds" / "usgs_daily"
        feed.mkdir(parents=True, exist_ok=True)
        (feed / "manifest.json").write_text(json.dumps({"feed": name}), encoding="utf-8")
        (feed / "slots.parquet").write_bytes(b"x")
        return {"version": name}

    return build


def test_build_version_swaps_current(tmp_path):
    base = tmp_path / "serving"
    result = publish_version.build_version(base, _writer("v1"), build_id="v1", log=lambda *_: None)

    assert result == {"version": "v1"}
    active = publish_version.current_target(base)
    assert active == (paths.versions_root(base) / "v1").resolve()
    assert paths.serving_root(base) == active
    state = publish_version.read_build_state(base)
    assert state["build_id"] == "v1"


def test_failed_build_keeps_previous_current(tmp_path):
    base = tmp_path / "serving"
    publish_version.build_version(base, _writer("v1"), build_id="v1", log=lambda *_: None)
    first = publish_version.current_target(base)

    def boom(_version_dir):
        raise RuntimeError("build failed")

    with pytest.raises(RuntimeError):
        publish_version.build_version(base, boom, build_id="v2", log=lambda *_: None)

    assert publish_version.current_target(base) == first
    assert not (paths.versions_root(base) / "v2").exists()


def test_verify_rejects_temp_leftovers(tmp_path):
    base = tmp_path / "serving"
    publish_version.build_version(base, _writer("v1"), build_id="v1", log=lambda *_: None)
    first = publish_version.current_target(base)

    def dirty(version_dir):
        (version_dir / "feeds").mkdir(parents=True, exist_ok=True)
        (version_dir / "feeds" / "x.tmp").write_bytes(b"partial")

    with pytest.raises(ValueError):
        publish_version.build_version(base, dirty, build_id="v2", log=lambda *_: None)

    assert publish_version.current_target(base) == first
    assert not (paths.versions_root(base) / "v2").exists()


def _age_older_versions(base, current):
    old = time.time() - 3600
    for path in paths.versions_root(base).iterdir():
        if path.is_dir() and path.name != current:
            os.utime(path, (old, old))


def test_prune_keeps_retention_and_active(tmp_path):
    base = tmp_path / "serving"
    for name in ("v1", "v2", "v3", "v4"):
        publish_version.build_version(
            base, _writer(name), build_id=name, keep=2, log=lambda *_: None
        )
        _age_older_versions(base, name)

    remaining = sorted(path.name for path in paths.versions_root(base).iterdir())
    assert remaining == ["v3", "v4"]
    assert publish_version.current_target(base).name == "v4"


def test_fresh_versions_are_not_pruned(tmp_path):
    base = tmp_path / "serving"
    publish_version.build_version(base, _writer("v1"), build_id="v1", keep=1, log=lambda *_: None)
    publish_version.build_version(base, _writer("v2"), build_id="v2", keep=1, log=lambda *_: None)

    # v1 is young, so the age guard keeps it even though retention is 1.
    remaining = sorted(path.name for path in paths.versions_root(base).iterdir())
    assert remaining == ["v1", "v2"]


def test_build_state_merges_sources(tmp_path):
    base = tmp_path / "serving"
    publish_version.update_build_state(base, source="usgs", fingerprint="aaa")
    publish_version.update_build_state(base, source="noaa", fingerprint="bbb")

    state = publish_version.read_build_state(base)
    assert state["sources"] == {"usgs": "aaa", "noaa": "bbb"}
