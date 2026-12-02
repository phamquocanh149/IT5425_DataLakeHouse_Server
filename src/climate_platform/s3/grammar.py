"""Human-readable, time-partitioned object-key grammar for the v2 bucket layout.

One job: build the keys described in ``.agents/plans/BUCKET_DESIGN.MD`` section 4::

    <bucket>/<source>/<dataset>/<partition...>/<object>

The bucket name is *not* part of a key (it is selected by the ``LayerStore``); a key is the
``<source>/<dataset>/<partition...>/<object>`` suffix. Partitions are Hive-style ``k=v``
segments (``product=noah``, ``date=2022-05-02``, ``hour=09``, ``week_date=2022-06-28``,
``snapshot=2022-06-30``).

The legacy content-addressed ``s3.keys.object_key`` (``dataset=<sha256>``) remains the key
for the ingestion registry uploads; this grammar is the canonical layout for Bronze raw
snapshots, Silver/Gold artifacts and the new ``climate-serving`` layer.
"""

from __future__ import annotations

import datetime
import re

from climate_platform.config import settings

_SEGMENT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_PARTITION_NAME_RE = re.compile(r"[a-z][a-z0-9_]{0,31}")
_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_HOUR_RE = re.compile(r"\d{2}")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")


def _segment(value, field="segment"):
    if not isinstance(value, str) or not _SEGMENT_RE.fullmatch(value):
        raise ValueError(f"Invalid {field}: {value!r}")
    return value


def source_name(source):
    if source not in settings.ALLOWED_SOURCES:
        raise ValueError("Unsupported source")
    return source


def hive(name, value):
    """Return a validated ``name=value`` partition segment."""
    if not _PARTITION_NAME_RE.fullmatch(name):
        raise ValueError(f"Invalid partition name: {name!r}")
    return f"{name}={_segment(str(value), name)}"


def _valid_date(value, field):
    text = str(value)
    if not _DATE_RE.fullmatch(text):
        raise ValueError(f"Invalid {field} partition: {value!r}")
    try:
        datetime.date.fromisoformat(text)
    except ValueError:
        raise ValueError(f"Invalid {field} partition: {value!r}") from None
    return text


def _keys_segment(value):
    """Validate a plain segment or a Hive ``name=value`` partition segment."""
    text = str(value)
    if "=" in text:
        name, _, partition_value = text.partition("=")
        if not _PARTITION_NAME_RE.fullmatch(name):
            raise ValueError(f"Invalid partition name: {name!r}")
        return f"{name}={_segment(partition_value, name)}"
    return _segment(text)


def build_key(*segments, filename):
    """Join validated segments and a filename into an object key."""
    parts = [_keys_segment(item) for item in segments]
    parts.append(_segment(filename, "filename"))
    return "/".join(parts)


def bronze_key(
    source,
    dataset,
    *,
    filename,
    product=None,
    date=None,
    hour=None,
    week_date=None,
    snapshot=None,
    month=None,
    prefix=(),
):
    """Bronze object key: ``<source>/<dataset>/[product=..][date=..][hour=..]/<file>``.

    Partition order is fixed (product, date, hour, week_date, snapshot, month) so a
    ``LIST`` on a prefix answers "the 09h object of that day" in one pass.
    """
    source = source_name(source)
    segments = [source, _segment(dataset, "dataset")]
    if product is not None:
        segments.append(hive("product", product.lower()))
    if date is not None:
        segments.append(hive("date", _valid_date(date, "date")))
    if hour is not None:
        try:
            h = f"{int(hour):02d}"
        except (TypeError, ValueError):
            raise ValueError(f"Invalid hour partition: {hour!r}") from None
        if not _HOUR_RE.fullmatch(h) or not 0 <= int(h) <= 23:
            raise ValueError(f"Invalid hour partition: {hour!r}")
        segments.append(hive("hour", h))
    if week_date is not None:
        segments.append(hive("week_date", _valid_date(week_date, "week_date")))
    if snapshot is not None:
        segments.append(hive("snapshot", _valid_date(snapshot, "snapshot")))
    if month is not None:
        if not re.fullmatch(r"\d{4}-\d{2}", str(month)):
            raise ValueError(f"Invalid month partition: {month!r}")
        segments.append(hive("month", month))
    segments.extend(prefix)
    return build_key(*segments, filename=filename)


def manifest_key(source, snapshot):
    """``<source>/_manifests/snapshot=YYYY-MM-DD/manifest.json``."""
    source = source_name(source)
    return (
        f"{source}/_manifests/{hive('snapshot', _valid_date(snapshot, 'snapshot'))}/manifest.json"
    )


def version_key(source, sha256, *parts):
    """``<source>/_versions/<sha256>/<parts...>`` for retained historical revisions."""
    source = source_name(source)
    if not _SHA256_RE.fullmatch(sha256):
        raise ValueError("Invalid sha256")
    return "/".join([source, "_versions", sha256, *(_segment(str(p)) for p in parts)])


def silver_nldas_hourly_key(product, day, hour):
    """Silver hourly NLDAS: ``nldas/hourly/product=<p>/date=<d>/hour=<HH>/data.parquet``."""
    return bronze_key(
        "nldas",
        "hourly",
        filename="data.parquet",
        product=product,
        date=day,
        hour=hour,
    )


def serving_nldas_hourly_key(day, hour):
    """Serving spatial cells: ``nldas/hourly/date=<d>/hour=<HH>/cells.parquet``."""
    return bronze_key("nldas", "hourly", filename="cells.parquet", date=day, hour=hour)


def serving_feed_key(feed_id, table, year):
    """``feeds/<feed_id>/<table>/year=<YYYY>/data.parquet``."""
    return build_key(
        "feeds",
        _segment(feed_id, "feed_id"),
        _segment(table, "table"),
        hive("year", year),
        filename="data.parquet",
    )


def serving_key(*segments, filename):
    """Generic serving-layer key (``<segments...>/<filename>``)."""
    return build_key("serving", *segments, filename=filename)
