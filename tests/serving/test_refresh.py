"""Versioned per-source serving refresh (``refresh_source``)."""

from __future__ import annotations

import pytest

pytest.importorskip("pandas")
pytest.importorskip("pyarrow")

from climate_platform.serving import parquet_io, paths, publish_version, refresh  # noqa: E402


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


def test_refresh_nldas_reads_weekly_gold(tmp_path):
    import pandas as pd

    gold = tmp_path / "nldas" / "gold"
    for product, columns in (
        ("FORA", {"apcp": [1.0], "pevap": [0.2]}),
        ("NOAH", {"soilm": [12.0], "ssrun": [0.1]}),
    ):
        target = gold / product / "year=2022"
        target.mkdir(parents=True)
        pd.DataFrame({"grid_id": ["AA10"], "week_date": ["2022-05-03"], **columns}).to_parquet(
            target / "data.parquet", index=False
        )
    base = tmp_path / "serving"

    report = refresh.refresh_source("nldas", gold_root=gold, serving_dir=base, log=lambda *_: None)

    assert report["feeds"] == ["nldas_hourly"]
    active = paths.serving_root(base)
    assert (active / "feeds" / "nldas_hourly" / "manifest.json").is_file()


def test_refresh_nldas_carries_level_zones_from_usdm_history(tmp_path):
    import pandas as pd

    gold = tmp_path / "nldas" / "gold"
    for product, columns in (
        ("FORA", {"apcp": [1.0]}),
        ("NOAH", {"soilm": [12.0]}),
    ):
        target = gold / product / "year=2022"
        target.mkdir(parents=True)
        pd.DataFrame({"grid_id": ["AA10"], "week_date": ["2022-05-03"], **columns}).to_parquet(
            target / "data.parquet", index=False
        )
    base = tmp_path / "serving"
    history = base / "usdm" / "history" / "year=2022"
    history.mkdir(parents=True)
    pd.DataFrame(
        {"week_date": ["2022-05-03"], "cell_id": ["AA10"], "level": [3], "order": [0]}
    ).to_parquet(history / "data.parquet", index=False)

    refresh.refresh_source(
        "nldas", gold_root=gold, serving_dir=base, versioned=False, log=lambda *_: None
    )

    zones = parquet_io.read_rows_glob(base / "feeds" / "nldas_hourly" / "zones")
    ids = {row["zone_id"] for row in zones}
    assert "lv:3" in ids
    soilm = next(row for row in zones if row["zone_id"] == "lv:3" and row["feature_id"] == "soilm")
    assert soilm["value"] == pytest.approx(12.0)


def test_refresh_usdm_rebuilds_history_from_gold_products(tmp_path):
    base = tmp_path / "serving"
    # 1) First build stages a partial history (one week) from a combined CSV.
    first_csv = tmp_path / "usdmfinal.csv"
    first_csv.write_text("time,grid,lon,lat,drought\n20200107,AA10,-120,45,D1\n", encoding="utf-8")
    refresh.refresh_source(
        "usdm", usdmfinal=first_csv, serving_dir=base, build_id="u1", log=lambda *_: None
    )

    # 2) A later versioned build is seeded with that history; the Gold products now carry a
    #    newer week. The seeded history must be replaced, not silently kept.
    products = tmp_path / "products" / "gold" / "source=usdm"
    for week, stamp, level in (
        ("2020-01-07", "20200107", "D1"),
        ("2020-01-14", "20200114", "D2"),
    ):
        build = products / f"week_date={week}" / "build=abc"
        build.mkdir(parents=True)
        (build / "part.csv").write_text(
            f"time,grid,lon,lat,drought\n{stamp},AA10,-120,45,{level}\n", encoding="utf-8"
        )
    refresh.refresh_source(
        "usdm", usdmfinal=products, serving_dir=base, build_id="u2", log=lambda *_: None
    )

    active = paths.serving_root(base)
    rows = parquet_io.read_rows_glob(active / "usdm" / "history")
    weeks = sorted({row["week_date"] for row in rows})
    assert weeks == ["2020-01-07", "2020-01-14"]


def test_refresh_usdm_keeps_seeded_history_for_grid_reference_only(tmp_path):
    base = tmp_path / "serving"
    csv = tmp_path / "usdmfinal.csv"
    csv.write_text("time,grid,lon,lat,drought\n20200107,AA10,-120,45,D1\n", encoding="utf-8")
    refresh.refresh_source(
        "usdm", usdmfinal=csv, serving_dir=base, build_id="u1", log=lambda *_: None
    )

    # A grid reference (grid,lon,lat only) must not wipe the seeded history.
    grid_ref = tmp_path / "grid_ref.csv"
    grid_ref.write_text("grid,lon,lat\nAA10,-120,45\n", encoding="utf-8")
    refresh.refresh_source(
        "usdm", usdmfinal=grid_ref, serving_dir=base, build_id="u2", log=lambda *_: None
    )

    active = paths.serving_root(base)
    rows = parquet_io.read_rows_glob(active / "usdm" / "history")
    assert sorted({row["week_date"] for row in rows}) == ["2020-01-07"]


def test_refresh_versioned_nldas_seeds_usdm_levels(tmp_path):
    import pandas as pd

    # 1) Build USDM serving first so the active version stages ``usdm/history``.
    usdm_csv = tmp_path / "usdmfinal.csv"
    usdm_csv.write_text("time,grid,lon,lat,drought\n20220503,AA10,-120,45,D2\n", encoding="utf-8")
    base = tmp_path / "serving"
    refresh.refresh_source(
        "usdm", usdmfinal=usdm_csv, serving_dir=base, build_id="u1", log=lambda *_: None
    )

    # 2) A versioned NLDAS build (seed=True) inherits that history and groups cells into lv:3.
    gold = tmp_path / "nldas" / "gold"
    target = gold / "NOAH" / "year=2022"
    target.mkdir(parents=True)
    pd.DataFrame({"grid_id": ["AA10"], "week_date": ["2022-05-03"], "soilm": [12.0]}).to_parquet(
        target / "data.parquet", index=False
    )
    refresh.refresh_source(
        "nldas", gold_root=gold, serving_dir=base, build_id="n2", log=lambda *_: None
    )

    active = paths.serving_root(base)
    zones = parquet_io.read_rows_glob(active / "feeds" / "nldas_hourly" / "zones")
    assert "lv:3" in {row["zone_id"] for row in zones}
