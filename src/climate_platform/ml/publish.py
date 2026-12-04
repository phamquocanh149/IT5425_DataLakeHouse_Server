"""Publish and download versioned drought Random Forest model bundles on MinIO/S3.

Mirrors ``datamart/publish.py``: uploads ``model.joblib``, ``metrics.json``, and
``model_card.json`` under ``models/drought_rf/version=<model_id>/`` first, and flips
``models/drought_rf/current.json`` last via :class:`~climate_platform.s3.layers.LayerStore`
so every artifact is checksum-verified (SHA-256) before the pointer moves.
"""

from __future__ import annotations

from pathlib import Path

from climate_platform.medallion.io import read_json, write_json_atomic
from climate_platform.ml import spec

_CONTENT_TYPES = {
    ".joblib": "application/octet-stream",
    ".json": "application/json",
}


def model_prefix(model_name: str = spec.MODEL_NAME) -> str:
    return f"{spec.MODELS_S3_ROOT}/{model_name}"


def pointer_key(model_name: str = spec.MODEL_NAME) -> str:
    return f"{model_prefix(model_name)}/current.json"


def _content_type(path: Path) -> str:
    return _CONTENT_TYPES.get(path.suffix.lower(), "application/octet-stream")


def _publish(store, path: Path, key: str) -> dict:
    result = store.publish(path, key, content_type=_content_type(path))
    return {
        "key": result["key"],
        "sha256": result["sha256"],
        "size_bytes": result["size_bytes"],
        "uploaded": result["uploaded"],
    }


def publish_model(model_dir: str | Path, store, *, model_name: str = spec.MODEL_NAME, log=print):
    """Upload the model artifact, metrics, and card first, then flip ``current.json`` last."""
    model_dir = Path(model_dir)
    card_path = model_dir / spec.MODEL_CARD_FILENAME
    model_path = model_dir / spec.MODEL_FILENAME
    metrics_path = model_dir / spec.METRICS_FILENAME

    for required in (model_path, metrics_path, card_path):
        if not required.is_file():
            raise FileNotFoundError(f"Missing model bundle file: {required}")

    card = read_json(card_path)
    model_id = str(card.get("model_id") or "")
    if not model_id:
        raise ValueError(f"model_card.json is missing model_id: {card_path}")

    prefix = f"{model_prefix(model_name)}/version={model_id}"
    published = {
        spec.MODEL_FILENAME: _publish(store, model_path, f"{prefix}/{spec.MODEL_FILENAME}"),
        spec.METRICS_FILENAME: _publish(store, metrics_path, f"{prefix}/{spec.METRICS_FILENAME}"),
        spec.MODEL_CARD_FILENAME: _publish(
            store, card_path, f"{prefix}/{spec.MODEL_CARD_FILENAME}"
        ),
    }
    log(f"[ml-publish] uploaded {len(published)} objects under {prefix}")

    pointer = {
        "model_name": model_name,
        "model_id": model_id,
        "horizon_weeks": card.get("horizon_weeks", spec.HORIZON_WEEKS),
        "required_sources": card.get("required_sources", list(spec.REQUIRED_SOURCES)),
        "trained_at": card.get("trained_at"),
        "warehouse_fingerprint": card.get("warehouse_fingerprint"),
        "metrics_summary": card.get("metrics_summary"),
        "feature_importance_by_source": card.get("feature_importance_by_source"),
        "files": published,
    }
    pointer_path = model_dir / f"{model_name}.current.json"
    write_json_atomic(pointer_path, pointer)
    pointer_entry = _publish(store, pointer_path, pointer_key(model_name))
    return {
        "prefix": prefix,
        "model_id": model_id,
        "pointer": pointer_entry["key"],
        "objects": published,
    }


def download_current_model(
    store,
    destination_dir: str | Path,
    *,
    model_name: str = spec.MODEL_NAME,
    log=print,
) -> dict:
    """Download and checksum-verify the active model bundle from ``climate-warehouse``."""
    destination = Path(destination_dir)
    destination.mkdir(parents=True, exist_ok=True)
    pointer_file = destination / f"{model_name}.current.json"
    store.download(pointer_key(model_name), pointer_file)
    pointer = read_json(pointer_file)
    files = pointer.get("files") or {}
    downloaded = {}
    for filename in (spec.MODEL_FILENAME, spec.METRICS_FILENAME, spec.MODEL_CARD_FILENAME):
        entry = files.get(filename)
        if not entry:
            raise ValueError(f"Model pointer missing entry for {filename}")
        target = destination / filename
        store.download(
            entry["key"],
            target,
            expected_size=entry.get("size_bytes"),
            expected_sha256=entry.get("sha256"),
        )
        downloaded[filename] = str(target)
    log(f"[ml-publish] downloaded model {pointer.get('model_id')} into {destination}")
    return {"model_id": pointer.get("model_id"), "files": downloaded, "pointer": pointer}
