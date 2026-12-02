import pytest

from climate_platform.s3 import grammar


def test_nldas_hourly_key_is_time_and_product_partitioned():
    key = grammar.bronze_key(
        "nldas",
        "hourly",
        filename="nldas_noah0125_h.a20220502.0900.020_processed.nc",
        product="NOAH",
        date="2022-05-02",
        hour=9,
    )
    assert key == (
        "nldas/hourly/product=noah/date=2022-05-02/hour=09/"
        "nldas_noah0125_h.a20220502.0900.020_processed.nc"
    )


def test_silver_and_serving_hourly_keys_align():
    assert grammar.silver_nldas_hourly_key("fora", "2022-05-02", 9) == (
        "nldas/hourly/product=fora/date=2022-05-02/hour=09/data.parquet"
    )
    assert grammar.serving_nldas_hourly_key("2022-05-02", "09") == (
        "nldas/hourly/date=2022-05-02/hour=09/cells.parquet"
    )


def test_manifest_and_feed_keys():
    assert grammar.manifest_key("usdm", "2022-06-28") == (
        "usdm/_manifests/snapshot=2022-06-28/manifest.json"
    )
    assert grammar.serving_feed_key("nldas_hourly", "slots", 2022) == (
        "feeds/nldas_hourly/slots/year=2022/data.parquet"
    )


@pytest.mark.parametrize(
    "kwargs",
    [
        {"source": "../bad", "dataset": "hourly", "filename": "x.nc"},
        {"source": "nldas", "dataset": "hourly", "filename": "x.nc", "hour": 24},
        {"source": "nldas", "dataset": "hourly", "filename": "x.nc", "date": "2022-13-01"},
        {"source": "nldas", "dataset": "hourly", "filename": "../escape"},
    ],
)
def test_invalid_grammar_rejected(kwargs):
    with pytest.raises(ValueError):
        grammar.bronze_key(**kwargs)


def test_version_key_validates_hash():
    sha = "a" * 64
    assert grammar.version_key("usdm", sha, "USDM.zip") == f"usdm/_versions/{sha}/USDM.zip"
    with pytest.raises(ValueError):
        grammar.version_key("usdm", "not-a-hash", "x")
