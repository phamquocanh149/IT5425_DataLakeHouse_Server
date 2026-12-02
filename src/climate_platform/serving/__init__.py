"""``climate-serving`` — precomputed, read-optimised tables for the monitoring dashboard.

The serving layer answers ``/api/*`` with small Parquet/JSON reads and never opens a raw
``.nc`` file at request time. Builders here are offline/worker-side; they import the
scientific stack (pandas/pyarrow) lazily so the lean API runtime can still import this
package and serve the JSON catalog.
"""

from climate_platform.serving.catalog import default_catalog, write_catalog
from climate_platform.serving.grid import build_grid_reference
from climate_platform.serving.paths import serving_root

__all__ = ["default_catalog", "write_catalog", "build_grid_reference", "serving_root"]
