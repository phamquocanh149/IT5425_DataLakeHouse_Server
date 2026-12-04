"""NLDAS dataset constants (no IO, no third-party imports).

One job: the products, profile, per-variable source/unit mapping and provenance rule notes
shared by the Silver and Gold layers, so planning can read them without importing
xarray/netCDF4.
"""

from __future__ import annotations

PRODUCTS = ("FORA", "NOAH")
PROFILE = "legacy"

TIME_RULE = "Timestamp convention: [Tuesday-7d 00:00, Tuesday 00:00); no hour shift."
SPATIAL_RULE = (
    "APCP sum; others nested mean latitude then longitude; mask if missing fraction > 0.7."
)
TEMPORAL_RULE = "APCP sum; others sum / 168; any invalid hour gives null for that variable."
LAND_FRACTION_POLICY = "Threshold 70% land (also 11 of 16); missing fraction > 0.7 is rejected."

VARIABLES = {
    "FORA": {"apcp": ("Rainf", "kg m-2"), "pevap": ("PotEvap", "kg m-2")},
    "NOAH": {
        "evp": ("Evap", "kg m-2"),
        "pevpr": ("PotEvap", "W m-2"),
        "soilm": ("SoilM_0_10cm", "kg m-2"),
        "ssrun": ("Qs", "kg m-2"),
        "tsoil": ("SoilT_0_10cm", "K"),
        "lai": ("LAI", "unitless"),
        "snod": ("SnowDepth", "m"),
        "snom": ("Qsm", "kg m-2"),
        "snowc": ("SnowFrac", "fraction"),
        "weasd": ("SWE", "kg m-2"),
    },
}
