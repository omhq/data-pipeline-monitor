import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from fractions import Fraction
from typing import Any, Literal

NUMBER = re.compile(r"[+-]?[0-9]+(\.[0-9]+)?([eE][+-]?[0-9]{1,3})?")

type Level = Literal["good", "warning", "bad"]

LEVELS: tuple[Level, ...] = ("good", "warning", "bad")


@dataclass(frozen=True)
class Record:
    """One thing a source said, in the only shape the engine understands."""

    identifier: str
    time_ms: int
    fields: Mapping[str, Any]


@dataclass(frozen=True)
class Batch:
    """Records from one source, and how far that source has been read.

    ``complete_through_ms`` promises that no older record is still to come.
    Nothing is called missing until every source involved has passed its
    deadline.
    """

    source: str
    records: tuple[Record, ...] = ()
    complete_through_ms: int | None = None


@dataclass(frozen=True)
class Finding:
    """What a rule concluded about one thing at one moment."""

    identifier: str
    pipeline: str
    rule: str
    kind: str
    thing: str
    label: str
    at_ms: int
    level: Level
    message: str
    recovered: bool = False
    details: Mapping[str, Any] = field(default_factory=dict)


def find_field(fields: Mapping[str, Any], path: str) -> Any:
    """Follow a dotted path. Return None when any part of it is missing."""
    value: Any = fields
    rest = path

    while rest:
        if isinstance(value, Mapping):
            if rest in value:
                return value[rest]

            part, _, rest = rest.partition(".")
            value = value.get(part)
        elif type(value) is list:
            part, _, rest = rest.partition(".")

            if not part.isdecimal() or int(part) >= len(value):
                return None

            value = value[int(part)]
        else:
            return None

    return value


def as_name(value: object) -> str | None:
    """Return the text that identifies a thing, so 7 and "7" are the same."""
    if type(value) is int:
        return str(value)
    if type(value) is str and value:
        return value

    return None


def combined_name(values: list[object]) -> str | None:
    names = [as_name(value) for value in values]

    if any(name is None for name in names):
        return None

    return names[0] if len(names) == 1 else json.dumps(names)


def as_number(value: object) -> Fraction | None:
    """Read a number exactly, so sums never depend on their order."""
    if type(value) not in (int, float, str):
        return None

    text = str(value).strip()

    # A short exponent keeps a hostile "1e999999999" from filling memory.
    if len(text) > 64 or not NUMBER.fullmatch(text):
        return None

    return Fraction(text)


def show_number(value: Fraction) -> str:
    if value.denominator == 1:
        return f"{value.numerator:,}"

    return f"{float(value):,.4f}".rstrip("0")
