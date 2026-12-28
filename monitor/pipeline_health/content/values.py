import math
import re
from collections.abc import Callable
from datetime import date, datetime

NUMBER = re.compile(r"[+-]?([0-9]+(\.[0-9]*)?|\.[0-9]+)([eE][+-]?[0-9]+)?")
WHOLE_NUMBER = re.compile(r"[+-]?[0-9]+")
DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
TIMESTAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9].*")


def is_text(value: object, *, typed: bool) -> bool:
    return type(value) is str


def is_number(value: object, *, typed: bool) -> bool:
    if type(value) is str:
        return not typed and NUMBER.fullmatch(value) is not None

    if type(value) is float:
        return math.isfinite(value)

    return type(value) is int


def is_whole_number(value: object, *, typed: bool) -> bool:
    if type(value) is str:
        return not typed and WHOLE_NUMBER.fullmatch(value) is not None
    if type(value) is float:
        return value.is_integer()

    return type(value) is int


def is_boolean(value: object, *, typed: bool) -> bool:
    if type(value) is str:
        return not typed and value.lower() in {"true", "false"}

    return type(value) is bool


def is_date(value: object, *, typed: bool) -> bool:
    if type(value) is not str or not DATE.fullmatch(value):
        return False

    try:
        date.fromisoformat(value)
    except ValueError:
        return False

    return True


def is_timestamp(value: object, *, typed: bool) -> bool:
    if type(value) is not str or not TIMESTAMP.fullmatch(value):
        return False

    try:
        datetime.fromisoformat(value)
    except ValueError:
        return False

    return True


def is_anything(value: object, *, typed: bool) -> bool:
    return True


# "typed" means the file format has its own numbers and booleans, unlike CSV.
FIELD_TYPES: dict[str, Callable[..., bool]] = {
    "text": is_text,
    "number": is_number,
    "whole_number": is_whole_number,
    "boolean": is_boolean,
    "date": is_date,
    "timestamp": is_timestamp,
    "any": is_anything,
}


def is_missing(value: object) -> bool:
    return value is None or value == ""
