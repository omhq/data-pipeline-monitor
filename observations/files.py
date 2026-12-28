import fcntl
import os
import tempfile
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path


def install_bytes(
    destination: Path, payload: bytes, mode: int = 0o644
) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.NamedTemporaryFile(
        dir=destination.parent, delete=False
    ) as stream:
        staged = Path(stream.name)

        try:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
            staged.chmod(mode)
            staged.replace(destination)
        finally:
            staged.unlink(missing_ok=True)


@contextmanager
def exclusive_lock(path: Path) -> Generator[bool]:
    """Yield False at once when another process already holds the lock."""
    with path.open("a+") as stream:
        if os.geteuid() == 0:
            # Maintenance runs as root; services must still open this file.
            owner = path.parent.stat()
            os.fchown(stream.fileno(), owner.st_uid, owner.st_gid)

        os.fchmod(stream.fileno(), 0o600)

        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            try:
                yield True
            finally:
                fcntl.flock(stream, fcntl.LOCK_UN)
