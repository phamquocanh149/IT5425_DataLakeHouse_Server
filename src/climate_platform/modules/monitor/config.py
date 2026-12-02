"""Monitor API configuration."""

from __future__ import annotations

from dataclasses import dataclass

from climate_platform.config import settings


@dataclass
class MonitorConfig:
    enabled: bool = True

    def __post_init__(self):
        self.enabled = bool(settings.ENABLE_MONITOR)
