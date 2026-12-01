"""Derived Gold -> warehouse layer.

The package merges the four dataset Gold products into one weekly grid table. It is not a
medallion source and deliberately does not register in ``default_registry``.
"""

from climate_platform.datamart.spec import OUTPUT_COLUMNS

__all__ = ["OUTPUT_COLUMNS"]
