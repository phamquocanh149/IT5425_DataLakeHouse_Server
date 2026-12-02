"""ORM entities for monitoring dashboard operational state (``metadata/monitor.sqlite3``).

Alerts are mutable runtime state, deliberately separate from the read-mostly serving bucket
(see BUCKET_DESIGN.MD principle 7). The dashboard ``/api/alerts`` contract owns this table.
"""

from __future__ import annotations

from sqlalchemy import CheckConstraint, Index, Integer, Text
from sqlalchemy.orm import Mapped, mapped_column

from climate_platform.entity.base import MonitorBase


class Alert(MonitorBase):
    __tablename__ = "alerts"

    alert_id: Mapped[str] = mapped_column(Text, primary_key=True)
    rule_id: Mapped[str] = mapped_column(Text, nullable=False)
    feed_id: Mapped[str] = mapped_column(Text, nullable=False)
    severity: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    slot: Mapped[int | None] = mapped_column(Integer, nullable=True)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[str] = mapped_column(Text, nullable=False)
    meta_json: Mapped[str | None] = mapped_column(Text, nullable=True)

    __table_args__ = (
        CheckConstraint("status IN ('open','ack','resolved')", name="alerts_status_valid"),
        Index("alert_feed_slot", "feed_id", "slot"),
        Index("alert_status", "status"),
    )
