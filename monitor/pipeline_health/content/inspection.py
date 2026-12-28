import csv
from dataclasses import dataclass
from typing import Any

from .files import Table, UnreadableFile
from .rules import ContentRules, FieldRule
from .values import FIELD_TYPES, is_missing


@dataclass
class FieldCount:
    """Bad rows seen for one field. Values never leave this package."""

    missing: int = 0
    wrong_type: int = 0
    first_bad_row: int | None = None


@dataclass(frozen=True)
class Finding:
    """What a file holds. Problems are bad; unusual is only a warning."""

    rows: int | None
    problems: tuple[str, ...]
    unusual: tuple[str, ...] = ()
    fields: tuple[tuple[str, FieldCount], ...] = ()

    def describe(self) -> dict[str, Any]:
        return {
            "rows": self.rows,
            "problems": list(self.problems),
            "unusual": list(self.unusual),
            "fields": {
                name: {
                    "missing": counted.missing,
                    "wrong_type": counted.wrong_type,
                    "first_bad_row": counted.first_bad_row,
                }
                for name, counted in self.fields
                if counted.first_bad_row is not None
            },
        }


def rows_text(rows: int) -> str:
    return "1 row" if rows == 1 else f"{rows:,} rows"


def field_problem(
    rule: FieldRule, counted: FieldCount, rows: int
) -> str | None:
    bad = counted.missing + counted.wrong_type

    if rule.allowance.covers(bad, rows):
        return None

    details = []

    if counted.missing:
        details.append(f"missing in {counted.missing:,}")
    if counted.wrong_type:
        kind = rule.type.replace("_", " ")
        details.append(f"not a valid {kind} in {counted.wrong_type:,}")

    return (
        f"{rule.name} is {' and '.join(details)} of {rows_text(rows)}, "
        f"first in row {counted.first_bad_row:,}"
    )


def count_rows(table: Table, rules: ContentRules) -> Finding:
    counts = {rule.name: FieldCount() for rule in rules.fields}
    absent = {
        rule.name
        for rule in rules.fields
        if table.columns is not None and rule.name not in table.columns
    }
    checked = [rule for rule in rules.fields if rule.name not in absent]
    rows = 0
    not_records = 0

    for rows, row in enumerate(table.rows, 1):
        if not checked:
            continue
        if type(row) is not dict:
            not_records += 1
            continue

        for rule in checked:
            value = row.get(rule.name)
            counted = counts[rule.name]

            if is_missing(value):
                if rule.optional:
                    continue

                counted.missing += 1
            elif FIELD_TYPES[rule.type](value, typed=rules.format.typed):
                continue
            else:
                counted.wrong_type += 1

            if counted.first_bad_row is None:
                counted.first_bad_row = rows

    problems = []

    if not rules.rows.contains(rows):
        problems.append(
            f"found {rows_text(rows)}, expected {rules.rows.describe()}"
        )
    if not_records:
        problems.append(
            f"{not_records:,} of {rows_text(rows)} without named fields"
        )

    for rule in rules.fields:
        if rule.name in absent:
            if not rule.optional:
                problems.append(f"column {rule.name} is missing")

            continue

        problem = field_problem(rule, counts[rule.name], rows)

        if problem is not None:
            problems.append(problem)

    unusual = (
        (f"found {rows_text(rows)}, usually {rules.usual.describe()}",)
        if rules.usual is not None and not rules.usual.contains(rows)
        else ()
    )
    return Finding(rows, tuple(problems), unusual, tuple(counts.items()))


def inspect(body: bytes, rules: ContentRules) -> Finding:
    """Check one file. A file that cannot be parsed is itself a problem."""
    try:
        text = body.decode("utf-8-sig")
        return count_rows(rules.format.read(text), rules)
    except UnreadableFile, UnicodeError, ValueError, RecursionError, csv.Error:
        name = rules.format.name.replace("_", " ")
        return Finding(None, (f"the file is not valid {name}",))
