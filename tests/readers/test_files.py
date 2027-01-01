import json
import unittest
from typing import Any
from unittest.mock import patch

from connectors.approved import Approved
from connectors.errors import ReadError
from engine.records import Record
from nodes.node import create_nodes
from observations.configuration import InvalidConfiguration

from .support import AWS, MINUTE, approved, span
from .support_files import FakeFiles

FOLDERS = {**AWS, "folders": ["bucket/out/"]}


class S3FilesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.found: Approved = approved(aws=FOLDERS)
        self.files = FakeFiles.replace_in(self.found, "aws")

    def read(
        self, start_ms: int = 0, end_ms: int = 9 * MINUTE, **settings: Any
    ) -> list[Record]:
        source = {
            "connector": "aws",
            "s3_files": "bucket/out/{order}.json",
            **settings,
        }
        node = create_nodes({"files": source}, self.found)["files"]
        return list(node.records(span(start_ms, end_ms)))

    def test_finds_matching_files_by_time_across_pages(self) -> None:
        for number in range(5):
            self.files.store(f"out/a{number}.json", number * MINUTE)

        self.files.store("out/more/b.json", MINUTE)
        self.files.store("out/c.csv", MINUTE)
        found = self.read(MINUTE, 4 * MINUTE)
        self.assertEqual(
            [item.fields["order"] for item in found], ["a1", "a2", "a3"]
        )
        self.assertEqual(found[0].fields["key"], "out/a1.json")
        self.assertEqual(self.files.opened, [])

    def test_a_place_can_be_a_folder(self) -> None:
        self.files.store("out/monday/a.json", MINUTE)
        found = self.read(s3_files="bucket/out/{day}/{order}.json")
        self.assertEqual(found[0].fields["day"], "monday")

    def test_a_replaced_file_is_a_new_record(self) -> None:
        self.files.store("out/a.json", MINUTE)
        before = self.read()
        self.assertEqual(before, self.read())
        self.files.store("out/a.json", 2 * MINUTE)
        self.assertNotEqual(before[0].identifier, self.read()[0].identifier)

    def test_a_file_is_opened_once(self) -> None:
        self.files.store("out/a.json", MINUTE, "[1]")
        source = {
            "connector": "aws",
            "s3_files": "bucket/out/{order}.json",
            "open": "json",
        }
        node = create_nodes({"files": source}, self.found)["files"]
        first = list(node.records(span(0, 9 * MINUTE)))
        self.assertEqual(first, list(node.records(span(0, 9 * MINUTE))))
        self.assertEqual(self.files.opened, ["out/a.json"])
        self.files.store("out/a.json", 2 * MINUTE, "[1, 2]")
        [again] = node.records(span(0, 9 * MINUTE))
        self.assertEqual(again.fields["rows"], 2)

    def test_a_date_in_the_name_limits_what_is_listed(self) -> None:
        name = "bucket/out/{hour:%Y/%m/%d/%H}/{order}.json"

        for hour in range(5):
            at = hour * 60 * MINUTE
            self.files.store(f"out/1970/01/01/0{hour}/a.json", at)

        found = self.read(
            180 * MINUTE, 200 * MINUTE, s3_files=name, written_within="1h"
        )
        self.assertEqual(
            [item.fields["hour"] for item in found], ["1970/01/01/03"]
        )
        self.assertEqual(
            self.files.listed, ["out/1970/01/01/02/", "out/1970/01/01/03/"]
        )

    def test_opening_a_file_describes_it_without_its_values(self) -> None:
        rows = [{"id": 1, "email": "secret"}, {"id": "secret"}]
        self.files.store("out/a.json", MINUTE, json.dumps(rows))
        self.files.store("out/b.json", MINUTE, "secret")
        self.files.store("out/c.json", MINUTE, "[]", archived=True)
        columns = {
            "id": "whole_number",
            "email": {"type": "text", "allow_bad": "50%"},
        }
        wrong, broken, archived = self.read(open="json", columns=columns)
        self.assertEqual(wrong.fields["rows"], 2)
        self.assertIn("id is not a valid whole", wrong.fields["problem"])
        self.assertNotIn("email", wrong.fields["problem"])
        self.assertNotIn("secret", str((wrong, broken)))
        self.assertIsNone(broken.fields["rows"])
        self.assertIn("not valid json", broken.fields["problem"])
        self.assertEqual(archived.fields["unopened"], "archived")

    def test_a_large_file_is_not_opened(self) -> None:
        self.files.store("out/a.json", MINUTE, "[1]")

        with patch("readers.files.MAX_BYTES", 2):
            found = self.read(open="json")

        self.assertEqual(found[0].fields["unopened"], "too_large")
        self.assertNotIn("rows", found[0].fields)

    def test_a_file_replaced_while_reading_fails_the_read(self) -> None:
        self.files.store("out/a.json", MINUTE, "[]")
        listed = self.files.list_page

        def replaced(given: dict[str, str]) -> dict[str, Any]:
            page = listed(given)
            self.files.store("out/a.json", 2 * MINUTE, "[]")
            return page

        with (
            patch.object(self.files, "list_page", replaced),
            self.assertRaises(ReadError),
        ):
            self.read(open="json")

    def test_an_unclear_listing_is_never_taken_as_complete(self) -> None:
        for page in ({"Contents": []}, {"IsTruncated": True}):
            with (
                patch.object(self.files, "list_page", return_value=page),
                self.assertRaises(ReadError),
            ):
                self.read()

    def test_unusable_settings_are_explained(self) -> None:
        for change, message in (
            ({"s3_files": "other/out/{a}"}, "allows bucket/out/"),
            ({"s3_files": "{a}"}, "Start with the bucket"),
            ({"s3_files": "bucket/secret/{a}.json"}, "allows bucket/out/"),
            ({"s3_files": "bucket/out/{key}.json"}, "another name than key"),
            ({"s3_files": "bucket/out/{a}/{a}"}, "another name than a"),
            ({"s3_files": "bucket/out/{a:%d}.json"}, "in that order"),
            ({"s3_files": "bucket/out/{a:x}.json"}, "in that order"),
            ({"s3_files": "bucket/out/{a}/{b:%Y}"}, "Only the first"),
            ({"open": "xml"}, "Use one of json"),
            ({"columns": {"id": "text"}}, "columns needs open"),
            ({"open": "csv", "columns": {"id": "txt"}}, "id: .*these types"),
        ):
            with (
                self.subTest(change=change),
                self.assertRaisesRegex(InvalidConfiguration, message),
            ):
                self.read(**change)

        with self.assertRaisesRegex(InvalidConfiguration, "my-bucket/output/"):
            approved(aws={**AWS, "folders": ["bucket/out"]})


if __name__ == "__main__":
    unittest.main()
