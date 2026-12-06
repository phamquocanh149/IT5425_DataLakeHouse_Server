"""Static serving catalog that mirrors the dashboard's ``config.js`` contract.

``GET /api/catalog`` returns ``{datasets, regions, levels, zones}`` with the same nested shape
as ``App.DATASETS`` / ``App.REGIONS`` / ``App.LEVELS`` so the monitor UI can render datasets,
feeds and features without client-side mapping. This module is the single source of that file
so the backend and the dashboard cannot drift.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from climate_platform.medallion.io import write_json_atomic
from climate_platform.serving.paths import catalog_path

CATALOG_VERSION = "v1"

# Mirrors ``App.DATASETS`` (config.js:38-130). ``datasetId`` is filled on the flattened view.
DATASETS = [
    {
        "id": "usdm",
        "name": "US Drought Monitor",
        "short": "USDM",
        "org": "NDMC / USDA / NOAA",
        "desc": "Bản đồ mức hạn D0–D4, ngày hiệu lực thứ Ba, công bố thứ Năm.",
        "feeds": [
            {
                "id": "usdm_weekly",
                "name": "Bản đồ hạn hằng tuần",
                "cadence": "weekly",
                # Slot is the batch's data timestamp (USDM validity Tuesday, UTC 00:00),
                # not the Thursday publication time; the dashboard rebuilds the expected
                # slot grid from these fields so they must match the serving slot.
                "weekday": 2,
                "atHour": 0,
                "latencyMin": 30,
                "slaMin": 360,
                "durationMin": 20,
                "unitRows": "ô lưới",
                "features": [
                    {
                        "id": "drought",
                        "label": "Mức hạn (0, D0–D4)",
                        "unit": "mức",
                        "kind": "ordinal",
                        "range": [0, 5],
                    },
                    {
                        "id": "d2plus",
                        "label": "Tỷ lệ ô từ D2 trở lên",
                        "unit": "%",
                        "kind": "derived",
                        "range": [0, 100],
                    },
                ],
            }
        ],
    },
    {
        "id": "nldas",
        "name": "NLDAS-2 (Forcing A + Noah)",
        "short": "NLDAS-2",
        "org": "NASA GES DISC",
        "desc": "12 biến khí tượng – thủy văn theo giờ.",
        "feeds": [
            {
                "id": "nldas_hourly",
                "name": "Tệp NLDAS theo giờ",
                # Serving aggregates NLDAS to a weekly product (Tuesday validity, UTC 00:00), so
                # the slot grid must be weekly to match the built slots (see silver/nldas, gold).
                "cadence": "weekly",
                "weekday": 2,
                "atHour": 0,
                "latencyMin": 40,
                "slaMin": 60,
                "durationMin": 8,
                "unitRows": "ô lưới",
                "features": [
                    # Serving aggregates NLDAS to a weekly product and ``apcp`` is a weekly
                    # sum (see silver/nldas), so the range must cover weekly magnitudes, not
                    # the hourly one. A weekly field mean reaches ~385 kg/m2, so 1000 leaves
                    # headroom while still catching a gross/unit error.
                    {"id": "apcp", "label": "Lượng mưa", "unit": "kg/m2", "range": [0, 1000]},
                    {
                        "id": "evp",
                        "label": "Bốc thoát hơi",
                        "unit": "kg/m2",
                        "range": [-0.05, 0.6],
                        "flat": True,
                    },
                    {
                        "id": "pevap",
                        "label": "Bốc hơi tiềm năng",
                        "unit": "kg/m2",
                        "range": [-0.2, 1.2],
                        "flat": True,
                    },
                    {
                        "id": "pevpr",
                        "label": "Bốc hơi tiềm năng (năng lượng)",
                        "unit": "W/m2",
                        "range": [-20, 900],
                        "flat": True,
                    },
                    {
                        "id": "soilm",
                        "label": "Độ ẩm đất 0–10 cm",
                        "unit": "kg/m2",
                        "range": [2, 50],
                        "flat": True,
                    },
                    {"id": "ssrun", "label": "Dòng chảy mặt", "unit": "kg/m2", "range": [0, 3]},
                    {
                        "id": "tsoil",
                        "label": "Nhiệt độ đất",
                        "unit": "K",
                        "range": [240, 320],
                        "flat": True,
                    },
                    {"id": "lai", "label": "Chỉ số diện tích lá", "unit": "–", "range": [0, 7]},
                    {"id": "snod", "label": "Độ sâu tuyết", "unit": "m", "range": [0, 5]},
                    {"id": "snom", "label": "Tuyết tan", "unit": "kg/m2", "range": [0, 50]},
                    {"id": "snowc", "label": "Độ phủ tuyết", "unit": "phần", "range": [0, 1]},
                    {
                        "id": "weasd",
                        "label": "Nước tương đương tuyết",
                        "unit": "kg/m2",
                        "range": [0, 2000],
                    },
                ],
            }
        ],
    },
    {
        "id": "usgs",
        "name": "USGS Streamflow",
        "short": "USGS",
        "org": "USGS NWIS",
        "desc": "Phân vị lưu lượng sông 7/14/28 ngày theo trạm đo.",
        "feeds": [
            {
                "id": "usgs_daily",
                "name": "Lưu lượng ngày theo trạm",
                # Serving aggregates USGS to a weekly product (weekly Tuesday validity,
                # UTC 00:00), so the slot grid must be weekly to match the built slots
                # (see silver/usgs weekly + gold grid_weekly). Declaring it daily makes the
                # dashboard expect 7 slots per real batch and mark 6 of them as missing.
                "cadence": "weekly",
                "weekday": 2,
                "atHour": 0,
                "latencyMin": 45,
                "slaMin": 180,
                "durationMin": 25,
                "unitRows": "trạm",
                "baselineNull": 0.334,
                # USGS is a station network: it normally reports ~70% of the reference grid
                # (and fewer stations per region), so completeness is judged against this
                # baseline instead of a full-grid 1.0.
                "baselineCompleteness": 0.7,
                "features": [
                    {
                        "id": "percFlow7day",
                        "label": "Phân vị lưu lượng 7 ngày",
                        "unit": "phân vị",
                        "range": [0, 100],
                        "flat": True,
                    },
                    {
                        "id": "percFlow14day",
                        "label": "Phân vị lưu lượng 14 ngày",
                        "unit": "phân vị",
                        "range": [0, 100],
                        "flat": True,
                    },
                    {
                        "id": "percFlow28day",
                        "label": "Phân vị lưu lượng 28 ngày",
                        "unit": "phân vị",
                        "range": [0, 100],
                        "flat": True,
                    },
                ],
            }
        ],
    },
    {
        "id": "noaa",
        "name": "NOAA CPC Teleconnections",
        "short": "NOAA",
        "org": "NOAA Climate Prediction Center",
        "desc": "Chỉ số PNA/NAO/AO theo ngày và ENSO theo tuần.",
        "feeds": [
            {
                "id": "noaa_tele",
                "name": "Chỉ số teleconnection ngày",
                "cadence": "daily",
                "atHour": 0,
                "latencyMin": 60,
                "slaMin": 240,
                "durationMin": 2,
                "unitRows": "chỉ số",
                "features": [
                    {"id": "pna", "label": "PNA", "unit": "chỉ số", "range": [-5, 5], "flat": True},
                    {"id": "nao", "label": "NAO", "unit": "chỉ số", "range": [-5, 5], "flat": True},
                    {"id": "ao", "label": "AO", "unit": "chỉ số", "range": [-8, 8], "flat": True},
                ],
            },
            {
                "id": "noaa_enso",
                "name": "ENSO Niño 3.4 tuần",
                "cadence": "weekly",
                "weekday": 2,
                "atHour": 0,
                "latencyMin": 60,
                "slaMin": 720,
                "durationMin": 2,
                "unitRows": "chỉ số",
                "features": [
                    {
                        "id": "enso",
                        "label": "Niño 3.4 (1 tuần)",
                        "unit": "°C",
                        "range": [-3.5, 3.5],
                    },
                    {
                        "id": "enso14",
                        "label": "Niño 3.4 TB 2 tuần",
                        "unit": "°C",
                        "range": [-3.5, 3.5],
                        "derivedFrom": ["enso", 2],
                    },
                    {
                        "id": "enso28",
                        "label": "Niño 3.4 TB 4 tuần",
                        "unit": "°C",
                        "range": [-3.5, 3.5],
                        "derivedFrom": ["enso", 4],
                    },
                    {
                        "id": "enso84",
                        "label": "Niño 3.4 TB 12 tuần",
                        "unit": "°C",
                        "range": [-3.5, 3.5],
                        "derivedFrom": ["enso", 12],
                    },
                ],
            },
        ],
    },
]

# Nine NOAA climate regions (config.js ``App.REGIONS``).
REGIONS = [
    {
        "id": "NE",
        "name": "Đông Bắc",
        "states": [
            "Connecticut",
            "Delaware",
            "Maine",
            "Maryland",
            "Massachusetts",
            "New Hampshire",
            "New Jersey",
            "New York",
            "Pennsylvania",
            "Rhode Island",
            "Vermont",
            "District of Columbia",
        ],
    },
    {
        "id": "ENC",
        "name": "Trung Tây Thượng",
        "states": ["Iowa", "Michigan", "Minnesota", "Wisconsin"],
    },
    {
        "id": "C",
        "name": "Thung lũng Ohio",
        "states": [
            "Illinois",
            "Indiana",
            "Kentucky",
            "Missouri",
            "Ohio",
            "Tennessee",
            "West Virginia",
        ],
    },
    {
        "id": "SE",
        "name": "Đông Nam",
        "states": ["Alabama", "Florida", "Georgia", "North Carolina", "South Carolina", "Virginia"],
    },
    {
        "id": "WNC",
        "name": "Bắc Rockies & Đồng bằng",
        "states": ["Montana", "Nebraska", "North Dakota", "South Dakota", "Wyoming"],
    },
    {
        "id": "S",
        "name": "Nam",
        "states": ["Arkansas", "Kansas", "Louisiana", "Mississippi", "Oklahoma", "Texas"],
    },
    {"id": "SW", "name": "Tây Nam", "states": ["Arizona", "Colorado", "New Mexico", "Utah"]},
    {"id": "NW", "name": "Tây Bắc", "states": ["Idaho", "Oregon", "Washington"]},
    {"id": "W", "name": "Tây", "states": ["California", "Nevada"]},
]

# ``App.LEVELS`` is a plain string list; level value == index.
LEVELS = ["Không hạn", "D0", "D1", "D2", "D3", "D4"]

DIRECTIONS = ["N", "S", "E", "W", "C"]

UNIT_NOTES = {
    "apcp": (
        "weekly sum of the hourly block-sum over 4x4 native pixels (see silver/nldas; "
        "a per-week block-sum, not mm/week)"
    ),
    "evp": "hourly mean; negative values are valid (evaporation direction)",
    "pevap": "hourly mean; negative values are valid",
    "pevpr": "hourly mean; negative values are valid",
}

BASELINE_WINDOW = {
    "start": "2020-01-01",
    "end": "2022-06-30",
    "note": (
        "Dataset shipped 2020-01..2022-06 only. mu/sd are computed from prior slots inside "
        "this window; set the flag when a <=2014 baseline is crawled."
    ),
}


def feeds() -> list[dict]:
    """Flatten ``DATASETS`` into feeds annotated with ``datasetId``."""
    flattened = []
    for dataset in DATASETS:
        for feed in dataset["feeds"]:
            flattened.append({**feed, "datasetId": dataset["id"]})
    return flattened


def feed_by_id(feed_id: str) -> dict | None:
    return next((feed for feed in feeds() if feed["id"] == feed_id), None)


def feature_by_id(feed_id: str, feature_id: str) -> dict | None:
    feed = feed_by_id(feed_id)
    if not feed:
        return None
    return next((feature for feature in feed["features"] if feature["id"] == feature_id), None)


def default_catalog(catalog_version: str = CATALOG_VERSION) -> dict:
    zones = ["all"]
    zones += [f"dir:{direction}" for direction in DIRECTIONS]
    zones += [f"rg:{region['id']}" for region in REGIONS]
    zones += [f"lv:{value}" for value in range(len(LEVELS))]
    return {
        "catalog_version": catalog_version,
        "datasets": DATASETS,
        "regions": REGIONS,
        "levels": LEVELS,
        "zones": zones,
        "directions": DIRECTIONS,
        "units": UNIT_NOTES,
        "baseline_window": BASELINE_WINDOW,
        "grid": {"cells": 3259, "resolution_degrees": 0.5},
    }


def catalog_checksum(catalog: dict) -> str:
    return hashlib.sha256(
        json.dumps(catalog, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def write_catalog(
    root: str | Path | None = None,
    catalog_version: str = CATALOG_VERSION,
    catalog: dict | None = None,
) -> Path:
    payload = dict(catalog or default_catalog(catalog_version))
    payload.setdefault("catalog_version", catalog_version)
    payload["checksum"] = catalog_checksum(
        {key: value for key, value in payload.items() if key != "checksum"}
    )
    target = catalog_path(catalog_version, root=root)
    target.parent.mkdir(parents=True, exist_ok=True)
    write_json_atomic(target, payload)
    return target
