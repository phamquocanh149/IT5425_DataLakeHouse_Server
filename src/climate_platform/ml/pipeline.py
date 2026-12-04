"""Reconciler runners for drought Random Forest training and batch serving forecast.

Kept free of Dagster imports so both the Dagster assets (``orchestration/ml.py``) and the
console CLIs (``ml/cli.py``) share one idempotent, lock-protected implementation.
"""

from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path

from climate_platform.config import settings
from climate_platform.datamart.paths import build_output_dir
from climate_platform.medallion.io import read_json, write_json_atomic
from climate_platform.medallion.lock import exclusive_run
from climate_platform.ml import features, predict, publish, spec, train
from climate_platform.serving import forecast as serving_forecast
from climate_platform.serving import paths as serving_paths
from climate_platform.serving import trigger as serving_trigger

FORECAST_SERVING_KEY = "forecast_drought"


def default_model_dir() -> Path:
    """Resolve the local working directory for trained drought RF artifacts."""
    configured = os.environ.get("ML_MODEL_DIR")
    if configured:
        return Path(configured) / spec.MODEL_NAME
    return settings.scratch_path / "models" / spec.MODEL_NAME


def default_warehouse_dir() -> Path:
    return build_output_dir()


def _state_path(model_dir: Path) -> Path:
    return model_dir / spec.TRAIN_STATE_FILENAME


def _read_state(model_dir: Path) -> dict:
    try:
        return read_json(_state_path(model_dir))
    except (OSError, ValueError):
        return {}


def _bundle_complete(model_dir: Path) -> bool:
    return all(
        (model_dir / name).is_file()
        for name in (spec.MODEL_FILENAME, spec.METRICS_FILENAME, spec.MODEL_CARD_FILENAME)
    )


def _skip_if_trained(state: dict, fingerprint: str, *, require_published: bool) -> bool:
    if state.get("fingerprint") != fingerprint:
        return False
    return bool(state.get("published")) if require_published else True


def run_train(
    *,
    warehouse_path: str | Path | None = None,
    model_dir: str | Path | None = None,
    force: bool = False,
    store=None,
    params: dict | None = None,
    min_train_weeks: int = spec.MIN_TRAIN_WEEKS,
    min_val_weeks: int = spec.MIN_VAL_WEEKS,
    val_fraction: float = spec.VAL_FRACTION,
    refit_full: bool = True,
    log=print,
) -> dict:
    """Train the 4-source drought RF when the warehouse changed and publish to ``store``."""
    target_dir = Path(model_dir) if model_dir else default_model_dir()
    source_root = Path(warehouse_path) if warehouse_path else default_warehouse_dir()
    try:
        resolved_warehouse = features.resolve_warehouse_file(source_root)
    except FileNotFoundError as exc:
        log(f"[ml-train] waiting: {exc}")
        return {"status": "WAITING", "reason": str(exc)}

    fingerprint = serving_trigger.fingerprint(resolved_warehouse)
    require_published = store is not None
    if (
        not force
        and _skip_if_trained(
            _read_state(target_dir), fingerprint, require_published=require_published
        )
        and _bundle_complete(target_dir)
    ):
        log(f"[ml-train] warehouse unchanged ({fingerprint[:12]}); skip")
        return {"status": "SKIPPED", "fingerprint": fingerprint, "reason": "unchanged warehouse"}

    try:
        with exclusive_run(target_dir / spec.TRAIN_LOCK_FILENAME):
            state = _read_state(target_dir)
            if (
                not force
                and _skip_if_trained(state, fingerprint, require_published=require_published)
                and _bundle_complete(target_dir)
            ):
                log(f"[ml-train] warehouse unchanged ({fingerprint[:12]}); skip")
                return {"status": "SKIPPED", "fingerprint": fingerprint}
            report = train.train_and_save(
                resolved_warehouse,
                target_dir,
                warehouse_fingerprint=fingerprint,
                params=params,
                min_train_weeks=min_train_weeks,
                min_val_weeks=min_val_weeks,
                val_fraction=val_fraction,
                refit_full=refit_full,
                log=log,
            )
    except BlockingIOError:
        log("[ml-train] another training run holds the lock; skip")
        return {"status": "BUSY", "fingerprint": fingerprint, "reason": "train lock held"}
    except ValueError as exc:
        log(f"[ml-train] waiting: {exc}")
        return {"status": "WAITING", "fingerprint": fingerprint, "reason": str(exc)}

    published = publish.publish_model(target_dir, store, log=log) if store is not None else None
    write_json_atomic(
        _state_path(target_dir),
        {
            "fingerprint": fingerprint,
            "model_id": report["model_id"],
            "trained_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "metrics_summary": report["model_card"]["metrics_summary"],
            "feature_importance_by_source": report["model_card"]["feature_importance_by_source"],
            "published": published,
        },
    )
    return {
        "status": "complete",
        "fingerprint": fingerprint,
        "model_id": report["model_id"],
        "split": report["split"],
        "metrics_summary": report["model_card"]["metrics_summary"],
        "feature_importance_by_source": report["model_card"]["feature_importance_by_source"],
        "outputs": report["outputs"],
        "published": published,
    }


def run_forecast(
    *,
    warehouse_path: str | Path | None = None,
    model_path: str | Path | None = None,
    serving_dir: str | Path | None = None,
    grid_reference_path: str | Path | None = None,
    force: bool = False,
    build_id: str | None = None,
    keep: int | None = None,
    log=print,
) -> dict:
    """Run batch t+1 drought inference and publish into the versioned serving tree."""
    source_root = Path(warehouse_path) if warehouse_path else default_warehouse_dir()
    model_source = Path(model_path) if model_path else default_model_dir()

    try:
        resolved_warehouse = features.resolve_warehouse_file(source_root)
        model_file, card_file = predict.resolve_model_paths(model_source)
    except FileNotFoundError as exc:
        log(f"[ml-forecast] waiting: {exc}")
        return {"status": "WAITING", "reason": str(exc)}

    grid_ref = (
        Path(grid_reference_path)
        if grid_reference_path is not None
        else serving_paths.grid_path("reference.parquet", root=serving_dir)
    )
    if not grid_ref.is_file():
        grid_ref = None

    fp_inputs = [resolved_warehouse, model_file]
    if card_file is not None:
        fp_inputs.append(card_file)
    if grid_ref is not None:
        fp_inputs.append(grid_ref)

    summary_holder: dict = {}

    def _builder(version_dir: Path) -> dict:
        cells_df, regions_df, meta = predict.predict_next_week(
            resolved_warehouse,
            model_source,
            grid_reference_path=grid_ref,
        )
        written = serving_forecast.write_drought_forecast(version_dir, cells_df, regions_df, meta)
        summary_holder.update(
            model_id=meta["model_id"],
            as_of_week=meta["as_of_week"],
            target_week=meta["target_week"],
            cells=meta["cells"],
            regions=meta["regions"],
            written=written,
        )
        log(
            f"[ml-forecast] wrote {meta['cells']} cells / {meta['regions']} regions for "
            f"target_week={meta['target_week']} (model={meta['model_id']})"
        )
        return written

    try:
        report = serving_trigger.maybe_build_versioned(
            FORECAST_SERVING_KEY,
            _builder,
            fingerprint_paths=tuple(fp_inputs),
            serving_dir=serving_dir,
            force=force,
            build_id=build_id,
            keep=keep,
            log=log,
        )
    except ValueError as exc:
        log(f"[ml-forecast] waiting: {exc}")
        return {"status": "WAITING", "reason": str(exc)}

    if report.get("skipped"):
        return {
            "status": "SKIPPED",
            "fingerprint": report.get("fingerprint"),
            "reason": report.get("reason") or "unchanged inputs",
        }
    return {
        "status": "complete",
        "fingerprint": report.get("fingerprint"),
        **summary_holder,
        "serving_report": report.get("report"),
    }
