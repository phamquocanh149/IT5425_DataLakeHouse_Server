"""Serving trigger: rebuild only when a source's inputs change."""

from __future__ import annotations

import os

from climate_platform.serving import trigger


def _touch(path, payload, ns):
    path.write_bytes(payload)
    os.utime(path, ns=(ns, ns))


def test_fingerprint_tracks_size_and_mtime(tmp_path):
    target = tmp_path / "input.parquet"
    _touch(target, b"x", 1_700_000_000_000_000_000)
    first = trigger.fingerprint(target)
    _touch(target, b"xx", 1_700_000_001_000_000_000)
    second = trigger.fingerprint(target)
    assert first != second


def test_maybe_refresh_skips_unchanged_inputs(tmp_path, monkeypatch):
    base = tmp_path / "serving"
    source_input = tmp_path / "input.parquet"
    _touch(source_input, b"x", 1_700_000_000_000_000_000)
    calls: list[dict] = []

    monkeypatch.setattr(
        trigger.refresh,
        "refresh_source",
        lambda *args, **kwargs: calls.append(kwargs) or {"feeds": ["usgs_daily"]},
    )

    first = trigger.maybe_refresh(
        "usgs", fingerprint_paths=[source_input], serving_dir=base, log=lambda *_: None
    )
    second = trigger.maybe_refresh(
        "usgs", fingerprint_paths=[source_input], serving_dir=base, log=lambda *_: None
    )

    assert first["skipped"] is False and len(calls) == 1
    assert second["skipped"] is True and len(calls) == 1

    _touch(source_input, b"y", 1_700_000_002_000_000_000)
    third = trigger.maybe_refresh(
        "usgs", fingerprint_paths=[source_input], serving_dir=base, log=lambda *_: None
    )
    assert third["skipped"] is False and len(calls) == 2


def test_maybe_refresh_force_rebuilds(tmp_path, monkeypatch):
    base = tmp_path / "serving"
    source_input = tmp_path / "input.parquet"
    _touch(source_input, b"x", 1_700_000_000_000_000_000)
    calls: list[dict] = []
    monkeypatch.setattr(
        trigger.refresh,
        "refresh_source",
        lambda *args, **kwargs: calls.append(kwargs) or {"feeds": []},
    )

    trigger.maybe_refresh(
        "usgs", fingerprint_paths=[source_input], serving_dir=base, log=lambda *_: None
    )
    forced = trigger.maybe_refresh(
        "usgs",
        fingerprint_paths=[source_input],
        serving_dir=base,
        force=True,
        log=lambda *_: None,
    )

    assert forced["skipped"] is False and len(calls) == 2


def test_usgs_publish_hook_refreshes_when_run_paths_present(monkeypatch):
    from climate_platform.config import settings
    from climate_platform.datasets.usgs import publish

    monkeypatch.setattr(settings, "SERVING_AUTO_REFRESH", True)
    captured: list[dict] = []
    monkeypatch.setattr(
        trigger,
        "maybe_refresh",
        lambda source, **kwargs: captured.append({"source": source, **kwargs}) or {"feeds": []},
    )

    report = publish._refresh_serving(
        {"gold_run": "g", "silver_run": "s", "weekly_run": "w"}, log=lambda *_: None
    )

    assert report == {"feeds": []}
    assert captured and captured[0]["source"] == "usgs"
    assert captured[0]["gold_run"] == "g"
    assert captured[0]["fingerprint_paths"] == ["g", "s", "w"]
