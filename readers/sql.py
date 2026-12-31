import re
from collections.abc import Iterator

from connectors.approved import Approved
from connectors.database import Database, check_query
from engine.records import Record
from observations.configuration import InvalidConfiguration
from observations.settings import Setting, text

from .base import Reader, Span, id_setting, row_records, time_setting
from .times import iso

PLACE = re.compile(r"(?<![:\w]):(start|end)\b")


class Sql(Reader):
    """Rows from a query. Every row becomes a record."""

    name = "sql"
    purpose = (
        "Run a query on a database. Every row becomes a record, with its "
        "columns as fields."
    )
    connector_type = Database
    main = Setting(
        "sql",
        "One SELECT. Use :start and :end to read only that time. :start is "
        "included and :end is not. Snowflake column names arrive in lower "
        "case.",
        text,
        "SELECT id, status, updated_at FROM orders "
        "WHERE updated_at >= :start AND updated_at < :end",
    )
    settings = (time_setting("updated_at"), id_setting("order_id"))
    # A query can cost money and keep a warehouse awake.
    every = "5m"
    delay = "5m"

    def prepare(self, approved: Approved) -> None:
        query = self.setting["sql"].strip()
        check_query(query)

        if set(PLACE.findall(query)) != {"start", "end"}:
            raise InvalidConfiguration("A query must use :start and :end")

        self.statement = PLACE.sub("?", query)
        self.places = PLACE.findall(query)

    def read(self, span: Span) -> Iterator[Record]:
        assert isinstance(self.connector, Database)
        times = {"start": iso(span.start_ms), "end": iso(span.end_ms)}
        rows = self.connector.query(
            self.statement,
            [times[place] for place in self.places],
            span.deadline,
        )
        yield from row_records(rows, self.setting, span)
