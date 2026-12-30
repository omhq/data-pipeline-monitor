import time
from collections import Counter
from collections.abc import Mapping
from contextlib import closing
from dataclasses import asdict
from itertools import islice
from typing import Any

from collector.execution import CollectionError, Deadline
from engine.definition import Definition, parse
from engine.engine import Engine
from engine.store import Store
from observations.configuration import InvalidConfiguration

from .base import Span
from .connections import Connections
from .errors import NodeError
from .registry import CONNECTIONS, NODES, create_nodes
from .runner import READ_SECONDS, Runner

MAX_FINDINGS = 200
TRY_SECONDS = 300


class Workbench:
    """Everything needed to write a definition and prove that it works.

    An AI is the expected user. Every answer is plain data, every mistake says
    where it is, and nothing here changes a running monitor.
    """

    def __init__(self, connections: Connections) -> None:
        self.connections = connections

    def describe(self) -> dict[str, Any]:
        """List the kinds of node, and the connections they may use."""
        nodes = []

        for node in NODES.values():
            kinds = [
                kind
                for kind, connection in CONNECTIONS.items()
                if node.connection_type is not None
                and issubclass(connection, node.connection_type)
            ]
            nodes.append({**node.describe(), "connection": kinds})

        return {"nodes": nodes, "connections": self.connections.describe()}

    def check(self, value: object) -> dict[str, Any]:
        """Say whether a definition is valid, or what is wrong and where."""
        try:
            definition = parse(value)
            create_nodes(definition.sources, self.connections)
        except InvalidConfiguration as error:
            return {"valid": False, "problem": str(error)}

        return {"valid": True, "revision": definition.revision}

    def sample(
        self,
        source: Mapping[str, Any],
        start_ms: int,
        end_ms: int,
        limit: int = 10,
    ) -> dict[str, Any]:
        """Read a few records from one source, before writing any rules."""
        try:
            nodes = create_nodes({"sample": source}, self.connections)
            span = Span(start_ms, end_ms, Deadline(READ_SECONDS))
            records = nodes["sample"].records(span)
            found = [asdict(item) for item in islice(records, limit)]
        except (
            InvalidConfiguration,
            KeyError,
            NodeError,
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
            nodes = create_nodes(definition.sources, self.connections)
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
                    store.progress().get(name) == end_ms - 1 for name in nodes
                ),
                "sources": {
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
                "findings": [
                    asdict(item) for item in findings if item.level != "good"
                ][:MAX_FINDINGS],
            }


def seen(definition: Definition, store: Store) -> dict[str, int]:
    """Count every event. A zero often means that ``when`` is wrong."""
    counts = store.event_counts()
    return {
        f"{pipeline.name}.{event}": counts.get((pipeline.name, event), 0)
        for pipeline in definition.pipelines.values()
        for event in pipeline.events
    }


def explain(error: Exception) -> str:
    if isinstance(error, NodeError):
        return f"{error.code}: {error.hint}" if error.hint else error.code
    if isinstance(error, KeyError):
        return f"Missing setting: {error.args[0]}"

    return str(error)
