import hashlib
import json
import re
from collections.abc import Generator
from contextlib import contextmanager
from typing import Any


class InvalidConfiguration(ValueError):
    pass


@contextmanager
def within(label: str) -> Generator[None]:
    """Say which part of a definition an error belongs to."""
    try:
        yield
    except ValueError as error:
        raise InvalidConfiguration(f"{label}: {error}") from None


def fields(
    value: object,
    required: set[str],
    optional: frozenset[str] | set[str] = frozenset(),
) -> dict[str, Any]:
    if type(value) is not dict:
        raise InvalidConfiguration("Expected named settings")

    missing = required - value.keys()
    unknown = value.keys() - required - optional

    if missing:
        raise InvalidConfiguration(
            "Missing settings: " + ", ".join(sorted(missing))
        )
    if unknown:
        raise InvalidConfiguration(
            "Unknown settings: " + ", ".join(sorted(map(str, unknown)))
        )

    return value


def name(value: object) -> str:
    if type(value) is not str or not re.fullmatch(
        r"[a-z][a-z0-9_]{0,47}", value
    ):
        raise InvalidConfiguration(
            "Use an identifier of a-z, 0-9, and _, up to 48 long, that "
            "starts with a letter"
        )

    return value


def duration(value: object, minimum: int, maximum: int) -> int:
    if type(value) is not str or not re.fullmatch(
        r"(0|[1-9][0-9]{0,5})[smh]", value
    ):
        raise InvalidConfiguration(
            "Use a whole number with s, m, or h, such as 5m"
        )

    seconds = int(value[:-1]) * {"s": 1, "m": 60, "h": 3600}[value[-1]]

    if not minimum <= seconds <= maximum:
        raise InvalidConfiguration("Duration is outside supported limits")

    return seconds


def fingerprint(value: object) -> str:
    encoded = json.dumps(
        value, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()
    return hashlib.sha256(encoded).hexdigest()
