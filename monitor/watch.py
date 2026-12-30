from collections.abc import Callable
from pathlib import Path
from typing import Any

from engine.definition import parse
from engine.engine import Engine
from engine.store import Store
from nodes.connections import Connections
from nodes.registry import create_nodes
from nodes.runner import Runner
from nodes.times import iso
from observations.yaml import parse_yaml

from .definitions import Version

FOLDER = "tracking"
DAY_MS = 86_400_000
KEEP_MS = 7 * DAY_MS
FORGET_EVERY_MS = 3_600_000
# A long read is tried again in shorter steps, which is not a problem yet.
PATIENCE_MS = 60_000


def store_path(directory: Path, name: str) -> Path:
    return directory / FOLDER / f"{name}.sqlite3"


class Watch:
    """One live definition, with a memory of its own.

    A mistake in one definition, or a source that fails, never touches
    another. A new version carries on from what the last one remembered.
    """

    def __init__(
        self,
        version: Version,
        connections: Connections,
        directory: Path,
        after_look: Callable[[], None] | None = None,
    ) -> None:
        self.version = version
        definition = parse(parse_yaml(version.yaml))
        nodes = create_nodes(definition.sources, connections)
        path = store_path(directory, version.name)
        path.parent.mkdir(exist_ok=True)
        self.store = Store(path)

        try:
            self.engine = Engine(definition, self.store)
        except BaseException:
            self.store.close()
            raise

        self.runner = Runner(self.engine, nodes, after_look=after_look)
        self.next_forget_ms = 0

    def close(self) -> None:
        self.store.close()

    def tick(self, now_ms: int) -> None:
        self.runner.tick(now_ms)

        if now_ms >= self.next_forget_ms:
            self.engine.forget(
                max(KEEP_MS, self.engine.longest_wait_ms + DAY_MS)
            )
            self.next_forget_ms = now_ms + FORGET_EVERY_MS

    def issues(self, now_ms: int) -> list[str]:
        """List what stops this definition from seeing everything."""
        return [
            f"source_unreadable: {self.version.name}.{name} ({state.problem})"
            for name, state in self.runner.states.items()
            if state.problem_since_ms is not None
            and now_ms - state.problem_since_ms >= PATIENCE_MS
        ]

    def describe(self, now_ms: int) -> dict[str, Any]:
        progress = self.store.progress()
        sources = {}

        for name, state in self.runner.states.items():
            read_through = progress.get(name)
            sources[name] = {
                "read_through": None
                if read_through is None
                else iso(read_through),
                "records": state.intake.new,
            }

            if state.problem is not None:
                sources[name] |= {"problem": state.problem, "hint": state.hint}
            if state.intake.unnamed:
                # The YAML looks for an ID that these records do not have.
                sources[name]["records_without_id"] = dict(
                    state.intake.unnamed
                )

        return {
            "version": self.version.number,
            "sources": sources,
            "undecided": self.store.waiting(),
            "events_last_24h": self.store.level_counts(now_ms - DAY_MS),
        }
