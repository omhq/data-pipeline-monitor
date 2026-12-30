import random
import unittest
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from engine.definition import Definition, parse
from engine.engine import Engine
from engine.records import Batch, Finding, Record
from engine.store import Store
from observations.yaml import load_yaml

PIPELINES = Path(__file__).parent / "pipelines"
MINUTE = 60_000
HOUR = 60 * MINUTE

type Said = tuple[str, Record]
type Answer = tuple[str, str, str, int, str]


def load(name: str) -> Definition:
    return parse(load_yaml(PIPELINES / f"{name}.yaml"))


def said(source: str, minutes: float, **fields: Any) -> Said:
    """Make a record, named by its content so that repeats are repeats."""
    time_ms = int(minutes * MINUTE)
    return source, Record(
        f"{time_ms}:{sorted(fields.items())}", time_ms, fields
    )


class Run:
    """One engine with its own empty memory."""

    def __init__(
        self, case: unittest.TestCase, definition: Definition
    ) -> None:
        self.definition = definition
        self.store = Store(":memory:")
        case.addCleanup(self.store.close)
        self.engine = Engine(definition, self.store)

    def tell(self, *records: Said) -> None:
        for source in {source for source, _ in records}:
            self.engine.take(
                Batch(
                    source,
                    tuple(item for name, item in records if name == source),
                )
            )

    def read_until(self, minutes: float) -> list[Finding]:
        """Promise that every source was read this far, then check."""
        for source in self.definition.sources:
            self.engine.take(Batch(source, (), int(minutes * MINUTE)))

        return self.engine.check()

    def answers(self) -> set[Answer]:
        return {
            (item.rule, item.thing, item.level, item.at_ms, item.message)
            for item in self.store.standing()
        }


def shuffled_run(
    case: unittest.TestCase,
    definition: Definition,
    records: Iterable[Said],
    minutes: float,
    seed: int,
) -> Run:
    """Deliver the records in any order, with sources that promise too much."""
    chooser = random.Random(seed)
    waiting = list(records)
    waiting += chooser.sample(waiting, len(waiting) // 4)
    chooser.shuffle(waiting)
    run = Run(case, definition)

    while waiting:
        size = chooser.randint(1, 4)
        run.tell(*waiting[:size])
        del waiting[:size]

        if chooser.random() < 0.5:
            run.read_until(chooser.uniform(0, minutes))

    run.read_until(minutes)
    return run
