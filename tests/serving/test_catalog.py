from climate_platform.medallion.io import read_json
from climate_platform.serving.catalog import default_catalog, write_catalog


def test_default_catalog_mirrors_dashboard_contract():
    catalog = default_catalog("v1")
    feed_ids = {feed["id"] for dataset in catalog["datasets"] for feed in dataset["feeds"]}
    assert feed_ids == {"usdm_weekly", "nldas_hourly", "usgs_daily", "noaa_tele", "noaa_enso"}
    usdm = next(dataset for dataset in catalog["datasets"] if dataset["id"] == "usdm")
    assert "drought" in {feature["id"] for feature in usdm["feeds"][0]["features"]}
    # Each dataset carries the nested ``feeds`` array the dashboard renders (config.js shape).
    assert all(dataset["feeds"] for dataset in catalog["datasets"])
    # Region ids are the dashboard's canonical NOAA codes, not placeholders.
    assert {region["id"] for region in catalog["regions"]} == {
        "NE",
        "ENC",
        "C",
        "SE",
        "WNC",
        "S",
        "SW",
        "NW",
        "W",
    }
    assert "all" in catalog["zones"]
    assert any(zone.startswith("dir:") for zone in catalog["zones"])
    assert any(zone.startswith("rg:") for zone in catalog["zones"])
    assert any(zone.startswith("lv:") for zone in catalog["zones"])


def test_write_catalog_is_stable_and_checksummed(tmp_path):
    path = write_catalog(tmp_path, "v1")
    payload = read_json(path)
    assert payload["catalog_version"] == "v1"
    assert len(payload["checksum"]) == 64
    # Re-writing produces an identical checksum (deterministic body).
    again = read_json(write_catalog(tmp_path, "v1"))
    assert again["checksum"] == payload["checksum"]
