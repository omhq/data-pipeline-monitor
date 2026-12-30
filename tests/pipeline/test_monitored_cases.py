import json
import unittest
from pathlib import Path

from evals.pipeline_fixtures import PipelineFixture
from monitor.pipeline_health.content import inspection, rules
from observations.yaml import load_yaml

ROOT = Path(__file__).resolve().parents[2]
DEFINITION = ROOT / "infra/pipelines/s3-sqs-lambda/pipelines.yaml"


class MonitoredCaseTests(unittest.TestCase):
    """The mock pipeline's files trigger the rules it ships with."""

    def setUp(self) -> None:
        pipeline = load_yaml(DEFINITION)["pipelines"]["mock_orders"]
        self.rules = {
            name: rules.parse(
                {
                    key: value
                    for key, value in pipeline["expect"][name].items()
                    if key in {"rows", "fields"}
                },
                pipeline["expect"][name]["file"],
            )
            for name in ("orders", "summary")
        }

    def load(self, scenario: str) -> dict[str, inspection.Finding]:
        self.fixture = PipelineFixture()
        produced = self.fixture.produce(scenario)
        self.fixture.process([self.fixture.message(produced["input_key"])])
        run_id = produced["run_id"]
        orders = json.dumps(self.fixture.objects[f"output/{run_id}.json"])
        summary = self.fixture.objects[f"output/summaries/{run_id}.csv"]
        return {
            "orders": inspection.inspect(
                orders.encode(), self.rules["orders"]
            ),
            "summary": inspection.inspect(
                summary.encode(), self.rules["summary"]
            ),
        }

    def test_each_case_gives_the_intended_result(self) -> None:
        for scenario, problem, unusual in (
            ("success", None, None),
            ("archived", None, None),
            ("suspicious_amount", None, None),
            ("too_few_rows", "found 5 rows", "found 5 rows"),
            ("unusual_rows", None, "found 30 rows"),
            ("missing_field", "customer_id is missing in 3", None),
            ("corrected", "ordered_at is not a valid timestamp in 2", None),
        ):
            with self.subTest(scenario=scenario):
                found = self.load(scenario)
                orders = found["orders"]

                for expected, actual in (
                    (problem, orders.problems),
                    (unusual, orders.unusual),
                ):
                    if expected is None:
                        self.assertEqual(actual, ())
                    else:
                        self.assertEqual(len(actual), 1)
                        self.assertIn(expected, actual[0])

                self.assertEqual(found["summary"].problems, ())
                self.assertEqual(
                    "suspicious_amount"
                    in [
                        entry["event"]
                        for entry in self.fixture.entries
                        if "event" in entry
                    ],
                    scenario == "suspicious_amount",
                )

    def test_malformed_file_is_never_loaded(self) -> None:
        with self.assertRaises(KeyError):
            self.load("malformed")


if __name__ == "__main__":
    unittest.main()
