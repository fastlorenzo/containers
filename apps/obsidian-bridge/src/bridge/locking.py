"""One lock for every service that writes to this copy of the vault.

`SHARED_PATH` is a folder on the vault's volume, outside the vault, that each writer mounts. Its file `lock` is
taken with flock(2), which belongs to the inode: it holds between threads, containers and pods as long as they
run on the same kernel, and a ReadWriteOnce volume is mounted on one node only. The kernel releases it when its
holder dies. Obsidian Sync does not know this lock.

Standard library only: other writers test themselves against this exact file.
"""

import contextlib
import fcntl
import os
import time
from collections.abc import Iterator

LOCK_FILE = "lock"


class LockUnavailable(Exception):
    """The lock is held by someone else for too long, or can't be used at all. Nothing was written."""


@contextlib.contextmanager
def vault_lock(shared: str, wait: float = 10.0) -> Iterator[None]:
    """Hold the vault's write lock. Without a shared folder there is nothing to lock (feature not set up)."""
    if not shared:
        yield
        return

    path = os.path.join(shared, LOCK_FILE)
    end = time.monotonic() + wait
    while True:
        try:
            fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o664)
        except OSError as exc:
            raise LockUnavailable("the shared write lock can't be used") from exc
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            # The file must still be the one others open: a replaced lock file would be two locks.
            if os.fstat(fd).st_ino == os.stat(path, follow_symlinks=False).st_ino:
                break
        except (BlockingIOError, FileNotFoundError):
            pass
        except BaseException:
            os.close(fd)
            raise
        os.close(fd)
        if time.monotonic() > end:
            raise LockUnavailable("another service is writing to the vault, try again")
        time.sleep(0.02)
    try:
        yield
    finally:
        os.close(fd)
