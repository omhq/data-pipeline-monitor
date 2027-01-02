import time
from collections import Counter
from collections.abc import Iterable, Mapping
from contextlib import closing
from dataclasses import asdict
from itertools import islice
from typing import Any

from collector.execution import CollectionError, Deadline
from connectors.approved import Approved
from connectors.errors import ReadError
from engine.definition import Definition, parse
from engine.engine import Engine
from engine.records import Finding
from engine.store import Store
from observations.configuration import InvalidConfiguration
from readers.base import Span
from readers.registry import READERS
from readers.times import iso

from .node import create_nodes, describe_reader
from .runner import READ_SECONDS, Runner

EXAMPLES_PER_RULE = 5
TRY_SECONDS = 300


class Workbench:
    """Everything needed to write a definition and prove that it works.

    An AI is the expected user. Every answer is plain data, every mistake says
    where it is, and nothing here changes a running monitor.
    """

    def __init__(self, approved: Approved) -> None:
        self.approved = approved

    def describe(self) -> dict[str, Any]:
        """List the ways to read, and the connectors they may use."""
        return {
            "readers": [describe_reader(item) for item in READERS.values()],
            **self.approved.describe(),
        }

    def check(self, value: object) -> dict[str, Any]:
        """Say whether a definition is valid, or what is wrong and where."""
        try:
            definition = parse(value)
            create_nodes(definition.nodes, self.approved)
        except InvalidConfiguration as error:
            return {"valid": False, "problem": str(error)}

        return {"valid": True, "revision": definition.revision}

    def sample(
        self,
        node: Mapping[str, Any],
        start_ms: int,
        end_ms: int,
        limit: int = 10,
    ) -> dict[str, Any]:
        """Read a few records from one node, before writing any rules."""
        try:
            nodes = create_nodes({"sample": node}, self.approved)
            made = nodes["sample"]

            if made.setting["window"]:
                # A total only means something for a whole window.
                end_ms = made.read_through(end_ms)
                start_ms = end_ms - made.setting["window"]

            span = Span(start_ms, end_ms, Deadline(READ_SECONDS))
            records = made.records(span)
            found = [asdict(item) for item in islice(records, limit)]
        except (
            InvalidConfiguration,
            KeyError,
            ReadError,
            CollectionError,
        ) as error:
            return {"problem": explain(error)}

        return {"records": found}

    def try_out(
        self,
        value: object,
        start_ms: int,
        end_ms: int,
        seconds: float = TRY_SECONDS,
    ) -> dict[str, Any]:
        """Run a definition over past time and return what it would say.

        It uses a memory of its own, which is thrown away. It stops after a
        while, and then says that it is not complete.
        """
        try:
            definition = parse(value)
            nodes = create_nodes(definition.nodes, self.approved)
        except InvalidConfiguration as error:
            return {"problem": explain(error)}

        with closing(Store(":memory:")) as store:
            runner = Runner(Engine(definition, store), nodes)

            for node in nodes.values():
                # Past time is settled, and starts where the caller says.
                node.setting = {
                    **node.setting,
                    "delay": 0,
                    "every": 0,
                    "lookback": end_ms - start_ms,
                    # One long read is quicker, and shrinks if it must.
                    "step": max(node.setting["step"], end_ms - start_ms),
                }

            findings = []

            stop_at = time.monotonic() + seconds

            while True:
                findings += runner.tick(end_ms)

                if not runner.behind or time.monotonic() > stop_at:
                    break

            return {
                "complete": all(
                    store.progress().get(name) == node.read_through(end_ms) - 1
                    for name, node in nodes.items()
                ),
                "nodes": {
                    name: {
                        "problem": state.problem,
                        "hint": state.hint,
                        **asdict(state.intake),
                    }
                    for name, state in runner.states.items()
                },
                "events_seen": seen(definition, store),
                "undecided": store.waiting(),
                "findings_by_rule": dict(
                    Counter(
                        f"{item.pipeline}.{item.rule} {item.level}"
                        for item in findings
                    )
                ),
                "examples": examples(findings),
            }


def seen(definition: Definition, store: Store) -> dict[str, int]:
    """Count every event. A zero often means that ``when`` is wrong."""
    counts = store.event_counts()
    return {
        f"{pipeline.name}.{event}": counts.get((pipeline.name, event), 0)
        for pipeline in definition.pipelines.values()
        for event in pipeline.events
    }


def examples(findings: Iterable[Finding]) -> list[dict[str, Any]]:
    """Show the newest few problems of every rule, oldest first."""
    shown: Counter[tuple[str, str, str]] = Counter()
    picked = []

    for item in reversed(sorted(findings, key=lambda item: item.at_ms)):
        kind = item.pipeline, item.rule, item.level
        shown[kind] += 1

        if item.level != "good" and shown[kind] <= EXAMPLES_PER_RULE:
            picked.append(
                {
                    "level": item.level,
                    "at": iso(item.at_ms),
                    "pipeline": item.pipeline,
                    "rule": item.rule,
                    "thing": item.thing,
                    "label": item.label,
                    "message": item.message,
                    "recovered": item.recovered,
                }
            )

    return picked[::-1]


def explain(error: Exception) -> str:
    if isinstance(error, ReadError):
        return f"{error.code}: {error.hint}" if error.hint else error.code
    if isinstance(error, KeyError):
        return f"Missing setting: {error.args[0]}"

    return str(error)
