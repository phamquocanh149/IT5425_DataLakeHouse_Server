"""Serving root resolution: ``current`` pointer when versioning is on, legacy flat tree otherwise."""

from __future__ import annotations

from climate_platform.config import settings
from climate_platform.serving import paths


def test_legacy_flat_tree_when_no_pointer(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "SERVING_VERSIONING", True)
    assert paths.serving_root(tmp_path) == tmp_path
    assert paths.catalog_path("v1", root=tmp_path) == tmp_path / "catalog" / "v1" / "catalog.json"


def test_current_pointer_resolves_to_version(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "SERVING_VERSIONING", True)
    version = paths.versions_root(tmp_path) / "20261202T000000Z"
    (version / "feeds" / "usgs_daily").mkdir(parents=True)
    (version / "catalog" / "v1").mkdir(parents=True)
    paths.current_pointer(tmp_path).symlink_to(
        version.relative_to(tmp_path), target_is_directory=True
    )

    assert paths.serving_root(tmp_path) == version.resolve()
    assert (
        paths.catalog_path("v1", root=tmp_path)
        == version.resolve() / "catalog" / "v1" / "catalog.json"
    )


def test_versioning_disabled_ignores_pointer(tmp_path, monkeypatch):
    version = paths.versions_root(tmp_path) / "v1"
    version.mkdir(parents=True)
    paths.current_pointer(tmp_path).symlink_to(
        version.relative_to(tmp_path), target_is_directory=True
    )

    monkeypatch.setattr(settings, "SERVING_VERSIONING", False)
    assert paths.serving_root(tmp_path) == tmp_path


def test_resolved_root_is_stable_when_passed_through(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "SERVING_VERSIONING", True)
    version = paths.versions_root(tmp_path) / "v1"
    version.mkdir(parents=True)
    paths.current_pointer(tmp_path).symlink_to(
        version.relative_to(tmp_path), target_is_directory=True
    )

    resolved = paths.serving_root(tmp_path)
    # A resolved version has no nested ``current``; re-resolving must not drift.
    assert paths.serving_root(resolved) == resolved
