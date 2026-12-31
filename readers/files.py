import json
import re
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from connectors.approved import Approved
from connectors.aws import Aws
from connectors.errors import ReadError
from engine.records import Record
from observations.configuration import InvalidConfiguration, name, within
from observations.content import inspection, rules
from observations.content.files import FORMATS, MAX_BYTES
from observations.settings import Setting, anything_named, choice, text

from .base import Reader, Span
from .times import iso_time_ms

PAGE_FILES = 1000
PLACE = re.compile(r"\{([^{}]*)\}")
OWN_FIELDS = {"key", "size", "rows", "problem", "unopened"}


class FileName:
    """A file name with places in it, such as ``out/{order_id}.json``."""

    def __init__(self, template: str) -> None:
        # Every second part is the name of a place.
        parts = PLACE.split(template)
        places = parts[1::2]

        for place in places:
            if name(place) in OWN_FIELDS or places.count(place) > 1:
                raise InvalidConfiguration(f"Use another name than {place}")

        self.start = parts[0]
        self.one_folder = "/" not in "".join(parts[2::2])
        self.pattern = re.compile(
            "".join(
                f"(?P<{part}>[^/]+)" if index % 2 else re.escape(part)
                for index, part in enumerate(parts)
            )
        )

    def read(self, key: str) -> dict[str, str] | None:
        found = self.pattern.fullmatch(key)
        return None if found is None else found.groupdict()


class S3Files(Reader):
    """Files in a bucket. A file that is replaced becomes a new record."""

    name = "s3_files"
    purpose = (
        "Find files in an Amazon S3 folder, by when they were written. Each "
        "one becomes a record with key, size, and the parts of its name. It "
        "can also open them to count rows and check columns. Every look "
        "lists the whole folder, so choose one with thousands of files, not "
        "millions."
    )
    connector_type = Aws
    main = Setting(
        "s3_files",
        "The bucket and the name of the files. A place in braces matches any "
        "text without a slash, and becomes a field.",
        text,
        "my-bucket/orders/{day}/{order_id}.json",
    )
    settings = (
        Setting(
            "open",
            "Open each file as json, json_lines, or csv. This adds rows, and "
            "problem, which is empty when nothing is wrong. Opening takes "
            "about a second for each file.",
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
    )
    every = "1m"

    def prepare(self, approved: Approved) -> None:
        assert isinstance(self.connector, Aws)
        self.bucket, slash, template = self.setting["s3_files"].partition("/")

        if not slash or "{" in self.bucket:
            raise InvalidConfiguration("Start with the bucket and a slash")

        self.file = FileName(template)
        place = f"{self.bucket}/{self.file.start}"
        allowed = self.connector.setting["folders"]

        if not place.startswith(allowed):
            raise InvalidConfiguration(
                f"This connector allows {', '.join(allowed) or 'no folders'}"
            )

        columns = self.setting["columns"]
        self.rules = None

        if self.setting["open"]:
            checked = {"rows": {"at_least": 0}, "format": self.setting["open"]}

            if columns:
                checked["fields"] = columns

            with within("columns"):
                self.rules = rules.parse(checked, template)
        elif columns:
            raise InvalidConfiguration("columns needs open")

    def read(self, span: Span) -> Iterator[Record]:
        for item in self.list_files(span):
            try:
                key, size, etag = item["Key"], item["Size"], item["ETag"]
                written = item["LastModified"]
            except KeyError:
                raise ReadError("invalid_aws_response") from None

            moment = iso_time_ms(written)
            places = self.file.read(key)

            if moment is None:
                raise ReadError("invalid_aws_response")
            if places is None or not span.includes(moment):
                continue

            yield Record(
                json.dumps([key, etag, moment]),
                moment,
                {
                    **places,
                    "key": key,
                    "size": size,
                    **self.contents(key, size, etag, span),
                },
            )

    def list_files(self, span: Span) -> Iterator[dict[str, Any]]:
        assert isinstance(self.connector, Aws)
        arguments = [
            f"--bucket={self.bucket}",
            f"--prefix={self.file.start}",
            f"--max-keys={PAGE_FILES}",
        ]

        if self.file.one_folder:
            arguments.append("--delimiter=/")

        token = None

        while True:
            page = self.connector.call(
                "s3api",
                "list-objects-v2",
                [
                    *arguments,
                    *([f"--continuation-token={token}"] if token else []),
                ],
                span.deadline,
            )
            yield from page.get("Contents", [])
            more = page.get("IsTruncated")

            if more is False:
                return

            following = page.get("NextContinuationToken")

            # Anything unclear must not pass for the end of the list.
            if more is not True or not following or following == token:
                raise ReadError("invalid_aws_response")

            token = following

    def contents(
        self, key: str, size: int, etag: str, span: Span
    ) -> dict[str, Any]:
        """Describe what a file holds, without returning any of it."""
        if self.rules is None:
            return {}
        if size > MAX_BYTES:
            return {"unopened": "too_large"}

        try:
            body = self.open_file(key, etag, span)
        except ReadError as error:
            # Any other failure can pass, so the whole read is done again.
            if error.code != "archived":
                raise

            return {"unopened": error.code}

        found = inspection.inspect(body, self.rules)
        return {"rows": found.rows, "problem": "; ".join(found.problems)}

    def open_file(self, key: str, etag: str, span: Span) -> bytes:
        assert isinstance(self.connector, Aws)

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "file"
            # A file replaced since the listing is refused, then listed anew.
            self.connector.call(
                "s3api",
                "get-object",
                [
                    f"--bucket={self.bucket}",
                    f"--key={key}",
                    f"--if-match={etag}",
                    str(path),
                ],
                span.deadline,
            )
            return path.read_bytes()
