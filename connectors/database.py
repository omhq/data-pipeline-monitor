import re
from abc import abstractmethod
from collections.abc import Iterator, Sequence
from itertools import islice
from typing import Any

from collector.execution import Deadline
from observations.configuration import InvalidConfiguration

from .base import Connector
from .errors import ReadError, TooMuch

# Code gets its answer in one piece, so this keeps it in memory.
MAX_ANSWER_ROWS = 50_000


def check_query(statement: str) -> None:
    """Catch mistakes. A login that can only read is the real protection."""
    if not re.match(r"\s*(select|with)\b", statement, re.IGNORECASE):
        raise InvalidConfiguration("A query must start with SELECT or WITH")
    if ";" in statement:
        raise InvalidConfiguration("Use one query, without a semicolon")


class Database(Connector):
    """Anything that answers SQL. Give it a login that can only read."""

    methods = ("sql",)

    @abstractmethod
    def query(
        self, statement: str, values: Sequence[object], deadline: Deadline
    ) -> Iterator[dict[str, Any]]:
        """Return every row by column name. Each ? takes the next value."""

    def ask(
        self, method: str, arguments: list[Any], deadline: Deadline
    ) -> Any:
        if method != "sql":
            return super().ask(method, arguments, deadline)

        statement, values = arguments

        try:
            check_query(statement)
        except InvalidConfiguration as error:
            raise ReadError("refused", str(error)) from None

        rows = list(
            islice(
                self.query(statement, values, deadline), MAX_ANSWER_ROWS + 1
            )
        )

        if len(rows) > MAX_ANSWER_ROWS:
            raise TooMuch("too_many_rows", "Ask for fewer rows, or a total")

        return rows
