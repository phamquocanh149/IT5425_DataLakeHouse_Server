"""One cross-platform OS lock for the medallion pipelines.

Every dataset runner used to carry its own ``exclusive_run``/``_lock`` copy (NOAA, NLDAS,
USGS, USDM, backup). This is the single implementation. It raises the underlying OS error
(``BlockingIOError`` on POSIX, ``OSError`` on Windows) when the lock is held; callers that
want a friendlier message translate it themselves.

``exclusive_run`` serialises writers; ``shared_run`` lets readers coexist while a writer is
excluded (and blocks while a writer holds the lock). The lock is an advisory file lock that
the OS releases even if the process dies, so an abandoned lock file is never a stale lock.
"""

from __future__ import annotations

import os
from contextlib import contextmanager
from pathlib import Path

__all__ = ["exclusive_run", "shared_run"]


@contextmanager
def exclusive_run(path):
    """Hold a non-blocking exclusive lock on the file at ``path`` for the block scope."""
    with _hold(path, exclusive=True):
        yield


@contextmanager
def shared_run(path):
    """Hold a non-blocking shared lock; fails fast while an exclusive writer holds it."""
    with _hold(path, exclusive=False):
        yield


@contextmanager
def _hold(path, *, exclusive):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a+b") as stream:
        stream.seek(0)
        if os.name == "nt":
            import msvcrt

            if not stream.read(1):
                stream.write(b"0")
                stream.flush()
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK if exclusive else msvcrt.LK_NBRLCK, 1)
        else:
            import fcntl

            fcntl.flock(
                stream.fileno(), (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB
            )
        try:
            yield
        finally:
            stream.seek(0)
            if os.name == "nt":
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
