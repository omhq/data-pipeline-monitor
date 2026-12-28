import copy
import json
import re
import unittest
from typing import Any, cast

import yaml

from monitor.pipeline_health.content.files import MAX_BYTES
from monitor.pipeline_health.content.inspection import Finding, inspect
from monitor.pipeline_health.content.rules import parse
from observations.configuration import InvalidConfiguration

from .support import ROOT, listing
from .test_pipeline_health import KEY, EngineCase


def check(body: str, file: str = "a.json", **settings: Any) -> Finding:
    return inspect(body.encode(), parse(settings, file))


def orders(count: int) -> str:
    return json.dumps([{"order_id": str(n)} for n in range(count)])


class RowRuleTests(unittest.TestCase):
    def test_every_comparison_accepts_only_its_range(self) -> None:
        for rows, accepted in (
            ({"equals": 3}, {3}),
            ({"more_than": 3}, {4, 5}),
            ({"less_than": 3}, {0, 1, 2}),
            ({"at_least": 3}, {3, 4, 5}),
            ({"at_most": 3}, {0, 1, 2, 3}),
            ({"between": [2, 4]}, {2, 3, 4}),
            ({"more_than": 1, "less_than": 4}, {2, 3}),
        ):
            with self.subTest(rows=rows):
                self.assertEqual(
                    {
                        count
                        for count in range(6)
                        if not check(orders(count), rows=rows).problems
                    },
                    accepted,
                )

    def test_usual_range_warns_without_failing(self) -> None:
        rows = {"at_least": 1, "usual": {"between": [3, 4]}}
        self.assertEqual(check(orders(3), rows=rows).unusual, ())
        unusual = check(orders(1), rows=rows)
        self.assertEqual(unusual.problems, ())
        self.assertEqual(unusual.unusual, ("found 1 row, usually 3 to 4",))
        self.assertTrue(check(orders(0), rows=rows).problems)

    def test_empty_files_fail_unless_allowed(self) -> None:
        settings: dict[str, Any] = {"fields": {"order_id": "text"}}
        self.assertTrue(check("[]", **settings).problems)
        self.assertFalse(
            check("[]", rows={"at_least": 0}, **settings).problems
        )


class FieldRuleTests(unittest.TestCase):
    def test_types_in_json_and_csv(self) -> None:
        for kind, valid, invalid, csv_valid, csv_invalid in (
            ("text", "a", 1, "a", None),
            ("number", 1.5, "1.5", "-1.5e3", "1,5x"),
            ("whole_number", 2, 2.5, "2", "2.5"),
            ("boolean", True, 1, "FALSE", "yes"),
            ("date", "2026-10-30", "2026-02-30", "2026-10-30", "30/10/2026"),
            (
                "timestamp",
                "2026-10-30T09:00:00Z",
                "2026-10-30",
                "2026-10-30 09:00:00",
                "09:00",
            ),
        ):
            settings = {"fields": {"value": kind}}

            with self.subTest(kind=kind):
                for value, healthy in ((valid, True), (invalid, False)):
                    body = json.dumps([{"value": value}])
                    self.assertEqual(
                        not check(body, **settings).problems, healthy
                    )

                for text, healthy in ((csv_valid, True), (csv_invalid, False)):
                    if text is not None:
                        body = f'value,other\n"{text}",x\n'
                        self.assertEqual(
                            not check(body, "a.csv", **settings).problems,
                            healthy,
                        )

    def test_missing_fields_and_allowances(self) -> None:
        body = '{"id": "a"}\n\n{"id": null}\n{"id": ""}\n{}\n'
        problem = check(body, "a.jsonl", fields={"id": "text"}).problems
        self.assertEqual(
            problem, ("id is missing in 3 of 4 rows, first in row 2",)
        )

        for extra, healthy in (
            ({"optional": True}, True),
            ({"allow_bad": 3}, True),
            ({"allow_bad": 2}, False),
            ({"allow_bad": "75%"}, True),
            ({"allow_bad": "74.9%"}, False),
        ):
            with self.subTest(extra=extra):
                rule = {"id": {"type": "text", **extra}}
                self.assertEqual(
                    not check(body, "a.jsonl", fields=rule).problems, healthy
                )

    def test_missing_csv_column_is_reported_even_without_rows(self) -> None:
        settings: dict[str, Any] = {
            "rows": {"at_least": 0},
            "fields": {
                "amount": "number",
                "coupon": {"type": "text", "optional": True},
            },
        }
        self.assertEqual(
            check("order_id\n", "a.csv", **settings).problems,
            ("column amount is missing",),
        )

    def test_broken_files_are_problems_without_leaking_values(self) -> None:
        for body, file in (
            ("", "a.json"),
            ('{"secret": 1}', "a.json"),
            ('[{"a": NaN}]', "a.json"),
            ('{"a": 1}\nsecret', "a.jsonl"),
            ('a,b\n"secret', "a.csv"),
        ):
            with self.subTest(body=body):
                finding = check(body, file, rows={"at_least": 0})
                self.assertIsNone(finding.rows)
                self.assertEqual(len(finding.problems), 1)
                self.assertNotIn("secret", str(finding.describe()))

        binary = inspect(
            b"\xff\xfe", parse({"rows": {"at_least": 0}}, "a.csv")
        )
        self.assertTrue(binary.problems)
        leaked = check('[{"a": "secret"}, 5]', fields={"a": "number"})
        self.assertEqual(len(leaked.problems), 2)
        self.assertNotIn("secret", str(leaked.describe()))

    def test_invalid_rules_are_rejected(self) -> None:
        for file, settings in (
            ("a.json", {"rows": {}}),
            ("a.json", {"rows": {"at_least": -1}}),
            ("a.json", {"rows": {"at_least": True}}),
            ("a.json", {"rows": {"between": [5, 1]}}),
            ("a.json", {"rows": {"between": 5}}),
            ("a.json", {"rows": {"less_than": 0}}),
            ("a.json", {"rows": {"at_least": 1, "more_than": 1}}),
            ("a.json", {"rows": {"usual": {}}}),
            ("a.json", {"rows": {"about": 5}}),
            ("a.json", {"fields": {}}),
            ("a.json", {"fields": {"a": "money"}}),
            ("a.json", {"fields": {"a": {"type": "text", "allow_bad": "x"}}}),
            (
                "a.json",
                {"fields": {"a": {"type": "text", "allow_bad": "101%"}}},
            ),
            ("a.json", {"format": "json"}),
            ("a.parquet", {"rows": {"at_least": 1}}),
        ):
            with self.subTest(settings=settings):
                with self.assertRaises(InvalidConfiguration):
                    parse(cast(dict[str, Any], settings), file)


class ContentCheckTests(EngineCase):
    def setUp(self) -> None:
        super().setUp()
        guide = (ROOT / "docs/OBSERVATION_CONFIG.md").read_text()
        section = guide.split("### Check what is inside", 1)[1]
        block = re.search(r"```yaml\n(.*?)\n```", section, re.S)
        assert block is not None
        definition = copy.deepcopy(self.definition)
        definition["pipelines"]["daily_orders"]["expect"] = yaml.safe_load(
            block[1]
        )["expect"]
        self.use(definition)

    def deliver(self, rows: int, **changes: object) -> None:
        record = {
            "order_id": "a1",
            "amount": 9.5,
            "ordered_at": "2026-10-30T08:00:00Z",
            **changes,
        }
        self.reader.respond = lambda prefix: listing(prefix, (prefix,))
        self.reader.objects[KEY] = json.dumps([record] * rows).encode()

    def test_documented_example_produces_each_level(self) -> None:
        for rows, changes, level, text in (
            (1000, {}, "good", "rows: 1,000"),
            (200, {}, "warning", "found 200 rows, usually 900 to 1,100"),
            (20, {}, "bad", "found 20 rows, expected 100 or more"),
            (1000, {"amount": "9.5"}, "bad", "amount is not a valid number"),
        ):
            with self.subTest(rows=rows, changes=changes):
                self.setUp()
                self.deliver(rows, **changes)
                self.assertEqual(self.tick()["events_emitted"], 1)
                (event,) = self.saved()
                self.assertEqual(event.level, level)
                self.assertIn(text, event.summary)
                self.assertEqual(
                    event.details["result"]["content"]["rows"], rows
                )

    def test_missing_then_wrong_then_fixed_reports_each_step(self) -> None:
        self.tick()
        self.now += 60
        self.deliver(0)
        self.tick()
        self.now += 60
        self.assertEqual(self.tick()["checks_completed"], 0)
        self.now += 540
        self.deliver(1000)
        self.tick()
        self.now += 600
        self.assertEqual(self.tick()["checks_completed"], 0)

        events = self.saved()
        self.assertEqual(
            [event.level for event in events], ["bad", "bad", "good"]
        )
        self.assertIn("missing after the deadline", events[0].summary)
        self.assertIn("found 0 rows", events[1].summary)
        self.assertIn("after an earlier problem", events[2].summary)
        self.assertTrue(events[2].details["recovered"])

    def test_unreadable_contents_are_a_warning(self) -> None:
        self.deliver(1000)
        del self.reader.objects[KEY]
        self.tick()
        self.assertEqual(self.saved()[0].level, "warning")
        self.assertIn("could not be opened", self.saved()[0].summary)

    def test_oversized_files_are_not_downloaded(self) -> None:
        page = listing(KEY, (KEY,))
        page["Contents"][0]["Size"] = MAX_BYTES + 1
        self.reader.respond = lambda prefix: page
        self.reader.objects[KEY] = b"[]"
        self.tick()
        self.assertEqual(self.reader.reads, [])
        self.assertIn("too large", self.saved()[0].summary)

    def test_files_without_content_rules_are_never_opened(self) -> None:
        self.use(self.definition)
        self.deliver(1000)
        self.tick()
        self.assertEqual(self.saved()[0].level, "good")
        self.assertEqual(self.reader.reads, [])


if __name__ == "__main__":
    unittest.main()
