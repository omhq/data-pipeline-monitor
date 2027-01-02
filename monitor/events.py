from collections.abc import Collection
from contextlib import closing
from pathlib import Path
from typing import Any

from engine.records import LEVELS, Level
from engine.store import Store
from nodes.events import describe_event

from .watch import FOLDER


def read_events(
    directory: Path,
    limit: int = 20,
    levels: Collection[Level] = LEVELS,
    pipeline: str | None = None,
    thing: str | None = None,
    *,
    current: bool = False,
) -> list[dict[str, Any]]:
    """Return the newest events of every definition, oldest first.

    Each one has a trace: what happened to the thing, step by step.
    ``current`` leaves out problems that were fixed since.
    """
    found = []

    for path in sorted((directory / FOLDER).glob("*.sqlite3")):
        with closing(Store(path, readonly=True)) as store:
            found += [
                {"definition": path.stem, **describe_event(store, item)}
                for item in store.recent(
                    limit, levels, pipeline, thing, standing=current
                )
            ]

    found.sort(key=lambda item: item["at"])
    return found[-limit:]
