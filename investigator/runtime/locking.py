from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

from observations.files import exclusive_lock

LOCK_PATH = Path("/srv/hermes-lab/findings/.investigation.lock")


@contextmanager
def investigation_lock(path: str | Path = LOCK_PATH) -> Generator[bool]:
    """A busy chat defers automatic claims without spending an attempt."""
    with exclusive_lock(Path(path)) as acquired:
        yield acquired
