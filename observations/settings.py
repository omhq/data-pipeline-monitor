from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from .configuration import (
    InvalidConfiguration,
    duration,
    fields,
    within,
)

REQUIRED = object()
DAY_MS = 86_400_000


@dataclass(frozen=True)
class Setting:
    """One setting, with enough words for a person or an AI to fill it in."""

    name: str
    meaning: str
    read: Callable[[object], Any]
    example: object
    default: Any = REQUIRED

    def describe(self) -> dict[str, Any]:
        described = {
            "name": self.name,
            "meaning": self.meaning,
            "required": self.default is REQUIRED,
            "example": self.example,
        }

        if self.default is not REQUIRED:
            described["default"] = self.default

        return described


def read_settings(
    settings: tuple[Setting, ...], value: object
) -> dict[str, Any]:
    """Check settings against their descriptions and fill in the defaults."""
    required = {item.name for item in settings if item.default is REQUIRED}
    raw = fields(value, required, {item.name for item in settings})
    result = {}

    for item in settings:
        with within(item.name):
            result[item.name] = item.read(raw.get(item.name, item.default))

    return result


def text(value: object) -> str:
    if type(value) is not str or not 1 <= len(value) <= 20_000:
        raise InvalidConfiguration("Use text")

    return value


def text_or_empty(value: object) -> str:
    return "" if value == "" else text(value)


def texts(value: object) -> tuple[str, ...]:
    if type(value) not in (list, tuple):
        raise InvalidConfiguration("Use a list")

    return tuple(text(item) for item in value)


def choice(*allowed: str) -> Callable[[object], str]:
    def read(value: object) -> str:
        if type(value) is not str or value not in allowed:
            shown = ", ".join(item for item in allowed if item)
            raise InvalidConfiguration(f"Use one of {shown}")

        return value

    return read


def anything_named(value: object) -> Mapping[str, Any]:
    if type(value) is not dict:
        raise InvalidConfiguration("Use named values")

    return value


def milliseconds(minimum: int, maximum: int) -> Callable[[object], int]:
    """Read a duration such as 90s, 5m, or 2h."""

    def read(value: object) -> int:
        return duration(value, minimum, maximum) * 1000

    return read


def whole_day(value: object) -> int:
    """Read a length that divides a day. Zero means that it was left out."""
    if value == "":
        return 0

    length = milliseconds(60, 86400)(value)

    if DAY_MS % length:
        raise InvalidConfiguration("A day must divide evenly by this")

    return length
