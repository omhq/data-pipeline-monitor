import json
from collections.abc import Iterator
from typing import Any

from engine.records import Record
from observations.configuration import InvalidConfiguration

from .base import Node, Span
from .connections import Aws
from .errors import NodeError, TooMuch
from .settings import Setting, text, text_or_empty

PAGE_EVENTS = 1000


class CloudWatchLogs(Node):
    """Log lines. A line that holds JSON becomes its fields."""

    name = "cloudwatch_logs"
    purpose = (
        "Read an AWS CloudWatch log group. A JSON line becomes fields. Any "
        "other line becomes one field called message."
    )
    connection_type = Aws
    settings = (
        Setting("log_group", "The log group to read.", text, "/app/worker"),
        Setting(
            "filter",
            "A CloudWatch filter pattern, to read only some lines.",
            text_or_empty,
            '{ $.event = "file_stage" }',
            "",
        ),
    )
    delay = "2m"

    def prepare(self) -> None:
        assert isinstance(self.connection, Aws)
        allowed = self.connection.setting["log_groups"]

        if self.setting["log_group"] not in allowed:
            raise InvalidConfiguration(
                f"This connection allows {', '.join(allowed) or 'no'} "
                "log groups"
            )

    def read(self, span: Span) -> Iterator[Record]:
        token = None
        size = PAGE_EVENTS

        while True:
            try:
                page = self.page(span, size, token)
            except TooMuch:
                # One line can be a megabyte, so ask for fewer of them.
                if size == 1:
                    raise

                size = max(1, size // 10)
                continue

            for event in page.get("events", []):
                yield record_of(event)

            following = page.get("nextToken")

            if following is None:
                return
            if following == token:
                raise NodeError("invalid_aws_response")

            token = following

    def page(self, span: Span, size: int, token: str | None) -> dict[str, Any]:
        assert isinstance(self.connection, Aws)
        arguments = [
            f"--log-group-name={self.setting['log_group']}",
            f"--start-time={span.start_ms}",
            f"--end-time={span.end_ms}",
            f"--limit={size}",
        ]

        if self.setting["filter"]:
            arguments.append(f"--filter-pattern={self.setting['filter']}")
        if token is not None:
            arguments.append(f"--next-token={token}")

        return self.connection.call(
            "logs", "filter-log-events", arguments, span.deadline
        )


def record_of(event: dict[str, Any]) -> Record:
    try:
        identifier = event["eventId"]
        moment = event["timestamp"]
        message = event["message"]
    except KeyError:
        raise NodeError("invalid_aws_response") from None

    try:
        found = json.loads(message)
    except ValueError, RecursionError:
        found = None

    return Record(
        identifier,
        moment,
        found if type(found) is dict else {"message": message},
    )
