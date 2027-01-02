import json
from collections.abc import Iterator, Mapping
from dataclasses import replace
from typing import Any

from connectors.approved import Approved, kinds_of
from connectors.base import Connector
from engine.records import Record
from observations.configuration import InvalidConfiguration, within
from observations.settings import (
    Setting,
    anything_named,
    milliseconds,
    read_settings,
    texts,
    whole_day,
)
from readers.base import Reader, Span
from readers.registry import READERS
from readers.times import iso


class Node:
    """One place in a pipeline that says what happened there.

    There is only one kind of node. What makes each one different is its
    configuration: a reader that knows how to ask, and often a connector that
    knows where, and with what access.
    """

    def __init__(self, reader: Reader, settings: Mapping[str, Any]) -> None:
        self.reader = reader
        self.setting = settings

    @classmethod
    def create(cls, value: object, approved: Approved) -> Node:
        """Build a node from its settings in a definition."""
        own = dict(anything_named(value))
        chosen = [name for name in READERS if name in own]

        if len(chosen) != 1:
            raise InvalidConfiguration(
                f"A node needs one of {', '.join(READERS)}"
            )

        reader = READERS[chosen[0]]
        connectors = choose_connectors(reader, own, approved)
        settings = read_settings(all_settings(reader), own)
        return cls(reader(settings, connectors, approved), settings)

    def read_through(self, now_ms: int) -> int:
        """Say up to when nothing new can appear any more."""
        settled = now_ms - self.setting["delay"]
        window = self.setting["window"]
        return settled // window * window if window else settled

    def first_read(self, now_ms: int) -> int:
        """Say where to start the first time."""
        start = now_ms - self.setting["lookback"]
        window = self.setting["window"]

        # Start with a window that has ended, so there is something to say.
        return (
            min(start, self.read_through(now_ms) - window) if window else start
        )

    def records(self, span: Span) -> Iterator[Record]:
        """Read, then open the JSON fields and check the times."""
        window = (
            {"window": iso(span.start_ms)} if self.setting["window"] else {}
        )

        for record in self.reader.read(span):
            span.deadline.remaining()

            if span.includes(record.time_ms):
                opened = open_json(record.fields, self.setting["open_json"])
                yield replace(record, fields={**window, **opened})


def connector_names(value: object) -> tuple[object, ...]:
    """Read the connector setting, which is one name or a list of them."""
    if value is None:
        return ()

    return tuple(value) if type(value) is list else (value,)


def choose_connectors(
    reader: type[Reader], own: dict[str, Any], approved: Approved
) -> tuple[Connector, ...]:
    named = own.pop("connector", None)

    if reader.connector_type is None:
        if named is not None:
            raise InvalidConfiguration(f"{reader.name} needs no connector")

        return ()
    if named is None and reader.connector_optional:
        return ()

    names = connector_names(named) if reader.several_connectors else (named,)
    return tuple(
        approved.connector(item, reader.connector_type) for item in names
    )


def all_settings(reader: type[Reader]) -> tuple[Setting, ...]:
    """List a reader's settings, and the ones that every node has."""
    return (
        reader.main,
        *reader.settings,
        Setting(
            "every",
            "How often to look for new records.",
            milliseconds(1, 86400),
            "1m",
            reader.every,
        ),
        Setting(
            "delay",
            "How late a record can still appear. Nothing is called "
            "missing until this has passed.",
            milliseconds(0, 86400),
            "5m",
            reader.delay,
        ),
        Setting(
            "lookback",
            "How far back to start the first time.",
            milliseconds(0, 31 * 86400),
            "24h",
            "1h",
        ),
        Setting(
            "step",
            "The longest time to read in one go when catching up.",
            milliseconds(60, 86400),
            "1h",
            "1h",
        ),
        Setting(
            "window",
            "Read whole windows of this length, counted from midnight UTC, "
            "and each one only once, after it has ended and the delay has "
            "passed. Use it for totals. Every record then gets a field "
            "called window, which is when it started.",
            whole_day,
            "6h",
            "",
        ),
        Setting(
            "open_json",
            "Fields that hold JSON as text, to open into fields.",
            texts,
            ["details.event"],
            (),
        ),
    )


def describe_reader(reader: type[Reader]) -> dict[str, Any]:
    wanted = reader.connector_type
    return {
        "reader": reader.name,
        "purpose": reader.purpose,
        "connectors": [] if wanted is None else kinds_of(wanted),
        "needs_connector": wanted is not None
        and not reader.connector_optional,
        "several_connectors": reader.several_connectors,
        "settings": [item.describe() for item in all_settings(reader)],
    }


def create_nodes(
    values: Mapping[str, object], approved: Approved
) -> dict[str, Node]:
    """Build every node in a definition."""
    nodes = {}

    for identifier, value in values.items():
        with within(f"nodes.{identifier}"):
            nodes[identifier] = Node.create(value, approved)

    return nodes


def open_json(
    record: Mapping[str, Any], paths: tuple[str, ...]
) -> Mapping[str, Any]:
    """Replace JSON text with what it holds. Leave anything else alone."""
    for path in paths:
        record = open_path(record, path.split("."))

    return record


def open_path(record: Mapping[str, Any], path: list[str]) -> Mapping[str, Any]:
    first, *rest = path
    value = record.get(first)

    if rest:
        if not isinstance(value, dict):
            return record

        return {**record, first: open_path(value, rest)}
    if type(value) is not str:
        return record

    try:
        return {**record, first: json.loads(value)}
    except ValueError, RecursionError:
        return record
