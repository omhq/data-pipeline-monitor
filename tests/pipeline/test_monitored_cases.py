import json
import unittest
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from engine.definition import parse
from engine.engine import Engine
from engine.store import Store
from evals.pipeline_fixtures import PipelineFixture
from nodes.registry import create_nodes
from nodes.runner import Runner
from nodes.workbench import Workbench
from observations.yaml import load_yaml
from tests.nodes.support import AWS, MINUTE, FakeLogs, connections
from tests.nodes.support_files import FakeFiles

ROOT = Path(__file__).resolve().parents[2]
DEFINITION = ROOT / "infra/pipelines/s3-sqs-lambda/pipelines.yaml"
BUCKET = "mock-s3-sqs-lambda-YOUR_ACCOUNT_ID-us-east-1"
DUE = datetime(2026, 1, 1, 12, tzinfo=UTC)
DUE_MS = round(DUE.timestamp() * 1000)


class FakeAws(FakeFiles):
    """Both of the mock pipeline's places behind one connection."""

    logs: FakeLogs

    def call(self, service: str, *rest: Any) -> dict[str, Any]:
        if service == "logs":
            return self.logs.call(service, *rest)

        return super().call(service, *rest)


class MonitoredCaseTests(unittest.TestCase):
    """The mock pipeline's cases give the events its guide promises."""

    def setUp(self) -> None:
        self.messages: list[str] = []
        self.found = connections(
            aws={
                **AWS,
                "log_groups": ["/aws/lambda/mock-s3-sqs-lambda-loader"],
                "folders": [f"{BUCKET}/output/"],
            }
        )
        logs = FakeLogs.replace_in(self.found, "aws", [])
        aws = FakeAws.replace_in(self.found, "aws")
        assert isinstance(aws, FakeAws)
        self.aws = aws
        self.aws.logs = logs
        # Only one file is due, not one every minute.
        self.definition = load_yaml(DEFINITION)
        self.definition["sources"]["timetable"] = {
            "node": "schedule",
            "at": "12:00",
            "hash": 24,
        }

    def follow(self, *steps: tuple[str, int]) -> dict[str, list[str]]:
        """Load files at these minutes, with the monitor always looking."""
        definition = parse(self.definition)
        events: dict[str, list[str]] = {}
        waiting = list(steps)

        with closing(Store(":memory:")) as store:
            runner = Runner(
                Engine(definition, store),
                create_nodes(definition.sources, self.found),
            )

            for minute in range(21):
                while waiting and waiting[0][1] < minute:
                    scenario, at = waiting.pop(0)
                    self.load(scenario, DUE_MS + at * MINUTE + 5000)

                for item in runner.tick(DUE_MS + minute * MINUTE):
                    if item.level != "good" or item.recovered:
                        events.setdefault(item.rule, []).append(item.level)
                        self.messages.append(item.message)

        return events

    def load(self, scenario: str, at_ms: int) -> None:
        fixture = PipelineFixture()
        produced = fixture.produce(
            scenario, DUE.isoformat().replace("+00:00", "Z")
        )
        fixture.process([fixture.message(produced["input_key"])])
        self.aws.logs.lines += [
            (at_ms, json.dumps(entry)) for entry in fixture.entries
        ]

        for key, body in fixture.objects.items():
            if key.startswith("output/"):
                self.aws.store(
                    key,
                    at_ms,
                    body if type(body) is str else json.dumps(body),
                    archived=scenario == "archived" and key.endswith(".json"),
                )

    def test_each_case_gives_the_intended_events(self) -> None:
        for scenario, expected in (
            ("success", {}),
            ("suspicious_amount", {"amounts_are_positive": ["warning"]}),
            (
                "too_few_rows",
                {
                    "orders_are_complete": ["bad"],
                    "orders_are_usual": ["warning"],
                },
            ),
            ("unusual_rows", {"orders_are_usual": ["warning"]}),
            ("missing_field", {"orders_are_valid": ["bad"]}),
            (
                "archived",
                {
                    "orders_are_complete": ["warning"],
                    "orders_are_usual": ["warning"],
                    "orders_are_valid": ["warning"],
                },
            ),
            (
                "malformed",
                {
                    "load_works": ["bad"],
                    "orders_arrive": ["bad"],
                    "summary_arrives": ["bad"],
                    "load_is_logged": ["bad"],
                },
            ),
        ):
            with self.subTest(scenario=scenario):
                self.setUp()
                self.assertEqual(self.follow((scenario, 0)), expected)

    def test_a_late_file_is_missing_until_it_arrives(self) -> None:
        self.assertEqual(
            self.follow(("success", 7)),
            {
                "orders_arrive": ["bad", "good"],
                "summary_arrives": ["bad", "good"],
                "load_is_logged": ["bad", "good"],
            },
        )

    def test_a_corrected_file_recovers(self) -> None:
        self.assertEqual(
            self.follow(("corrected", 0), ("success", 8)),
            {"orders_are_valid": ["bad", "good"]},
        )
        self.assertIn("ordered_at is not a valid timestamp", self.messages[0])

    def test_the_definition_can_be_tried_over_the_past(self) -> None:
        self.load("too_few_rows", DUE_MS + 5000)
        found = Workbench(self.found).try_out(
            self.definition, DUE_MS - MINUTE, DUE_MS + 20 * MINUTE
        )
        self.assertTrue(found["complete"], found)
        self.assertEqual(
            [item["rule"] for item in found["findings"]],
            ["orders_are_complete", "orders_are_usual"],
        )


if __name__ == "__main__":
    unittest.main()
