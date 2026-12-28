import re
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from types import MappingProxyType
from typing import Any

from observations.configuration import InvalidConfiguration, fields, within

from .files import FORMATS, FileFormat
from .values import FIELD_TYPES

MAX_FIELDS = 50
RANGE_SETTINGS = {
    "equals",
    "more_than",
    "less_than",
    "at_least",
    "at_most",
    "between",
}


def count(value: object) -> int:
    if type(value) is not int or not 0 <= value <= 10**12:
        raise InvalidConfiguration("Use a whole number, zero or more")

    return value


@dataclass(frozen=True)
class RowRange:
    minimum: int = 0
    maximum: int | None = None

    def contains(self, rows: int) -> bool:
        return self.minimum <= rows and (
            self.maximum is None or rows <= self.maximum
        )

    def describe(self) -> str:
        if self.maximum is None:
            return f"{self.minimum:,} or more"
        if self.minimum == self.maximum:
            return f"exactly {self.minimum:,}"
        if self.minimum == 0:
            return f"{self.maximum:,} or fewer"

        return f"{self.minimum:,} to {self.maximum:,}"


@dataclass(frozen=True)
class Allowance:
    """How many bad rows a field may have before the check fails."""

    rows: int = 0
    percent: Decimal | None = None

    def covers(self, bad: int, total: int) -> bool:
        if self.percent is None:
            return bad <= self.rows

        return bad * 100 <= self.percent * total


@dataclass(frozen=True)
class FieldRule:
    name: str
    type: str
    optional: bool
    allowance: Allowance


@dataclass(frozen=True)
class ContentRules:
    format: FileFormat
    rows: RowRange
    usual: RowRange | None
    fields: tuple[FieldRule, ...]
    settings: Mapping[str, Any]


def row_range(settings: dict[str, Any]) -> RowRange:
    """Turn any mix of comparisons into one inclusive range."""
    if not settings:
        raise InvalidConfiguration(
            "Use one of: " + ", ".join(sorted(RANGE_SETTINGS))
        )

    lower = []
    upper = []

    for setting, value in settings.items():
        with within(setting):
            if setting == "between":
                if type(value) is not list or len(value) != 2:
                    raise InvalidConfiguration("Use two numbers, [low, high]")

                lower.append(count(value[0]))
                upper.append(count(value[1]))
                continue

            number = count(value)

        if setting in {"equals", "at_least"}:
            lower.append(number)
        if setting in {"equals", "at_most"}:
            upper.append(number)
        if setting == "more_than":
            lower.append(number + 1)
        if setting == "less_than":
            upper.append(number - 1)

    if len(lower) > 1 or len(upper) > 1:
        raise InvalidConfiguration("Set each limit only once")

    result = RowRange(
        lower[0] if lower else 0,
        upper[0] if upper else None,
    )

    if result.maximum is not None and result.maximum < result.minimum:
        raise InvalidConfiguration("No row count can match these limits")

    return result


def parse_rows(value: object) -> tuple[RowRange, RowRange | None]:
    settings = dict(fields(value, set(), RANGE_SETTINGS | {"usual"}))

    if "usual" not in settings:
        return row_range(settings), None

    with within("usual"):
        usual = row_range(fields(settings.pop("usual"), set(), RANGE_SETTINGS))

    return row_range(settings) if settings else RowRange(), usual


def parse_allowance(value: object) -> Allowance:
    if type(value) is str and re.fullmatch(
        r"[0-9]{1,3}(\.[0-9]{1,4})?%", value
    ):
        percent = Decimal(value[:-1])

        if percent <= 100:
            return Allowance(percent=percent)
    elif type(value) is int:
        return Allowance(count(value))

    raise InvalidConfiguration("Use a number of rows or a percentage like 1%")


def parse_field(name: object, value: object) -> FieldRule:
    if (
        type(name) is not str
        or not 1 <= len(name) <= 80
        or not name.isprintable()
    ):
        raise InvalidConfiguration("Use a field name of 1 to 80 characters")

    with within(name):
        settings = fields(
            {"type": value} if type(value) is str else value,
            {"type"},
            {"optional", "allow_bad"},
        )
        field_type = settings["type"]
        optional = settings.get("optional", False)

        if type(field_type) is not str or field_type not in FIELD_TYPES:
            raise InvalidConfiguration(
                "Use one of these types: " + ", ".join(FIELD_TYPES)
            )
        if type(optional) is not bool:
            raise InvalidConfiguration("optional must be true or false")

        with within("allow_bad"):
            allowance = parse_allowance(settings.get("allow_bad", 0))

    return FieldRule(name, field_type, optional, allowance)


def parse_format(value: object, file: str) -> FileFormat:
    if value is None:
        for name, file_format in FORMATS.items():
            if file.endswith(file_format.extensions):
                return file_format

        raise InvalidConfiguration(
            "Set format to one of: " + ", ".join(FORMATS)
        )
    if type(value) is not str or value not in FORMATS:
        raise InvalidConfiguration("Use one of: " + ", ".join(FORMATS))

    return FORMATS[value]


def parse(settings: dict[str, Any], file: str) -> ContentRules:
    """Read the rows, fields, and format settings of one expected file."""
    if not settings.keys() & {"rows", "fields"}:
        raise InvalidConfiguration("format needs rows, fields, or both")

    with within("format"):
        file_format = parse_format(settings.get("format"), file)

    # Without a row rule, an empty file would pass every field check.
    rows, usual = RowRange(1), None

    if "rows" in settings:
        with within("rows"):
            rows, usual = parse_rows(settings["rows"])

    raw_fields = settings.get("fields", {})

    with within("fields"):
        if type(raw_fields) is not dict or (
            "fields" in settings and not 1 <= len(raw_fields) <= MAX_FIELDS
        ):
            raise InvalidConfiguration(f"Name one to {MAX_FIELDS} fields")

        field_rules = tuple(
            parse_field(name, value) for name, value in raw_fields.items()
        )

    return ContentRules(
        file_format, rows, usual, field_rules, MappingProxyType(settings)
    )
