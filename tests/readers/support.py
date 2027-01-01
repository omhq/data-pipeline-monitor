import json
from typing import Any

from collector.execution import Deadline
from connectors.approved import Approved
from connectors.aws import Aws
from connectors.errors import TooMuch
from readers.base import Span

MINUTE = 60_000


def span(start_ms: int, end_ms: int, seconds: float = 20) -> Span:
    return Span(start_ms, end_ms, Deadline(seconds))


def approved(
    code: dict[str, Any] | None = None, **items: dict[str, Any]
) -> Approved:
    return Approved.parse(items, code)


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
    """CloudWatch with made-up lines, pages, and a limit on size."""

    lines: list[tuple[int, str]]
    largest_page = 1_000_000
    fail_once = ""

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

    def call(
        self,
        service: str,
        operation: str,
        arguments: list[str],
        deadline: Deadline,
    ) -> dict[str, Any]:
        given = dict(item[2:].split("=", 1) for item in arguments)
        first = int(given.get("next-token", 0))
        # Like CloudWatch, the end time is included.
        found = [
            {"eventId": f"e{at}-{position}", "timestamp": at, "message": text}
            for position, (at, text) in enumerate(self.lines)
            if int(given["start-time"]) <= at <= int(given["end-time"])
        ]
        last = first + int(given["limit"])
        page = found[first:last]

        if sum(len(item["message"]) for item in page) > self.largest_page:
            raise TooMuch("upstream_response_too_large")

        answer: dict[str, Any] = {"events": page}

        if last < len(found):
            answer["nextToken"] = str(last)

        return answer
