import hashlib
import json
from abc import ABC, abstractmethod
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import Any, ClassVar

from collector.execution import Deadline
from connectors.approved import Approved
from connectors.base import Connector
from connectors.errors import ReadError
from engine.records import Record
from observations.settings import Setting, text, texts

from .times import time_ms

END = "end"


@dataclass(frozen=True)
class Span:
    """The time to read, and how long the reading itself may take."""

    start_ms: int
    end_ms: int  # Not included.
    deadline: Deadline

    def includes(self, moment_ms: int) -> bool:
        return self.start_ms <= moment_ms < self.end_ms


class Reader(ABC):
    """A way to ask a place for records.

    A node picks one by using its name as a setting. To add one, subclass
    this, describe the settings, write ``read``, and register the class. How
    it finds its records is its own business: the engine only ever sees the
    records.
    """

    name: ClassVar[str]
    purpose: ClassVar[str]
    # What the value next to the reader's name means.
    main: ClassVar[Setting]
    settings: ClassVar[tuple[Setting, ...]] = ()

    # None for a reader that needs no access to anything.
    connector_type: ClassVar[type[Connector] | None] = None
    connector_optional: ClassVar[bool] = False
    # Whether a node can name a list of connectors.
    several_connectors: ClassVar[bool] = False

    # How often to look, and how late a record can still appear.
    every: ClassVar[str] = "15s"
    delay: ClassVar[str] = "1m"

    def __init__(
        self,
        settings: Mapping[str, Any],
        connectors: tuple[Connector, ...],
        approved: Approved,
    ) -> None:
        self.setting = settings
        self.connectors = connectors
        self.connector = connectors[0] if connectors else None
        self.prepare(approved)

    def prepare(self, approved: Approved) -> None:
        """Refuse settings that a person has not approved."""

    @abstractmethod
    def read(self, span: Span) -> Iterator[Record]:
        """Return every record in the span, in any order.

        Reaching the end is a promise that nothing was left out. Raise
        ``TooMuch`` or ``ReadError`` rather than returning only a part.
        """


def id_setting(example: str) -> Setting:
    return Setting(
        "id",
        "Fields that tell records apart. Leave out to use all of them.",
        texts,
        [example],
        (),
    )


def time_setting(example: str, default: str = "time") -> Setting:
    return Setting(
        "time",
        "The field that says when. Use end if the answer has no time of its "
        "own, such as a total or how things are right now. It then counts "
        "as the end of the time that was read.",
        text,
        example,
        default,
    )


def row_records(
    rows: Iterator[dict[str, Any]], settings: Mapping[str, Any], span: Span
) -> Iterator[Record]:
    """Turn rows into records, using the time and id settings."""
    for position, row in enumerate(rows):
        yield row_record(row, position, settings, span)


def row_record(
    row: Mapping[str, Any],
    position: int,
    settings: Mapping[str, Any],
    span: Span,
) -> Record:
    """Give one row its time and identity.

    Without ID fields, the whole row is its identity, so reading an unchanged
    row twice counts once. A total can change when it is read again, so it is
    known by its place in the answer instead.
    """
    at_end = settings["time"] == END
    moment = span.end_ms - 1 if at_end else time_ms(row.get(settings["time"]))

    if moment is None:
        raise ReadError("invalid_time", f"{settings['time']} is not a time")

    id_fields = settings["id"]
    missing = [name for name in id_fields if row.get(name) is None]

    if missing:
        raise ReadError("missing_id", f"A row has no {', '.join(missing)}")

    identity: object = {name: row[name] for name in id_fields} or (
        position if at_end else dict(row)
    )
    encoded = json.dumps([moment, identity], sort_keys=True)
    return Record(
        hashlib.sha256(encoded.encode()).hexdigest(), moment, dict(row)
    )
