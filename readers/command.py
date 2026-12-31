import re
from collections.abc import Iterator
from typing import Any

from connectors.approved import Approved
from connectors.command_line import CommandLine
from connectors.errors import ReadError
from engine.records import Record
from observations.settings import Setting, text, text_or_empty

from .base import Reader, Span, id_setting, row_records, time_setting
from .times import iso

PLACE = re.compile(r"(?<![:\w]):(start_ms|end_ms|start|end)\b")


class Command(Reader):
    """The answer of a command, such as one of the AWS CLI."""

    name = "command"
    purpose = (
        "Run a command of a connector's command line, such as the AWS CLI, "
        "without a shell. The connector lists which commands are allowed. "
        "Use it for anything that has no reader of its own."
    )
    connector_type = CommandLine
    main = Setting(
        "command",
        "The command. Write :start and :end where it needs the time to read, "
        "or :start_ms and :end_ms for milliseconds.",
        text,
        "cloudwatch get-metric-statistics --namespace AWS/SQS "
        "--metric-name NumberOfMessagesSent "
        "--dimensions Name=QueueName,Value=orders "
        "--start-time :start --end-time :end --period 3600 --statistics Sum",
    )
    settings = (
        Setting(
            "records",
            "The field that holds the list of records. Without it, the whole "
            "answer is one record.",
            text_or_empty,
            "Datapoints",
            "",
        ),
        time_setting("Timestamp"),
        id_setting("Timestamp"),
    )
    every = "1m"

    def prepare(self, approved: Approved) -> None:
        assert isinstance(self.connector, CommandLine)
        self.connector.check_command(self.setting["command"])

    def read(self, span: Span) -> Iterator[Record]:
        yield from row_records(self.rows(span), self.setting, span)

    def rows(self, span: Span) -> Iterator[dict[str, Any]]:
        assert isinstance(self.connector, CommandLine)
        times = {
            "start": iso(span.start_ms),
            "end": iso(span.end_ms),
            "start_ms": str(span.start_ms),
            "end_ms": str(span.end_ms),
        }
        found: Any = self.connector.command(
            PLACE.sub(lambda place: times[place[1]], self.setting["command"]),
            span.deadline,
        )

        for part in filter(None, self.setting["records"].split(".")):
            found = found.get(part) if type(found) is dict else None

        if type(found) is dict:
            found = [found]
        if type(found) is not list or any(
            type(row) is not dict for row in found
        ):
            raise ReadError(
                "no_records",
                f"{self.setting['records'] or 'The answer'} is not a list of "
                "records",
            )

        yield from found
