from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from collector.execution import Deadline
from connectors.approved import Approved
from connectors.aws import Aws
from connectors.errors import ReadError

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
    listed: list[str]

    @classmethod
    def replace_in(cls, found: Approved, name: str) -> FakeFiles:
        fake = cls(found.connectors[name].setting)
        fake.files = {}
        fake.opened = []
        fake.listed = []
        replace(found, name, fake)
        return fake

    def store(
        self, key: str, at_ms: int, body: str = "", *, archived: bool = False
    ) -> None:
        etag = f'"{at_ms}"'
        self.files[key] = Stored(at_ms, body.encode(), etag, archived)

    def request(
        self,
        service: str,
        operation: str,
        parameters: dict[str, Any],
        deadline: Deadline,
    ) -> dict[str, Any]:
        return self.list_page(parameters)

    def read_file(
        self, bucket: str, key: str, etag: str, deadline: Deadline
    ) -> bytes:
        found = self.files[key]

        if found.archived:
            raise ReadError("archived")
        if found.etag != etag:
            raise ReadError("aws_failure")

        self.opened.append(key)
        return found.body

    def list_page(self, given: dict[str, Any]) -> dict[str, Any]:
        prefix = given["Prefix"]
        self.listed.append(prefix)
        keys = [
            key
            for key in sorted(self.files)
            if key.startswith(prefix)
            and not ("Delimiter" in given and "/" in key[len(prefix) :])
        ]
        first = int(given.get("ContinuationToken", 0))
        last = first + PAGE
        page: dict[str, Any] = {
            "IsTruncated": last < len(keys),
            "Contents": [
                {
                    "Key": key,
                    "Size": len(self.files[key].body),
                    "ETag": self.files[key].etag,
                    "LastModified": datetime.fromtimestamp(
                        self.files[key].at_ms / 1000, UTC
                    ),
                }
                for key in keys[first:last]
            ],
        }

        if last < len(keys):
            page["NextContinuationToken"] = str(last)

        return page
