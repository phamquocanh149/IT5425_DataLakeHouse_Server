"""Shared filesystem helpers.

Path containment and archive-member splitting are pure, security-sensitive helpers. They live
in ``common`` so dataset plugins, the release store and the portal services share one
implementation instead of importing each other.
"""

from pathlib import Path, PureWindowsPath

from climate_platform.common.errors import PortalError


def safe_archive_parts(name):
    """Split an archive/member name into safe POSIX parts.

    Reject Windows drive/UNC/root anchors, backslashes, colons and ``..`` so a member
    cannot escape the extraction root on any platform.
    """
    name = str(name or "")
    if not name or "\x00" in name or "\\" in name:
        raise ValueError("Archive member uses a forbidden name or path separator")
    member = PureWindowsPath(name)
    if member.drive or member.root:
        raise ValueError("Archive member escapes the extraction root")
    parts = tuple(part for part in member.parts if part not in ("", "."))
    if not parts or any(part == ".." for part in parts):
        raise ValueError("Archive member escapes the extraction root")
    if any(":" in part for part in parts):
        raise ValueError("Archive member contains a forbidden drive/stream separator")
    return parts


def contained(root, relative):
    """Resolve ``relative`` under ``root``; reject escapes and symlinked components.

    Only components *below* ``root`` are checked for symlinks: a legitimate ancestor of
    ``root`` may itself be a symlink (e.g. macOS ``/var`` -> ``/private/var``, ``/tmp``),
    and a symlinked component below ``root`` that escapes is already rejected by the
    resolved-containment check. ``root`` itself may be a symlink.
    """
    root = Path(root)
    path = root / relative
    resolved = path.resolve()
    resolved_root = root.resolve()
    if resolved != resolved_root and resolved_root not in resolved.parents:
        raise PortalError(503, "ARTIFACT_UNAVAILABLE")
    current = path
    while current != root and root in current.parents:
        if current.is_symlink():
            raise PortalError(503, "ARTIFACT_UNAVAILABLE")
        current = current.parent
    return resolved
