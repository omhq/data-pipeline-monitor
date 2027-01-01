from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Condition


class Room:
    """Keeps the work that is going on at once below a total size."""

    def __init__(self, size: int) -> None:
        self.size = size
        self.used = 0
        self.changed = Condition()

    @contextmanager
    def hold(self, size: int) -> Iterator[None]:
        # Something larger than the room still gets it all to itself.
        size = min(size, self.size)

        with self.changed:
            self.changed.wait_for(lambda: self.used + size <= self.size)
            self.used += size

        try:
            yield
        finally:
            with self.changed:
                self.used -= size
                self.changed.notify_all()


def in_parallel[Item, Result](
    work: Callable[[Item], Result],
    items: Iterable[Item],
    at_once: int,
    size_of: Callable[[Item], int] = lambda item: 0,
    room: int = 0,
) -> Iterator[Result]:
    """Do several at once, and give the results in the order of the items.

    The first failure is raised, and what has not started yet never does.
    """
    space = Room(room)

    def run(item: Item) -> Result:
        with space.hold(size_of(item)):
            return work(item)

    pool = ThreadPoolExecutor(at_once)

    try:
        yield from pool.map(run, items)
    finally:
        pool.shutdown(cancel_futures=True)
