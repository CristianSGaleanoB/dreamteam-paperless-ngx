"""Serialize local deployment commands and project metadata transitions per state."""

import fcntl
import hashlib
import os
import stat
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def locked(state, repository=None):
    state = Path(state).resolve()
    if repository is not None and state.is_relative_to(Path(repository).resolve()):
        raise RuntimeError("Keep private Docker state outside the repository")
    state.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    identity = hashlib.sha256(str(state).encode()).hexdigest()[:16]
    path = state.parent / (".sd6-operation-" + identity + ".lock")
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        value = os.fstat(descriptor)
        if (
            not stat.S_ISREG(value.st_mode)
            or value.st_uid != os.getuid()
            or value.st_mode & 0o077
        ):
            raise RuntimeError("Deployment lock ownership/permissions require review")
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError(
                "Another deployment operation holds this state; retry after it finishes",
            ) from None
        yield
    finally:
        os.close(descriptor)
