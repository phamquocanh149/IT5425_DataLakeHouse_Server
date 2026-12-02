"""Derive registry batch-lookup columns from the upload identity.

The registry ``observations`` table carries ``product``/``observation_time``/``slot`` columns
for ``(source, product, time)`` lookups (BUCKET_DESIGN.MD section 10.4). The HTTP upload
contract is unchanged: the Server derives them from ``source`` + ``filename`` + ``source_date``
instead of adding multipart fields, so the Client keeps sending the same four fields.
"""

from __future__ import annotations

import datetime
import re

_NLDAS_RE = re.compile(r"nldas_(fora|noah)0125_h\.a(\d{8})\.(\d{4})", re.IGNORECASE)


def _ms(stamp: datetime.datetime) -> int:
    return int(stamp.timestamp() * 1000)


def derive_batch_fields(source, source_date, filename) -> dict:
    """Return ``product``/``observation_time``/``slot`` for one upload (best effort)."""
    source = (source or "").lower()
    product = None
    observation_time = None
    slot = None

    if source == "nldas":
        match = _NLDAS_RE.search(filename or "")
        if match:
            product = match.group(1).lower()
            try:
                stamp = datetime.datetime.strptime(
                    match.group(2) + match.group(3), "%Y%m%d%H%M"
                ).replace(tzinfo=datetime.timezone.utc)
            except ValueError:
                stamp = None
            if stamp is not None:
                observation_time = _ms(stamp)
                slot = observation_time

    if slot is None and source_date:
        try:
            stamp = datetime.datetime.strptime(str(source_date), "%Y-%m-%d").replace(
                tzinfo=datetime.timezone.utc
            )
        except ValueError:
            stamp = None
        if stamp is not None:
            observation_time = _ms(stamp)
            slot = observation_time

    return {"product": product, "observation_time": observation_time, "slot": slot}
