import re
from collections.abc import Iterator

from engine.records import Record
from observations.configuration import InvalidConfiguration

from .base import Node, Span, row_record
from .connections import DatabaseConnection
from .settings import Setting, text, texts
from .times import iso

PLACE = re.compile(r"(?<![:\w]):(start|end)\b")


class Sql(Node):
    """Rows from a query. Every row becomes a record."""

    name = "sql"
    purpose = (
        "Run a query on a database. Every row becomes a record, with its "
        "columns as fields."
    )
    connection_type = DatabaseConnection
    settings = (
        Setting(
            "query",
            "One SELECT. Use :start and :end to read only that time. :start "
            "is included and :end is not. Snowflake column names arrive in "
            "lower case.",
            text,
            "SELECT id, status, updated_at FROM orders "
            "WHERE updated_at >= :start AND updated_at < :end",
        ),
        Setting(
            "time", "The column that says when.", text, "updated_at", "time"
        ),
        Setting(
            "id",
            "Columns that tell rows apart. Leave out to use the whole row.",
            texts,
            ["id"],
            (),
        ),
    )
    # A query can cost money and keep a warehouse awake.
    every = "5m"
    delay = "5m"

    def prepare(self) -> None:
        query = self.setting["query"].strip()

        # A read-only login is the real protection. This catches mistakes.
        if not re.match(r"(select|with)\b", query, re.IGNORECASE):
            raise InvalidConfiguration("query must start with SELECT or WITH")
        if ";" in query:
            raise InvalidConfiguration("Use one query, without a semicolon")
        if set(PLACE.findall(query)) != {"start", "end"}:
            raise InvalidConfiguration("query must use :start and :end")

        self.statement = PLACE.sub("?", query)
        self.places = PLACE.findall(query)

    def read(self, span: Span) -> Iterator[Record]:
        assert isinstance(self.connection, DatabaseConnection)
        times = {"start": iso(span.start_ms), "end": iso(span.end_ms)}

        for row in self.connection.database().query(
            self.statement,
            [times[place] for place in self.places],
            span.deadline,
        ):
            yield row_record(row, self.setting["id"], self.setting["time"])
