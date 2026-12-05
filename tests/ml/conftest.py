"""Shared synthetic 4-source weekly warehouse builders for drought Random Forest tests."""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

from climate_platform.datamart import spec as datamart_spec
from climate_platform.ml import spec as ml_spec

SAMPLE_GRIDS = [
    ("C6", -122.25, 48.75, "NW", "Washington", False),
    ("D10", -119.25, 37.25, "W", "California", False),
    ("M20", -93.25, 42.25, "ENC", "Iowa", True),
    ("M21", -92.75, 42.25, "ENC", "Iowa", True),
    ("R15", -84.25, 33.75, "SE", "Georgia", False),
    ("Z5", -73.75, 42.75, "NE", "New York", False),
]


def make_synthetic_warehouse_df(
    *,
    num_weeks: int = 18,
    start_tuesday: date = date(2024, 1, 2),
    seed: int = 42,
    inject_nan_usgs: bool = True,
    drop_week_index: int | None = None,
    allowed_levels: tuple[int, ...] = (0, 1, 2, 3, 4),
) -> pd.DataFrame:
    """Create a realistic 4-source warehouse DataFrame matching ``datamart.spec.OUTPUT_COLUMNS``."""
    rng = np.random.default_rng(seed)
    rows = []
    prev_level = {
        grid_id: int(allowed_levels[i % len(allowed_levels)])
        for i, (grid_id, *_) in enumerate(SAMPLE_GRIDS)
    }

    for week_idx in range(num_weeks):
        if drop_week_index is not None and week_idx == drop_week_index:
            continue
        day = start_tuesday + timedelta(days=7 * week_idx)
        time_int = int(day.strftime("%Y%m%d"))
        noaa_vals = {col: float(rng.normal(0.0, 1.0)) for col in datamart_spec.NOAA_OUTPUT_COLUMNS}

        for grid_idx, (grid_id, lon, lat, _region, _state, _corn) in enumerate(SAMPLE_GRIDS):
            base_soilm = float(
                np.clip(300.0 - 45.0 * prev_level[grid_id] + rng.normal(0, 10), 20, 500)
            )
            apcp = float(max(0.0, 25.0 - 4.0 * prev_level[grid_id] + rng.normal(0, 3)))
            row = {
                "time": time_int,
                "grid": grid_id,
                "lon": lon,
                "lat": lat,
                "drought": ml_spec.label_of(prev_level[grid_id]),
            }
            for var in datamart_spec.NLDAS_VARIABLES:
                if var == "soilm":
                    row[var] = base_soilm
                elif var == "apcp":
                    row[var] = apcp
                else:
                    row[var] = float(rng.uniform(0.1, 10.0))

            for col in (*datamart_spec.USGS_DIRECT, *datamart_spec.HUC_COLUMNS):
                if inject_nan_usgs and col == "percFlow7day" and (week_idx + grid_idx) % 5 == 0:
                    row[col] = np.nan
                else:
                    row[col] = float(
                        np.clip(80.0 - 15.0 * prev_level[grid_id] + rng.normal(0, 5), 0, 100)
                    )

            row.update(noaa_vals)
            rows.append(row)

            # Evolve next week's drought smoothly with soil moisture signal.
            step = (
                -1 if base_soilm > 260 else (1 if base_soilm < 140 else int(rng.choice([-1, 0, 1])))
            )
            nxt = int(np.clip(prev_level[grid_id] + step, min(allowed_levels), max(allowed_levels)))
            if nxt not in allowed_levels:
                nxt = min(allowed_levels, key=lambda lv: abs(lv - nxt))
            prev_level[grid_id] = nxt

    frame = pd.DataFrame(rows)
    return frame[list(datamart_spec.OUTPUT_COLUMNS)]


def write_synthetic_warehouse(path: Path, **kwargs) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    df = make_synthetic_warehouse_df(**kwargs)
    df.to_parquet(path, index=False)
    return path


def write_synthetic_grid_reference(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    frame = pd.DataFrame(
        [
            {
                "cell_id": grid_id,
                "lon": lon,
                "lat": lat,
                "region": region,
                "dir": "C",
                "state": state,
                "corn": corn,
            }
            for grid_id, lon, lat, region, state, corn in SAMPLE_GRIDS
        ]
    )
    frame.to_parquet(path, index=False)
    return path


def write_synthetic_checkpoint(
    path: Path,
    *,
    num_weeks: int = 16,
    allowed_levels: tuple[int, ...] = (0, 1, 2, 3, 4),
    sklearn_version: str | None = None,
    seed: int = 42,
) -> Path:
    """Create a tiny test ``model_checkpoint.joblib`` matching the real checkpoint dict schema."""
    import joblib
    import sklearn
    from sklearn.ensemble import RandomForestClassifier
    from sklearn.impute import SimpleImputer
    from sklearn.pipeline import Pipeline

    from climate_platform.ml import features

    df = make_synthetic_warehouse_df(num_weeks=num_weeks, allowed_levels=allowed_levels, seed=seed)
    feat_df = features.build_feature_frame(df, require_drought=True)
    x = feat_df[list(ml_spec.FEATURE_COLUMNS)]
    y = feat_df["drought_level"].to_numpy(dtype=int)

    pipe = Pipeline(
        [
            (
                "imputer",
                SimpleImputer(strategy="median", add_indicator=True, keep_empty_features=True),
            ),
            (
                "classifier",
                RandomForestClassifier(
                    n_estimators=15,
                    max_depth=6,
                    min_samples_leaf=1,
                    random_state=seed,
                    n_jobs=1,
                ),
            ),
        ]
    )
    pipe.fit(x, y)

    checkpoint = {
        "features": list(ml_spec.FEATURE_COLUMNS),
        "labels": list(ml_spec.LEVEL_LABELS),
        "forecast_days": ml_spec.FORECAST_DAYS,
        "train_target_end": feat_df["week_date"].max().strftime("%Y-%m-%d"),
        "history_columns": list(ml_spec.HISTORY_COLUMNS),
        "rolling_weeks": list(ml_spec.ROLLING_WEEKS),
        "sklearn_version": sklearn_version or sklearn.__version__,
        "pipeline": pipe,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    joblib.dump(checkpoint, path, compress=3)
    return path
