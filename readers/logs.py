import json
from collections.abc import Iterator
from typing import Any

from connectors.approved import Approved
from connectors.aws import Aws
from connectors.errors import ReadError
from engine.records import Record
from observations.configuration import InvalidConfiguration
from observations.settings import Setting, text, text_or_empty

from .base import Reader, Span

PAGE_EVENTS = 10_000  # The most that AWS allows.


class CloudWatchLogs(Reader):
    """Log lines. A line that holds JSON becomes its fields."""

    name = "cloudwatch_logs"
    purpose = (
        "Read an AWS CloudWatch log group. A JSON line becomes fields. Any "
        "other line becomes one field called message."
    )
    connector_type = Aws
    main = Setting(
        "cloudwatch_logs", "The log group to read.", text, "/app/worker"
    )
    settings = (
        Setting(
            "filter",
            "A CloudWatch filter pattern, to read only some lines.",
            text_or_empty,
            '{ $.event = "file_stage" }',
            "",
        ),
    )
    delay = "2m"

    def prepare(self, approved: Approved) -> None:
        assert isinstance(self.connector, Aws)
        allowed = self.connector.setting["log_groups"]

        if self.setting["cloudwatch_logs"] not in allowed:
            raise InvalidConfiguration(
                f"This connector allows {', '.join(allowed) or 'no'} "
                "log groups"
            )

    def read(self, span: Span) -> Iterator[Record]:
        assert isinstance(self.connector, Aws)
        parameters: dict[str, Any] = {
            "logGroupName": self.setting["cloudwatch_logs"],
            "startTime": span.start_ms,
            "endTime": span.end_ms,
            "limit": PAGE_EVENTS,
        }

        if self.setting["filter"]:
            parameters["filterPattern"] = self.setting["filter"]

        while True:
            page = self.connector.request(
                "logs", "filter_log_events", parameters, span.deadline
            )

            for event in page.get("events", []):
                yield record_of(event)

            following = page.get("nextToken")

            if following is None:
                return
            if following == parameters.get("nextToken"):
                raise ReadError("invalid_aws_response")

            parameters["nextToken"] = following


def record_of(event: dict[str, Any]) -> Record:
    try:
        identifier = event["eventId"]
        moment = event["timestamp"]
        message = event["message"]
    except KeyError:
        raise ReadError("invalid_aws_response") from None

    try:
        found = json.loads(message)
    except ValueError, RecursionError:
        found = None

    return Record(
        identifier,
        moment,
        found if type(found) is dict else {"message": message},
    )
