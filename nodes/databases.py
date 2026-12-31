import gzip
import http.client
import json
import re
import sqlite3
import time
from collections.abc import Iterator, Mapping
from contextlib import closing
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Protocol

from collector.execution import Deadline
from observations.configuration import InvalidConfiguration

from .connections import MAX_RESPONSE_BYTES, Database, DatabaseConnection
from .errors import NodeError, TooMuch
from .settings import Setting, text

EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


class SqliteDatabase:
    """Read a local SQLite file, which is opened as read only."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def query(
        self, statement: str, values: list[str], deadline: Deadline
    ) -> Iterator[dict[str, Any]]:
        address = f"{self.path.absolute().as_uri()}?mode=ro"

        try:
            with closing(
                sqlite3.connect(address, uri=True, timeout=5)
            ) as database:
                database.row_factory = sqlite3.Row
                database.set_progress_handler(
                    lambda: deadline.end <= time.monotonic(), 10_000
                )

                for row in database.execute(statement, values):
                    yield dict(row)
        except sqlite3.OperationalError as error:
            if "interrupted" in str(error):
                raise TooMuch("query_too_slow") from None

            raise NodeError("query_failed", str(error)) from None
        except sqlite3.Error as error:
            raise NodeError("query_failed", str(error)) from None


class Sqlite(DatabaseConnection):
    kind = "sqlite"
    settings = (
        Setting("path", "The database file.", text, "/data/app.sqlite3"),
    )

    def allows(self) -> dict[str, Any]:
        return {"path": self.setting["path"]}

    def database(self) -> Database:
        return SqliteDatabase(Path(self.setting["path"]))


class Send(Protocol):
    """Send one HTTPS request. Tests replace this."""

    def __call__(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None,
        deadline: Deadline,
    ) -> tuple[int, dict[str, Any]]: ...


class SnowflakeHttp:
    """Talk to Snowflake's SQL API with a programmatic access token."""

    def __init__(self, host: str, token_file: Path) -> None:
        self.host = host
        self.token_file = token_file

    def __call__(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None,
        deadline: Deadline,
    ) -> tuple[int, dict[str, Any]]:
        try:
            # Read every time, so that a new token needs no restart.
            token = self.token_file.read_text().strip()
        except OSError:
            raise NodeError("token_unavailable") from None

        connection = http.client.HTTPSConnection(
            self.host, timeout=min(deadline.remaining(), 60)
        )

        try:
            connection.request(
                method,
                path,
                None if body is None else json.dumps(body),
                {
                    "Authorization": f"Bearer {token}",
                    "X-Snowflake-Authorization-Token-Type": (
                        "PROGRAMMATIC_ACCESS_TOKEN"
                    ),
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                    "User-Agent": "data-pipeline-monitor/1",
                },
            )
            response = connection.getresponse()
            return response.status, read_body(response)
        except OSError, http.client.HTTPException, ValueError:
            raise NodeError("snowflake_unavailable") from None
        finally:
            connection.close()


def read_body(response: http.client.HTTPResponse) -> dict[str, Any]:
    content = response.read(MAX_RESPONSE_BYTES + 1)

    if len(content) > MAX_RESPONSE_BYTES:
        raise TooMuch("response_too_large")
    if response.getheader("Content-Encoding") == "gzip":
        content = gzip.decompress(content)

    value = json.loads(content or b"{}")
    return value if type(value) is dict else {"data": value}


class SnowflakeDatabase:
    """Run one query, wait for it, and read every part of its answer."""

    def __init__(self, settings: Mapping[str, Any], send: Send) -> None:
        self.context = {
            key: settings[key] for key in ("role", "warehouse", "database")
        }
        self.send = send

    def query(
        self, statement: str, values: list[str], deadline: Deadline
    ) -> Iterator[dict[str, Any]]:
        status, answer = self.send(
            "POST",
            "/api/v2/statements",
            {
                "statement": statement,
                "timeout": max(1, int(deadline.remaining())),
                "bindings": {
                    str(position): {"type": "TEXT", "value": value}
                    for position, value in enumerate(values, 1)
                },
                "parameters": {"timezone": "UTC"},
                **self.context,
            },
            deadline,
        )
        address = f"/api/v2/statements/{answer.get('statementHandle')}"

        while status == 202:
            if deadline.end - time.monotonic() < 5:
                self.send("POST", f"{address}/cancel", None, deadline)
                raise TooMuch("query_too_slow")

            time.sleep(1)
            status, answer = self.send("GET", address, None, deadline)

        self.require(status, answer)
        shape = answer.get("resultSetMetaData")

        if type(shape) is not dict or answer.get("code") == "391908":
            raise TooMuch("response_too_large")

        columns = shape["rowType"]
        yield from decode(columns, answer["data"])

        for part in range(1, len(shape.get("partitionInfo", []))):
            status, answer = self.send(
                "GET", f"{address}?partition={part}", None, deadline
            )
            self.require(status, answer)
            yield from decode(columns, answer["data"])

    @staticmethod
    def require(status: int, answer: dict[str, Any]) -> None:
        if status == 200:
            return
        if status == 408:
            raise TooMuch("query_too_slow")

        codes = {401: "access_denied", 403: "access_denied", 429: "throttled"}
        # Snowflake's message can quote values from a table. Its codes can't.
        raise NodeError(
            codes.get(status, "query_failed"),
            f"Snowflake code {str(answer.get('code'))[:16]}, "
            f"SQL state {str(answer.get('sqlState'))[:16]}",
        )


def decode(
    columns: list[dict[str, Any]], rows: list[list[str | None]]
) -> Iterator[dict[str, Any]]:
    names = [column["name"].lower() for column in columns]
    kinds = [column["type"].lower() for column in columns]

    for row in rows:
        yield {
            name: None if value is None else decode_value(kind, value)
            for name, kind, value in zip(names, kinds, row, strict=True)
        }


def decode_value(kind: str, value: str) -> Any:
    """Turn Snowflake's text back into a plain value."""
    if kind == "boolean":
        return value == "true"
    if kind == "date":
        return (EPOCH + timedelta(days=int(value))).date().isoformat()
    if kind.startswith("timestamp"):
        seconds = Decimal(value.split(" ")[0])

        # The docs show both seconds with decimals and whole nanoseconds.
        if "." not in value:
            seconds /= 10**9 if abs(seconds) > 10**14 else 1

        moment = EPOCH + timedelta(microseconds=int(seconds * 10**6))
        return moment.isoformat().replace("+00:00", "Z")
    if kind in ("variant", "object", "array"):
        try:
            return json.loads(value)
        except ValueError:
            return value

    return value


class Snowflake(DatabaseConnection):
    kind = "snowflake"
    settings = (
        Setting(
            "account",
            "The account identifier, as in the Snowflake address.",
            text,
            "myorg-myaccount",
        ),
        Setting(
            "token_file",
            "A file that holds a programmatic access token.",
            text,
            "/config/snowflake-token",
        ),
        Setting("role", "A role that can only read.", text, "MONITOR"),
        Setting("warehouse", "The warehouse to use.", text, "MONITOR_WH"),
        Setting("database", "The database to start in.", text, "ANALYTICS"),
    )

    def __init__(self, settings: Mapping[str, Any]) -> None:
        super().__init__(settings)

        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", settings["account"]):
            raise InvalidConfiguration("Check account")

        self.send: Send = SnowflakeHttp(
            f"{settings['account']}.snowflakecomputing.com",
            Path(settings["token_file"]),
        )

    def allows(self) -> dict[str, Any]:
        return {
            key: self.setting[key] for key in ("role", "warehouse", "database")
        }

    def database(self) -> Database:
        return SnowflakeDatabase(self.setting, self.send)
