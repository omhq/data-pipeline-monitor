import json
from typing import Any

from collector.execution import Deadline
from connectors.approved import Approved, make_connector
from connectors.aws import Aws
from readers.base import Span

MINUTE = 60_000
PAGE = 1000


def span(start_ms: int, end_ms: int, seconds: float = 20) -> Span:
    return Span(start_ms, end_ms, Deadline(seconds))


def approved(python: bool = False, **items: dict[str, Any]) -> Approved:
    return Approved(
        {key: make_connector(value) for key, value in items.items()}, python
    )


def replace(found: Approved, name: str, fake: Aws) -> None:
    found.connectors = {**found.connectors, name: fake}


AWS = {
    "kind": "aws",
    "account_id": "111111111111",
    "region": "us-east-1",
    "authentication": {"source": "instance"},
    "log_groups": ["/app"],
}


class FakeLogs(Aws):
    """CloudWatch with made-up lines and short pages."""

    lines: list[tuple[int, str]]

    @classmethod
    def replace_in(
        cls, found: Approved, name: str, lines: list[tuple[int, Any]]
    ) -> FakeLogs:
        fake = cls(found.connectors[name].setting)
        fake.lines = [
            (at, item if type(item) is str else json.dumps(item))
            for at, item in lines
        ]
        replace(found, name, fake)
        return fake

    def request(
        self,
        service: str,
        operation: str,
        parameters: dict[str, Any],
        deadline: Deadline,
    ) -> dict[str, Any]:
        first = int(parameters.get("nextToken", 0))
        # Like CloudWatch, the end time is included.
        found = [
            {"eventId": f"e{at}-{position}", "timestamp": at, "message": text}
            for position, (at, text) in enumerate(self.lines)
            if parameters["startTime"] <= at <= parameters["endTime"]
        ]
        last = first + min(parameters["limit"], PAGE)
        answer: dict[str, Any] = {"events": found[first:last]}

        if last < len(found):
            answer["nextToken"] = str(last)

        return answer
