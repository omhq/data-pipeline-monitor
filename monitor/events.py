import re
from collections.abc import Collection
from contextlib import closing
from pathlib import Path
from typing import Any

from engine.records import LEVELS, Level
from engine.store import Store
from readers.times import iso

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

    ``current`` leaves out problems that were fixed since.
    """
    found = []

    for path in sorted((directory / FOLDER).glob("*.sqlite3")):
        with closing(Store(path, readonly=True)) as store:
            found += [
                (path.stem, item)
                for item in store.recent(
                    limit, levels, pipeline, thing, standing=current
                )
            ]

    found.sort(key=lambda entry: entry[1].at_ms)
    return [
        {
            "level": item.level,
            "at": re.sub(r"\.\d+", "", iso(item.at_ms)),
            "definition": definition,
            "pipeline": item.pipeline,
            "rule": item.rule,
            "thing": item.label,
            "message": item.message,
            "recovered": item.recovered,
        }
        for definition, item in found[-limit:]
    ]
