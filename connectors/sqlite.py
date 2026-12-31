import sqlite3
import time
from collections.abc import Iterator, Sequence
from contextlib import closing
from pathlib import Path
from typing import Any

from collector.execution import Deadline
from observations.settings import Setting, text

from .database import Database
from .errors import ReadError, TooMuch


class Sqlite(Database):
    """A local SQLite file, which is opened as read only."""

    kind = "sqlite"
    settings = (
        Setting("path", "The database file.", text, "/data/app.sqlite3"),
    )

    def allows(self) -> dict[str, Any]:
        return {"path": self.setting["path"]}

    def query(
        self, statement: str, values: Sequence[object], deadline: Deadline
    ) -> Iterator[dict[str, Any]]:
        path = Path(self.setting["path"]).absolute()

        try:
            with closing(
                sqlite3.connect(
                    f"{path.as_uri()}?mode=ro", uri=True, timeout=5
                )
            ) as database:
                database.row_factory = sqlite3.Row
                database.set_progress_handler(
                    lambda: deadline.end <= time.monotonic(), 10_000
                )

                for row in database.execute(statement, tuple(values)):
                    yield dict(row)
        except sqlite3.OperationalError as error:
            if "interrupted" in str(error):
                raise TooMuch("query_too_slow") from None

            raise ReadError("query_failed", str(error)) from None
        except sqlite3.Error as error:
            raise ReadError("query_failed", str(error)) from None
