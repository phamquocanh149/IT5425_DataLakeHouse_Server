"""Serving grid tables: the canonical cell reference and the USDM adjacency.

``reference.parquet`` annotates every 0.5-degree cell with ``region``, ``dir``, ``state`` and
``corn`` so the spatial endpoint can aggregate without a GIS join.

Region/state/corn come from the dashboard's canonical US-states GeoJSON when supplied to
:func:`build_grid_reference` (``--states-geojson``; needs ``shapely``). Without it, region is a
coarse nearest-centroid placeholder and ``state`` stays ``None`` — documented so the caller
knows the grid is not yet canonical. ``dir`` always follows ``App.dirOf`` exactly.
"""

from __future__ import annotations

from pathlib import Path

from climate_platform.serving.parquet_io import _require_pandas, write_frame

# Nine NOAA climate regions as the dashboard defines them (config.js ``App.REGIONS``).
REGION_STATES = {
    "NE": {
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
    },
    "ENC": {"Iowa", "Michigan", "Minnesota", "Wisconsin"},
    "C": {"Illinois", "Indiana", "Kentucky", "Missouri", "Ohio", "Tennessee", "West Virginia"},
    "SE": {"Alabama", "Florida", "Georgia", "North Carolina", "South Carolina", "Virginia"},
    "WNC": {"Montana", "Nebraska", "North Dakota", "South Dakota", "Wyoming"},
    "S": {"Arkansas", "Kansas", "Louisiana", "Mississippi", "Oklahoma", "Texas"},
    "SW": {"Arizona", "Colorado", "New Mexico", "Utah"},
    "NW": {"Idaho", "Oregon", "Washington"},
    "W": {"California", "Nevada"},
}

# Corn-belt states (dashboard ``corn`` flag), full names as in the GeoJSON.
CORN_STATES = frozenset(
    {
        "Iowa",
        "Illinois",
        "Nebraska",
        "Minnesota",
        "Indiana",
        "South Dakota",
        "Kansas",
        "Ohio",
        "Wisconsin",
        "Missouri",
        "North Dakota",
        "Michigan",
    }
)

_STATE_TO_REGION = {state: region for region, states in REGION_STATES.items() for state in states}

# Approximate centroids used only when no ``states_geojson``/``region_of`` is supplied.
_REGION_CENTROIDS = {
    "NE": (-72.0, 44.0),
    "ENC": (-93.0, 44.0),
    "C": (-85.0, 39.0),
    "SE": (-82.0, 33.0),
    "WNC": (-104.0, 45.0),
    "S": (-96.0, 32.0),
    "SW": (-110.0, 36.0),
    "NW": (-119.0, 45.0),
    "W": (-119.0, 37.0),
}


def direction_of(lon: float, lat: float) -> str:
    """``App.dirOf``: West of -104, East of -88, else North/South/Centre by latitude."""
    if lon < -104:
        return "W"
    if lon > -88:
        return "E"
    if lat >= 42.5:
        return "N"
    if lat < 36.5:
        return "S"
    return "C"


def nearest_region(lon: float, lat: float) -> str:
    """Nearest-centroid region id (placeholder for the dashboard's state polygons)."""
    best, best_distance = "W", None
    for region, (rlon, rlat) in _REGION_CENTROIDS.items():
        distance = (lon - rlon) ** 2 + (lat - rlat) ** 2
        if best_distance is None or distance < best_distance:
            best, best_distance = region, distance
    return best


def region_of_state(state) -> str | None:
    return _STATE_TO_REGION.get(state) if state else None


def load_state_locator(states_geojson):
    """Return ``state_of(lon, lat)`` from a US-states GeoJSON FeatureCollection.

    Uses ``shapely`` (GIS extra). Raises ``RuntimeError`` with an actionable message when the
    optional dependency is missing so the caller can fall back to the placeholder grid.
    """
    import json

    try:
        from shapely.geometry import Point, shape
    except ImportError as exc:  # pragma: no cover - depends on optional GIS install
        raise RuntimeError(
            "State assignment needs shapely (install requirements-gis.txt) or omit --states-geojson"
        ) from exc

    payload = json.loads(Path(states_geojson).read_text(encoding="utf-8"))
    features = [
        (feature["properties"]["name"], shape(feature["geometry"]))
        for feature in payload.get("features", [])
    ]

    def state_of(lon: float, lat: float):
        point = Point(lon, lat)
        for name, geometry in features:
            if geometry.contains(point):
                return name
        return None

    return state_of


def annotate_grid(grid, *, region_of=None, state_of=None, corn_of=None):
    """Return a copy of ``grid`` with region/dir/state/corn columns added."""
    _require_pandas()
    frame = grid.copy()
    if not {"grid_id", "lon", "lat"} <= set(frame.columns):
        raise ValueError("Reference grid requires grid_id, lon, lat columns")
    region_fn = region_of or (lambda lon, lat: nearest_region(lon, lat))
    state_fn = state_of or (lambda lon, lat: None)
    frame["cell_id"] = frame["grid_id"].astype(str)
    frame["region"] = [
        region_fn(float(lo), float(la)) for lo, la in zip(frame["lon"], frame["lat"])
    ]
    frame["dir"] = [
        direction_of(float(lo), float(la)) for lo, la in zip(frame["lon"], frame["lat"])
    ]
    frame["state"] = [state_fn(float(lo), float(la)) for lo, la in zip(frame["lon"], frame["lat"])]
    if corn_of is not None:
        frame["corn"] = [bool(corn_of(state)) for state in frame["state"]]
    else:
        frame["corn"] = frame["state"].isin(CORN_STATES)
    columns = ["cell_id", "lon", "lat", "region", "dir", "state", "corn"]
    return frame[columns].sort_values("cell_id").reset_index(drop=True)


def build_grid_reference(
    grid_parquet: str | Path,
    output_path: str | Path,
    *,
    states_geojson=None,
    region_of=None,
    state_of=None,
    corn_of=None,
) -> Path:
    """Read ``grid_reference.parquet`` (grid_id/lon/lat) and write the annotated serving grid."""
    pd = _require_pandas()
    grid = pd.read_parquet(grid_parquet)
    if states_geojson is not None:
        state_of = state_of or load_state_locator(states_geojson)
        region_of = region_of or (lambda lon, lat: region_of_state(state_of(lon, lat)))
        corn_of = corn_of or (lambda state: state in CORN_STATES)
    frame = annotate_grid(grid, region_of=region_of, state_of=state_of, corn_of=corn_of)
    return write_frame(frame, output_path)


def build_adjacency(
    adjacency_source: str | Path | None,
    output_path: str | Path,
    *,
    grid_ids=None,
) -> Path:
    """Convert a USDM ``A.csv`` adjacency matrix into long ``(cell_id, neighbor_id)`` edges.

    A missing source yields an empty table so downstream joins still work.
    """
    pd = _require_pandas()
    if adjacency_source is None or not Path(adjacency_source).exists():
        return write_frame(
            pd.DataFrame(
                {"cell_id": pd.Series(dtype="string"), "neighbor_id": pd.Series(dtype="string")}
            ),
            output_path,
        )
    matrix = pd.read_csv(adjacency_source, header=None)
    ids = None
    if grid_ids is not None and len(grid_ids) in (matrix.shape[0], matrix.shape[0] - 1):
        ids = [str(item) for item in grid_ids]
    elif matrix.shape[1] == matrix.shape[0] + 1:
        ids = matrix.iloc[:, 0].astype(str).tolist()
        matrix = matrix.iloc[:, 1:]
    if ids is None:
        ids = [str(index) for index in range(matrix.shape[0])]
    values = matrix.to_numpy()
    rows = []
    for row_index in range(values.shape[0]):
        for col_index in range(values.shape[1]):
            if row_index == col_index:
                continue
            if values[row_index, col_index]:
                rows.append((ids[row_index], ids[col_index]))
    frame = pd.DataFrame(rows, columns=["cell_id", "neighbor_id"])
    return write_frame(frame, output_path)
