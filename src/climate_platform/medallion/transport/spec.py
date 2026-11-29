"""Typed formats for dataset-agnostic Bronze workspace transport.

One job: describe how a dataset names and packages its workspace snapshot (bundle prefix,
allowed member paths, part sizing, snapshot date) and how that workspace is enumerated, so
dataset plugins share one contract instead of copying the USGS bundle code.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Callable

PART_SIZE = 16 * 1024**2
MAX_PARTS = 256
MAX_FILES = 150_000


@dataclass(frozen=True)
class BundleFormat:
    """Content-addressed bundle layout: fixed-size parts plus a JSON manifest."""

    source: str
    prefix: str
    default_date: str
    allowed: Callable[[str], bool]
    part_size: int = PART_SIZE
    max_parts: int = MAX_PARTS
    max_files: int = MAX_FILES

    @property
    def manifest_key(self) -> str:
        """Remote object key (registry ``dataset_key``) of the manifest."""
        return self.prefix + "manifest"

    def part_key(self, bundle_id: str, index: int) -> str:
        """Remote object key of part ``index`` for a bundle identified by its manifest hash."""
        return f"{self.prefix}{bundle_id}/{index:04d}"


@dataclass(frozen=True)
class WorkspaceSpec:
    """How a dataset Bronze workspace becomes a transport bundle."""

    source: str
    format: BundleFormat
    required: frozenset[str] = frozenset()
    optional: frozenset[str] = frozenset()
    include_prefixes: tuple[str, ...] = ()
    checkpoint: str | None = None
    lock_name: str = ".pipeline.lock"

    def entries(self, root: Path) -> list[str]:
        """Default inventory: required + present optionals + files under include paths.

        Only names the format allows are kept, so a workspace lock file or an editor
        artifact never leaks into the bundle.
        """
        root = Path(root)
        names = set(self.required)
        names |= {name for name in self.optional if (root / name).is_file()}
        for prefix in self.include_prefixes:
            base = root / prefix
            if base.is_dir():
                names |= {
                    path.relative_to(root).as_posix()
                    for path in base.rglob("*")
                    if path.is_file() and path.name != ".DS_Store"
                }
            elif base.is_file():
                names.add(prefix)
        allowed = self.format.allowed
        return sorted(name for name in names if allowed(name))
