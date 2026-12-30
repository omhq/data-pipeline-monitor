import hashlib
import json
from abc import ABC, abstractmethod
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, replace
from typing import Any, ClassVar

from collector.execution import Deadline
from engine.records import Record

from .connections import Connection
from .errors import NodeError
from .settings import Setting, milliseconds, read_settings, texts
from .times import time_ms


@dataclass(frozen=True)
class Span:
    """The time to read, and how long the reading itself may take."""

    start_ms: int
    end_ms: int  # Not included.
    deadline: Deadline

    def includes(self, moment_ms: int) -> bool:
        return self.start_ms <= moment_ms < self.end_ms


class Node(ABC):
    """A place that can be looked at. It turns whatever is there into records.

    To add a kind of node, subclass this, describe the settings, write
    ``read``, and register the class. How a node finds its records is its own
    business: the engine only ever sees the records.
    """

    name: ClassVar[str]
    purpose: ClassVar[str]
    # None for a node that needs no access to anything.
    connection_type: ClassVar[type[Connection] | None]
    settings: ClassVar[tuple[Setting, ...]] = ()

    # How often to look, and how late a record can still appear.
    every: ClassVar[str] = "15s"
    delay: ClassVar[str] = "1m"

    def __init__(
        self, settings: Mapping[str, Any], connection: Connection | None
    ) -> None:
        self.setting = settings
        self.connection = connection
        self.prepare()

    @classmethod
    def shared_settings(cls) -> tuple[Setting, ...]:
        return (
            Setting(
                "every",
                "How often to look for new records.",
                milliseconds(1, 86400),
                "1m",
                cls.every,
            ),
            Setting(
                "delay",
                "How late a record can still appear. Nothing is called "
                "missing until this has passed.",
                milliseconds(0, 86400),
                "5m",
                cls.delay,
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
                "open_json",
                "Fields that hold JSON as text, to open into fields.",
                texts,
                ["details.event"],
                (),
            ),
        )

    @classmethod
    def all_settings(cls) -> tuple[Setting, ...]:
        return (*cls.settings, *cls.shared_settings())

    @classmethod
    def create(
        cls, value: Mapping[str, Any], connection: Connection | None
    ) -> Node:
        """Build a node from a source in a definition."""
        own = {
            key: item
            for key, item in value.items()
            if key not in ("node", "connection")
        }
        return cls(read_settings(cls.all_settings(), own), connection)

    @classmethod
    def describe(cls) -> dict[str, Any]:
        return {
            "node": cls.name,
            "purpose": cls.purpose,
            "connection": (
                cls.connection_type.kind if cls.connection_type else None
            ),
            "settings": [item.describe() for item in cls.all_settings()],
        }

    def prepare(self) -> None:
        """Refuse settings that the connection does not allow."""

    @abstractmethod
    def read(self, span: Span) -> Iterator[Record]:
        """Return every record in the span, in any order.

        Reaching the end is a promise that nothing was left out. Raise
        ``TooMuch`` or ``NodeError`` rather than returning only a part.
        """

    def records(self, span: Span) -> Iterator[Record]:
        """Read, then open the JSON fields and check the times."""
        for record in self.read(span):
            span.deadline.remaining()

            if span.includes(record.time_ms):
                yield replace(
                    record,
                    fields=open_json(record.fields, self.setting["open_json"]),
                )


def row_record(
    row: Mapping[str, Any], id_fields: tuple[str, ...], time_field: str
) -> Record:
    """Make a record from a row that carries its own time.

    Without ID fields, the whole row is its identity, so reading an unchanged
    row twice counts once.
    """
    moment = time_ms(row.get(time_field))

    if moment is None:
        raise NodeError("invalid_time", f"{time_field} is not a time")

    missing = [name for name in id_fields if row.get(name) is None]

    if missing:
        raise NodeError("missing_id", f"A row has no {', '.join(missing)}")

    identity = {name: row[name] for name in id_fields} if id_fields else row
    encoded = json.dumps([moment, dict(identity)], sort_keys=True)
    return Record(
        hashlib.sha256(encoded.encode()).hexdigest(), moment, dict(row)
    )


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
