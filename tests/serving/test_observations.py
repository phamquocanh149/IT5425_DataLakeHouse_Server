import pytest

pytest.importorskip("pandas")

from climate_platform.serving.observations import (  # noqa: E402
    GLOBAL_CELL,
    nldas_weekly_observations,
    noaa_enso_observations,
    noaa_tele_observations,
    usdm_observations,
    usgs_observations,
)


def test_slots_are_epoch_milliseconds_not_seconds():
    # Regression: with pandas >= 2 a parsed date series can resolve to us/ms, so dividing
    # ``astype("int64")`` by 1e6 yielded seconds and pushed every slot to ~1970.
    usdm = usdm_observations([{"week_date": "2022-05-03", "cell_id": "C0", "level": 3}])
    assert int(usdm["slot"].iloc[0]) == 1651536000000  # 2022-05-03 00:00 UTC in ms
    tele = noaa_tele_observations([{"date": "2022-05-02", "ao": 1.0, "nao": 0.0, "pna": 0.5}])
    assert int(tele["slot"].iloc[0]) == 1651449600000  # 2022-05-02 00:00 UTC in ms


def test_usdm_observations_drought_and_d2plus():
    frame = usdm_observations(
        [
            {"week_date": "2022-05-03", "cell_id": "C0", "level": 3},
            {"week_date": "2022-05-03", "cell_id": "C1", "level": 0},
        ]
    )
    by_feature = frame.groupby("feature_id")["value"].apply(list).to_dict()
    assert sorted(by_feature["drought"]) == [0.0, 3.0]
    assert sorted(by_feature["d2plus"]) == [0.0, 100.0]


def test_usgs_observations_map_percentile_columns():
    frame = usgs_observations(
        [{"grid_id": "C0", "week_date": "2022-05-03", "p7": 10, "p14": 20, "p28": 30}]
    )
    assert set(frame["feature_id"]) == {"percFlow7day", "percFlow14day", "percFlow28day"}
    assert set(frame["cell_id"]) == {"C0"}


def test_noaa_tele_uses_global_cell():
    frame = noaa_tele_observations([{"date": "2022-05-02", "ao": 1.0, "nao": 0.0, "pna": -0.5}])
    assert set(frame["feature_id"]) == {"ao", "nao", "pna"}
    assert set(frame["cell_id"]) == {GLOBAL_CELL}


def test_noaa_enso_features():
    frame = noaa_enso_observations(
        [
            {
                "week_date": "2022-05-03",
                "enso": 0.5,
                "enso14": 0.4,
                "enso28": 0.3,
                "enso84": 0.2,
            }
        ]
    )
    assert set(frame["feature_id"]) == {"enso", "enso14", "enso28", "enso84"}
    assert set(frame["cell_id"]) == {GLOBAL_CELL}


def test_nldas_weekly_observations_joins_fora_and_noah(tmp_path):
    import pandas as pd

    gold = tmp_path / "gold"
    (gold / "FORA" / "year=2020").mkdir(parents=True)
    (gold / "NOAH" / "year=2020").mkdir(parents=True)
    key = {"grid_id": ["C0", "C1"], "week_date": ["2020-01-14", "2020-01-14"]}
    pd.DataFrame({**key, "apcp": [1.0, 2.0], "pevap": [0.1, 0.2]}).to_parquet(
        gold / "FORA" / "year=2020" / "data.parquet", index=False
    )
    pd.DataFrame({**key, "soilm": [10.0, 20.0], "tsoil": [280.0, 285.0]}).to_parquet(
        gold / "NOAH" / "year=2020" / "data.parquet", index=False
    )

    frame = nldas_weekly_observations(gold)

    assert set(frame["cell_id"]) == {"C0", "C1"}
    assert {"apcp", "pevap", "soilm", "tsoil"} <= set(frame["feature_id"])
    assert int(frame["slot"].iloc[0]) == 1578960000000  # 2020-01-14 00:00 UTC in ms
