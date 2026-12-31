import csv
import io
import json
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from typing import NoReturn

MAX_BYTES = 20 * 1024 * 1024


class UnreadableFile(ValueError):
    """The file does not follow its configured format."""


@dataclass(frozen=True)
class Table:
    rows: Iterable[object]
    columns: frozenset[str] | None = None


@dataclass(frozen=True)
class FileFormat:
    name: str
    extensions: tuple[str, ...]
    typed: bool
    read: Callable[[str], Table]


def reject_constant(value: str) -> NoReturn:
    raise ValueError("Invalid JSON number")


def read_json(text: str) -> Table:
    value = json.loads(text, parse_constant=reject_constant)

    if type(value) is not list:
        raise UnreadableFile("Expected a JSON list")

    return Table(value)


def read_json_lines(text: str) -> Table:
    def rows() -> Iterator[object]:
        # Only a newline separates records; JSON text may hold other breaks.
        for line in io.StringIO(text, newline="\n"):
            if line.strip():
                yield json.loads(line, parse_constant=reject_constant)

    return Table(rows())


def read_csv(text: str) -> Table:
    # The default limit of 128 KiB would reject valid long values.
    csv.field_size_limit(MAX_BYTES)
    reader = csv.DictReader(io.StringIO(text, newline=""), strict=True)
    return Table(reader, frozenset(reader.fieldnames or ()))


FORMATS = {
    item.name: item
    for item in (
        FileFormat("json", (".json",), True, read_json),
        FileFormat("json_lines", (".jsonl", ".ndjson"), True, read_json_lines),
        FileFormat("csv", (".csv",), False, read_csv),
    )
}
