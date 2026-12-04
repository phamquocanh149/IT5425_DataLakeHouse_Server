"""USDM Gold consolidation: usdmfinal.csv, A.csv, validation.txt, input_manifest.csv."""

from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

from climate_platform.datasets.usdm.gold_export import build_usdm_gold

GRID = [("A", 0.0, 0.0), ("B", 0.5, 0.0), ("C", 0.0, 0.5), ("D", 0.5, 0.5), ("E", 2.0, 0.0)]


def _write_week(root: Path, day: str, build: str = "abc") -> None:
    directory = root / "gold" / "source=usdm" / f"week_date={day}" / f"build={build}"
    directory.mkdir(parents=True)
    frame = pd.DataFrame(
        {
            "time": [day.replace("-", "")] * len(GRID),
            "grid": [cell for cell, _, _ in GRID],
            "lon": [lon for _, lon, _ in GRID],
            "lat": [lat for _, _, lat in GRID],
            "drought": ["0", "D0", "D1", "D2", "D3"],
        }
    )
    frame.to_csv(directory / "deadbeef.csv", index=False)


def test_build_usdm_gold_writes_reference_artifacts(tmp_path):
    _write_week(tmp_path, "2020-01-07")
    report = build_usdm_gold(tmp_path, weeks={"2020-01-07": "bronze/USDM_20200107.shp"})

    assert report["weeks"] == 1
    assert report["grid_cells"] == len(GRID)

    output = tmp_path / "gold" / "data"
    text = (output / "usdmfinal.csv").read_text(encoding="utf-8")
    assert text.splitlines()[0] == '"time","grid","lon","lat","drought"'
    assert len(text.splitlines()) == len(GRID) + 1

    matrix = pd.read_csv(output / "A.csv", index_col=0)
    assert list(matrix.index) == ["A", "B", "C", "D", "E"]
    assert matrix.loc["A", "B"] == 1
    assert matrix.loc["A", "C"] == 1
    assert matrix.loc["A", "D"] == 1
    assert matrix.loc["A", "E"] == 0
    assert matrix.loc["A", "A"] == 0

    assert "Weeks: 1" in (output / "validation.txt").read_text(encoding="utf-8")
    manifest = (output / "input_manifest.csv").read_text(encoding="utf-8")
    assert '"20200107","bronze/USDM_20200107.shp"' in manifest


def test_build_usdm_gold_requires_products(tmp_path):
    with pytest.raises(FileNotFoundError):
        build_usdm_gold(tmp_path)
