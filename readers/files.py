import json
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

from connectors.approved import Approved
from connectors.aws import Aws
from connectors.aws_session import CONNECTIONS
from connectors.errors import ReadError
from engine.records import Record
from observations.configuration import InvalidConfiguration, within
from observations.content import inspection, rules
from observations.content.files import FORMATS, MAX_BYTES
from observations.settings import (
    Setting,
    anything_named,
    choice,
    milliseconds,
    text,
)

from .base import Reader, Span
from .file_names import FileName
from .parallel import in_parallel
from .times import time_ms

PAGE_FILES = 1000
LISTINGS_AT_ONCE = 8
# Opened files take about six times their size in memory.
OPEN_BYTES = 40 * 1024 * 1024
REMEMBERED = 20_000
OWN_FIELDS = {"key", "size", "rows", "problem", "unopened"}


@dataclass(frozen=True)
class Found:
    """A file in the listing that was written in the time to read."""

    key: str
    size: int
    etag: str
    moment_ms: int
    places: dict[str, str]

    @property
    def identifier(self) -> str:
        return json.dumps([self.key, self.etag, self.moment_ms])


class S3Files(Reader):
    """Files in a bucket. A file that is replaced becomes a new record."""

    name = "s3_files"
    purpose = (
        "Find files in an Amazon S3 folder, by when they were written. Each "
        "one becomes a record with key, size, and the parts of its name. It "
        "can also open them to count rows and check columns. Every look "
        "lists the whole folder, unless the name has a date in it. Use a "
        "date for more than some thousands of files."
    )
    connector_type = Aws
    main = Setting(
        "s3_files",
        "The bucket and the name of the files. A place in braces matches any "
        "text without a slash, and becomes a field. The first place can be a "
        "date in UTC, made of %Y, %m, %d, and %H. Then only recent dates are "
        "listed, which is much faster.",
        text,
        "my-bucket/orders/{day:%Y-%m-%d}/{order_id}.json",
    )
    settings = (
        Setting(
            "open",
            "Open each file as json, json_lines, or csv. This adds rows, and "
            "problem, which is empty when nothing is wrong.",
            choice("", *FORMATS),
            "json",
            "",
        ),
        Setting(
            "columns",
            "What each column must hold: "
            + ", ".join(rules.FIELD_TYPES)
            + ". Add optional or allow_bad for exceptions.",
            anything_named,
            {
                "order_id": "text",
                "email": {"type": "text", "allow_bad": "1%"},
                "coupon": {"type": "text", "optional": True},
            },
            {},
        ),
        Setting(
            "written_within",
            "For a name with a date: how long after the start of that date a "
            "file can still be written. Later ones are not seen.",
            milliseconds(3600, 31 * 86400),
            "2h",
            "48h",
        ),
    )
    every = "1m"

    def prepare(self, approved: Approved) -> None:
        assert isinstance(self.connector, Aws)
        self.bucket, slash, template = self.setting["s3_files"].partition("/")

        if not slash or "{" in self.bucket:
            raise InvalidConfiguration("Start with the bucket and a slash")

        self.file = FileName(template, OWN_FIELDS)
        place = f"{self.bucket}/{self.file.start}"
        allowed = self.connector.setting["folders"]

        if not place.startswith(allowed):
            raise InvalidConfiguration(
                f"This connector allows {', '.join(allowed) or 'no folders'}"
            )

        columns = self.setting["columns"]
        self.rules = None
        # What was found in each file, so that none is opened twice.
        self.described: dict[str, dict[str, Any]] = {}

        if self.setting["open"]:
            checked = {"rows": {"at_least": 0}, "format": self.setting["open"]}

            if columns:
                checked["fields"] = columns

            with within("columns"):
                self.rules = rules.parse(checked, template)
        elif columns:
            raise InvalidConfiguration("columns needs open")

    def read(self, span: Span) -> Iterator[Record]:
        found = self.find_files(span)

        def describe(item: Found) -> dict[str, Any]:
            return self.contents(item, span)

        contents = in_parallel(
            describe,
            found,
            CONNECTIONS,
            lambda item: min(item.size, MAX_BYTES),
            OPEN_BYTES,
        )

        for item, described in zip(found, contents):
            yield Record(
                item.identifier,
                item.moment_ms,
                {
                    **item.places,
                    "key": item.key,
                    "size": item.size,
                    **described,
                },
            )

        # Keep the newest. A file is read again until its time has settled.
        for old in list(self.described)[:-REMEMBERED]:
            del self.described[old]

    def find_files(self, span: Span) -> list[Found]:
        """List the files written in this time, without opening them."""
        starts = self.file.starts(
            max(0, span.start_ms - self.setting["written_within"]),
            span.end_ms,
        )
        return [
            item
            for listed in in_parallel(
                lambda start: list(self.list_files(start, span)),
                starts,
                LISTINGS_AT_ONCE,
            )
            for item in listed
        ]

    def list_files(self, start: str, span: Span) -> Iterator[Found]:
        assert isinstance(self.connector, Aws)
        parameters: dict[str, Any] = {
            "Bucket": self.bucket,
            "Prefix": start,
            "MaxKeys": PAGE_FILES,
        }

        if self.file.one_folder:
            parameters["Delimiter"] = "/"

        while True:
            page = self.connector.request(
                "s3", "list_objects_v2", parameters, span.deadline
            )

            for item in page.get("Contents", []):
                found = self.found(item)

                if found is not None and span.includes(found.moment_ms):
                    yield found

            more = page.get("IsTruncated")

            if more is False:
                return

            following = page.get("NextContinuationToken")

            # Anything unclear must not pass for the end of the list.
            if (
                more is not True
                or not following
                or following == parameters.get("ContinuationToken")
            ):
                raise ReadError("invalid_aws_response")

            parameters["ContinuationToken"] = following

    def found(self, item: dict[str, Any]) -> Found | None:
        try:
            key, size, etag = item["Key"], item["Size"], item["ETag"]
            moment = time_ms(item["LastModified"])
        except KeyError:
            raise ReadError("invalid_aws_response") from None

        if moment is None:
            raise ReadError("invalid_aws_response")

        places = self.file.read(key)
        return (
            None if places is None else Found(key, size, etag, moment, places)
        )

    def contents(self, item: Found, span: Span) -> dict[str, Any]:
        """Describe what a file holds, without returning any of it."""
        if self.rules is None:
            return {}
        if item.size > MAX_BYTES:
            return {"unopened": "too_large"}

        known = self.described.get(item.identifier)

        if known is not None:
            return known

        assert isinstance(self.connector, Aws)

        try:
            # A file replaced since the listing is refused, then listed anew.
            body = self.connector.read_file(
                self.bucket, item.key, item.etag, span.deadline
            )
        except ReadError as error:
            # Any other failure can pass, so the whole read is done again.
            if error.code != "archived":
                raise

            return {"unopened": error.code}

        found = inspection.inspect(body, self.rules)
        described = {"rows": found.rows, "problem": "; ".join(found.problems)}
        self.described[item.identifier] = described
        return described
