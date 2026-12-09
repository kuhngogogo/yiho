"""Private runtime state and a nonblocking process lock."""

import fcntl
import os
import stat
import tempfile
from contextlib import contextmanager, suppress
from pathlib import Path


class StateError(RuntimeError):
    pass


class AlreadyRunning(StateError):
    pass


@contextmanager
def run_lock(directory: Path):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise StateError("Unsafe runtime state directory.")
    fd = os.open(directory / "run.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600:
            raise StateError("Unsafe runtime lock file.")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise AlreadyRunning("Another yihou-weather process is running.") from None
        yield fd
    finally:
        os.close(fd)


def atomic_write(destination: Path, data: bytes, *, validate=None) -> None:
    if destination.is_symlink():
        raise StateError("Refusing a symbolic-link output path.")
    with tempfile.NamedTemporaryFile(dir=destination.parent, prefix=".yihou-", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
            if validate:
                validate(temporary)
            os.replace(temporary, destination)
        finally:
            with suppress(FileNotFoundError):
                temporary.unlink()
    fd = os.open(destination.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
