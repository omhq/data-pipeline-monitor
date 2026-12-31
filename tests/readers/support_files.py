from dataclasses import dataclass
from pathlib import Path
from typing import Any

from collector.execution import Deadline
from connectors.approved import Approved
from connectors.aws import Aws
from connectors.errors import ReadError
from readers.times import iso

from .support import replace

PAGE = 2


@dataclass
class Stored:
    at_ms: int
    body: bytes
    etag: str
    archived: bool = False


class FakeFiles(Aws):
    """S3 with made-up files and very short pages."""

    files: dict[str, Stored]
    opened: list[str]

    @classmethod
    def replace_in(cls, found: Approved, name: str) -> FakeFiles:
        fake = cls(found.connectors[name].setting)
        fake.files = {}
        fake.opened = []
        replace(found, name, fake)
        return fake

    def store(
        self, key: str, at_ms: int, body: str = "", *, archived: bool = False
    ) -> None:
        etag = f'"{at_ms}"'
        self.files[key] = Stored(at_ms, body.encode(), etag, archived)

    def call(
        self,
        service: str,
        operation: str,
        arguments: list[str],
        deadline: Deadline,
    ) -> dict[str, Any]:
        given = dict(
            item[2:].split("=", 1) for item in arguments if item[:2] == "--"
        )

        if operation == "list-objects-v2":
            return self.list_page(given)

        found = self.files[given["key"]]

        if found.archived:
            raise ReadError("archived")
        if found.etag != given["if-match"]:
            raise ReadError("aws_failure")

        self.opened.append(given["key"])
        Path(arguments[-1]).write_bytes(found.body)
        return {}

    def list_page(self, given: dict[str, str]) -> dict[str, Any]:
        prefix = given["prefix"]
        keys = [
            key
            for key in sorted(self.files)
            if key.startswith(prefix)
            and not ("delimiter" in given and "/" in key[len(prefix) :])
        ]
        first = int(given.get("continuation-token", 0))
        last = first + PAGE
        page: dict[str, Any] = {
            "IsTruncated": last < len(keys),
            "Contents": [
                {
                    "Key": key,
                    "Size": len(self.files[key].body),
                    "ETag": self.files[key].etag,
                    "LastModified": iso(self.files[key].at_ms),
                }
                for key in keys[first:last]
            ],
        }

        if last < len(keys):
            page["NextContinuationToken"] = str(last)

        return page
