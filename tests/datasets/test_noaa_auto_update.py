"""Auto-update behaviour of the NOAA publisher: rebuild on a new snapshot, refresh serving."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import climate_platform.serving.refresh as refresh_module
from climate_platform.datasets.noaa import publish, spec, workspace
from climate_platform.medallion.contracts import RunReport
from climate_platform.medallion.io import write_completion_marker


@dataclass
class Record:
    source: str = "noaa"
    status: str = "VERIFIED"
    is_current: bool = True
    s3_object_key: str = "manifest-key"
    s3_bucket: str = "climate-bronze"
    dataset_key: str = workspace.format().manifest_key
    client_id: str = "c1"
    source_date: str = "2022-12-31"
    sha256: str = "a" * 64
    size_bytes: int = 1
    original_filename: str = "manifest.json"
    received_at: str = "2026-01-01T00:00:00+00:00"
    revision: int = 1
    file_id: str = "f1"


class FakeStore:
    bucket = "climate-bronze"


def _make_restore(snapshot_files):
    def restore(receipt, records, store, target, fmt, log=print):
        target = Path(target)
        target.mkdir(parents=True, exist_ok=True)
        (target / "_manifest.json").write_text("[]", encoding="utf-8")
        for name in snapshot_files:
            (target / name).write_text("x", encoding="utf-8")
        return target

    return restore


def _fake_run(overwrites, report_details=None):
    def run(context, log):
        overwrites.append(context.overwrite)
        for root, names in (
            (context.silver_root, spec.SILVER_OUTPUTS),
            (context.gold_root, spec.GOLD_OUTPUTS),
        ):
            root = Path(root)
            root.mkdir(parents=True, exist_ok=True)
            files = {}
            for name in names:
                path = root / name
                path.write_bytes(b"payload")
                files[name] = path
            write_completion_marker(root, spec.COMPLETE_MARKER, files)
        return RunReport(
            source="noaa",
            ready=True,
            details={"calendar_ok": True, **(report_details or {})},
        )

    return run


def test_new_snapshot_forces_rebuild_and_refreshes_serving(tmp_path, monkeypatch):
    overwrites: list[bool] = []
    refreshed: list[dict] = []

    monkeypatch.setattr(
        publish.transport_restore,
        "manifest_records",
        lambda records, fmt: [Record()],
    )
    monkeypatch.setattr(
        publish.transport_restore,
        "restore_bundle",
        _make_restore(spec.REQUIRED_BRONZE_FILES),
    )
    monkeypatch.setattr(publish.pipeline, "run", _fake_run(overwrites))
    monkeypatch.setattr(
        refresh_module,
        "refresh_noaa",
        lambda **kwargs: refreshed.append(kwargs) or {"feeds": ["noaa_tele", "noaa_enso"]},
    )
    monkeypatch.setattr(publish, "_serving_missing", lambda serving_dir: True)

    publisher = publish.NoaaPublisher()
    artifacts, result = publisher.run(
        [Record()], bronze_store=FakeStore(), cache_root=tmp_path, log=lambda *_: None
    )

    assert overwrites == [True]
    assert result.failures == {}
    assert refreshed and refreshed[0]["silver_root"] == tmp_path / "silver"
    assert (tmp_path / "noaa_build_state.json").is_file()
    assert {artifact.layer for artifact in artifacts} == {"silver", "gold"}

    # The same manifest arrives again: the build state matches, so no forced rebuild.
    publisher.run([Record()], bronze_store=FakeStore(), cache_root=tmp_path, log=lambda *_: None)
    assert overwrites == [True, False]

    # A different manifest hash is a new crawl snapshot: rebuild again.
    changed = Record(sha256="b" * 64, source_date="2023-01-07")
    monkeypatch.setattr(
        publish.transport_restore, "manifest_records", lambda records, fmt: [changed]
    )
    publisher.run([changed], bronze_store=FakeStore(), cache_root=tmp_path, log=lambda *_: None)
    assert overwrites == [True, False, True]
