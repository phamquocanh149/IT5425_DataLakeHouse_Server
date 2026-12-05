"""Drought prediction ML package (inference from pre-trained Random Forest checkpoint).

Uses the merged weekly warehouse (NLDAS, USGS, NOAA; USDM ``drought`` optional at inference)
and an existing ``model_checkpoint.joblib`` bundle to predict next-week (t+7d) USDM drought
levels (0, D0..D4 -> 0..5) per grid cell.
"""

from climate_platform.ml import features, pipeline, predict, spec

__all__ = ["features", "pipeline", "predict", "spec"]
