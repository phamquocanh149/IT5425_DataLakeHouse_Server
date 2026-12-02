"""Versioned per-source serving refresh (``refresh_source``)."""

from __future__ import annotations

import pytest

pytest.importorskip("pandas")
pytest.importorskip("pyarrow")

from climate_platform.serving import paths, publish_version, refresh  # noqa: E402


def _write_daily(silver_root):
    import pandas as pd

    silver_root.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(
        {
            "date": ["2022-05-02", "2022-05-03"],
            "pna": [1.0, 2.0],
            "nao": [0.1, 0.2],
            "ao": [-1.0, 0.5],
        }
    ).to_parquet(silver_root / "climate_daily.parquet", index=False)


def test_refresh_noaa_versioned_swaps_current(tmp_path):
    silver = tmp_path / "silver"
    _write_daily(silver)
    base = tmp_path / "serving"

    report = refresh.refresh_source(
        "noaa", silver_root=silver, serving_dir=base, log=lambda *_: None
    )

    assert report["feeds"] == ["noaa_tele"]
    active = publish_version.current_target(base)
    assert active is not None
    assert (active / "feeds" / "noaa_tele" / "manifest.json").is_file()
    assert paths.serving_root(base) == active


def test_refresh_in_place_when_versioning_disabled(tmp_path):
    silver = tmp_path / "silver"
    _write_daily(silver)
    base = tmp_path / "serving"

    refresh.refresh_source(
        "noaa", silver_root=silver, serving_dir=base, versioned=False, log=lambda *_: None
    )

    assert publish_version.current_target(base) is None
    assert (base / "feeds" / "noaa_tele" / "manifest.json").is_file()


def test_refresh_incremental_seeds_previous_version(tmp_path):
    silver = tmp_path / "silver"
    _write_daily(silver)
    base = tmp_path / "serving"

    first = refresh.refresh_source(
        "noaa", silver_root=silver, serving_dir=base, build_id="v1", log=lambda *_: None
    )
    assert first["feeds"] == ["noaa_tele"]

    # A second source rebuilds only its feed; the seeding keeps the first feed resolvable.
    weekly = tmp_path / "noaa-gold"
    import pandas as pd

    weekly.mkdir()
    pd.DataFrame(
        {
            "week_date": ["2022-05-03"],
            "enso": [0.5],
            "enso14": [0.5],
            "enso28": [0.5],
            "enso84": [0.5],
        }
    ).to_parquet(weekly / "climate_weekly.parquet", index=False)
    refresh.refresh_source(
        "noaa",
        gold_root=weekly,
        serving_dir=base,
        build_id="v2",
        log=lambda *_: None,
    )

    active = paths.serving_root(base)
    assert (active / "feeds" / "noaa_tele").is_dir()
    assert (active / "feeds" / "noaa_enso").is_dir()
