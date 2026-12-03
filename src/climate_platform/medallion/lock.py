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
import time
from contextlib import contextmanager
from pathlib import Path

__all__ = ["exclusive_run", "shared_run"]


@contextmanager
def exclusive_run(path, *, timeout=None):
    """Hold an exclusive lock on the file at ``path`` for the block scope.

    ``timeout`` is ``None`` (non-blocking, fail immediately when held) or a number of
    seconds to keep retrying; once it elapses the underlying OS error is raised.
    """
    with _hold(path, exclusive=True, timeout=timeout):
        yield


@contextmanager
def shared_run(path, *, timeout=None):
    """Hold a shared lock; fails fast while an exclusive writer holds it (unless ``timeout``)."""
    with _hold(path, exclusive=False, timeout=timeout):
        yield


def _acquire(stream, *, exclusive):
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


@contextmanager
def _hold(path, *, exclusive, timeout=None):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    deadline = None if timeout is None else time.monotonic() + max(0.0, float(timeout))
    with target.open("a+b") as stream:
        while True:
            try:
                _acquire(stream, exclusive=exclusive)
                break
            except OSError:
                if deadline is None:
                    raise
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise
                time.sleep(min(0.25, remaining))
        try:
            yield
        finally:
            stream.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
