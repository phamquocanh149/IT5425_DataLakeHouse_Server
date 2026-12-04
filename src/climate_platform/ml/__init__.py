"""Drought prediction ML package (Random Forest 1-week-ahead USDM classifier).

Uses all four merged Gold datasets from the weekly warehouse (NLDAS, USGS, NOAA, USDM) to
predict next-week (t+1) USDM drought levels (0, D0..D4 -> 0..5) per grid cell.
"""

from climate_platform.ml import features, pipeline, predict, publish, spec, train

__all__ = ["features", "pipeline", "predict", "publish", "spec", "train"]
