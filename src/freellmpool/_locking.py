"""Cross-process writer coordination for the local counter and JSONL stores."""

from __future__ import annotations

import contextlib
import errno
import os
from collections.abc import Callable, Iterator
from importlib import import_module
from pathlib import Path
from types import ModuleType
from typing import IO, Literal


def _native(name: str) -> ModuleType | None:
    try:
        return import_module(name)
    except ImportError:
        return None


fcntl = _native("fcntl")
msvcrt = _native("msvcrt")


@contextlib.contextmanager
def storage_lock(
    path: Path, opener: Callable[[Path, Literal["a+b"]], IO[bytes]] = open
) -> Iterator[None]:
    """Lock a stable sibling, not the data file that a writer can replace.

    Propagate setup failures so counters can retry rather than racing a writer.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with opener(path.with_suffix(path.suffix + ".lock"), "a+b") as handle:
        fd = handle.fileno()
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX)
        elif msvcrt is not None:
            if not os.fstat(fd).st_size:
                handle.write(b"\0")
                handle.flush()
            handle.seek(0)
            msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
        else:
            raise OSError(errno.ENOSYS, "cross-process file locking is unavailable")
        try:
            yield
        finally:
            with contextlib.suppress(OSError):
                if fcntl is not None:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                elif msvcrt is not None:
                    handle.seek(0)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
