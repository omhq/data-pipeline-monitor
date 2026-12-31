import unittest
from contextlib import closing
from typing import Any

from connectors.aws import Aws
from connectors.errors import ReadError, TooMuch
from engine.definition import parse
from engine.engine import Engine
from engine.store import Store
from nodes.node import create_nodes
from nodes.runner import Runner
from nodes.workbench import Workbench
from tests.readers.support import AWS, MINUTE, FakeLogs, approved

HOUR = 60 * MINUTE


def definition(**changes: Any) -> dict[str, Any]:
    return {
        "version": 1,
        "nodes": {
            "app": {
                "connector": "logs",
                "cloudwatch_logs": "/app",
                "lookback": "3h",
                **changes,
            }
        },
        "pipelines": {
            "jobs": {
                "things": {"job": {}},
                "events": {
                    "started": {
                        "node": "app",
                        "when": {"at": "start"},
                        "thing": {"job": "job"},
                    },
                    "done": {
                        "node": "app",
                        "when": {"at": "done"},
                        "thing": {"job": "job"},
                    },
                },
                "rules": {
                    "finishes": {
                        "after": "started",
                        "expect": "done",
                        "within": "10m",
                    }
                },
            }
        },
    }


LINES = [
    (1 * MINUTE, {"at": "start", "job": "a"}),
    (2 * MINUTE, {"at": "done", "job": "a"}),
    (100 * MINUTE, {"at": "start", "job": "b"}),
    (170 * MINUTE, {"at": "start", "job": "c"}),
]


class RunnerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.found = approved(logs=AWS)
        self.logs = FakeLogs.replace_in(self.found, "logs", LINES)

    def runner(self, value: dict[str, Any], store: Store) -> Runner:
        parsed = parse(value)
        return Runner(
            Engine(parsed, store), create_nodes(parsed.nodes, self.found)
        )

    def catch_up(self, runner: Runner, now_ms: int) -> list[tuple[str, str]]:
        found = runner.tick(now_ms)

        while runner.behind:
            found += runner.tick(now_ms)

        return [(item.thing, item.level) for item in found]

    def test_catches_up_waits_and_survives_a_restart(self) -> None:
        with closing(Store(":memory:")) as store:
            runner = self.runner(definition(), store)
            self.assertEqual(
                self.catch_up(runner, 175 * MINUTE),
                [("a", "good"), ("b", "bad")],
            )
            # Job c is late at 180, but a record can take two more minutes.
            self.assertEqual(self.catch_up(runner, 181 * MINUTE), [])
            runner = self.runner(definition(), store)
            self.assertEqual(
                self.catch_up(runner, 183 * MINUTE), [("c", "bad")]
            )

    def test_unreadable_source_blames_nobody_and_recovers(self) -> None:
        with closing(Store(":memory:")) as store:
            runner = self.runner(definition(), store)
            node = runner.nodes["app"]
            assert isinstance(node.reader.connector, Aws)
            working = self.logs.call

            def broken(*_: object) -> dict[str, Any]:
                raise ReadError("access_denied")

            setattr(node.reader.connector, "call", broken)

            with self.assertLogs("nodes.runner"):
                self.assertEqual(self.catch_up(runner, 180 * MINUTE), [])

            state = runner.states["app"]
            self.assertEqual(state.problem, "access_denied")
            self.assertEqual(state.problem_since_ms, 180 * MINUTE)
            setattr(node.reader.connector, "call", working)
            # Nothing was lost: it goes on from where it first began.
            self.assertIn(("b", "bad"), self.catch_up(runner, 200 * MINUTE))
            self.assertIsNone(state.problem)

    def test_too_much_is_read_in_shorter_steps(self) -> None:
        with closing(Store(":memory:")) as store:
            runner = self.runner(definition(lookback="4h"), store)
            node = runner.nodes["app"]
            working = self.logs.call

            def limited(
                service: str, operation: str, given: list[str], deadline: Any
            ) -> dict[str, Any]:
                values = dict(item[2:].split("=", 1) for item in given)
                length = int(values["end-time"]) - int(values["start-time"])

                if length > 20 * MINUTE:
                    raise TooMuch("upstream_response_too_large")

                return working(service, operation, given, deadline)

            setattr(node.reader.connector, "call", limited)
            found = []

            with self.assertLogs("nodes.runner"):
                found += runner.tick(200 * MINUTE)

                while runner.behind:
                    found += runner.tick(200 * MINUTE)

            self.assertEqual(
                {(item.thing, item.level) for item in found},
                {("a", "good"), ("b", "bad"), ("c", "bad")},
            )


class WorkbenchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.found = approved(logs=AWS)
        FakeLogs.replace_in(self.found, "logs", LINES)
        self.bench = Workbench(self.found)

    def test_describes_what_can_be_used_without_secrets(self) -> None:
        described = self.bench.describe()
        self.assertEqual(
            described["connectors"],
            {
                "logs": {
                    "kind": "aws",
                    "log_groups": ["/app"],
                    "folders": [],
                    "commands": [],
                }
            },
        )
        kinds = {item["reader"]: item for item in described["readers"]}
        self.assertEqual(kinds["sql"]["connectors"], ["snowflake", "sqlite"])
        names = [item["name"] for item in kinds["sql"]["settings"]]
        self.assertIn("sql", names)

    def test_check_says_what_is_wrong_and_where(self) -> None:
        self.assertTrue(self.bench.check(definition())["valid"])
        for changes, message in (
            ({"sql": "SELECT"}, "nodes.app: A node needs one of"),
            ({"connector": "prod"}, "Available: logs"),
            ({"every": "soon"}, "nodes.app: every: Use a whole number"),
            ({"colour": 1}, "Unknown settings: colour"),
        ):
            with self.subTest(changes=changes):
                answer = self.bench.check(definition(**changes))
                self.assertIn(message, answer["problem"])

    def test_sample_shows_real_records(self) -> None:
        source = definition()["nodes"]["app"]
        answer = self.bench.sample(source, 0, HOUR, limit=1)
        self.assertEqual(
            answer["records"][0]["fields"], {"at": "start", "job": "a"}
        )

    def test_try_out_replays_the_past(self) -> None:
        answer = self.bench.try_out(definition(), 0, 3 * HOUR)
        self.assertTrue(answer["complete"])
        self.assertEqual([item["thing"] for item in answer["findings"]], ["b"])
        self.assertEqual(
            answer["events_seen"], {"jobs.started": 3, "jobs.done": 1}
        )
        self.assertEqual(answer["undecided"], 1)


if __name__ == "__main__":
    unittest.main()
