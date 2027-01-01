import io
import json
import unittest
from contextlib import closing, redirect_stdout
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch

from engine.definition import parse
from engine.engine import Engine
from engine.store import Store
from nodes.node import create_nodes
from nodes.runner import Runner
from observations.yaml import load_yaml
from pipeline.logging_config import configure_logging
from pipeline.volume.handler import handler, make_files, plan_files
from tests.readers.support import AWS, MINUTE, FakeLogs, approved
from tests.readers.support_files import FakeFiles

ROOT = Path(__file__).resolve().parents[2]
DEFINITION = ROOT / "infra/pipelines/lambda-s3/pipelines.yaml"
BUCKET = "mock-lambda-s3-YOUR_ACCOUNT_ID-us-east-1"
LOG_GROUP = "/aws/lambda/mock-lambda-s3-writer"
START = datetime(2026, 1, 1, 12, tzinfo=UTC)
START_MS = round(START.timestamp() * 1000)


class FakeAws(FakeFiles):
    logs: FakeLogs

    def request(self, service: str, *rest: Any) -> dict[str, Any]:
        if service == "logs":
            return self.logs.request(service, *rest)

        return super().request(service, *rest)


def write_minute(
    minute: datetime, count: int, stored: dict[str, bytes]
) -> list[dict[str, Any]]:
    """Write one minute's files and return what was logged."""
    output = io.StringIO()

    with redirect_stdout(output):
        configure_logging()
        make_files(minute, count, 10, stored.__setitem__)

    return [json.loads(line) for line in output.getvalue().splitlines()]


class VolumeTests(unittest.TestCase):
    def test_one_in_a_hundred_is_lost_and_one_is_short(self) -> None:
        for count in (7, 30, 150):
            cases = [
                file.case
                for minute in range(100)
                for file in plan_files(
                    START + timedelta(minutes=minute), count
                )
            ]
            self.assertEqual(cases.count("lost"), count)
            self.assertEqual(cases.count("short"), count)

    def test_a_failed_upload_is_counted_and_hides_the_reason(self) -> None:
        output = io.StringIO()

        with redirect_stdout(output):
            configure_logging()
            counts = make_files(
                START, 20, 10, Mock(side_effect=OSError("private response"))
            )

        self.assertEqual(counts["normal"] + counts["short"], 0)
        self.assertEqual(counts["failed"] + counts["lost"], 20)
        self.assertNotIn("private response", output.getvalue())

    def test_the_handler_writes_to_its_own_bucket(self) -> None:
        client = Mock()
        boto3 = SimpleNamespace(client=Mock(return_value=client))
        settings = {
            "BUCKET": "my-bucket",
            "FILES_PER_MINUTE": "3",
            "ROWS_PER_FILE": "10",
        }

        with (
            redirect_stdout(io.StringIO()),
            patch("pipeline.volume.handler.boto3", boto3),
            patch.dict("os.environ", settings),
        ):
            counts = handler({"scheduled_at": "2026-01-01T12:01:00Z"}, None)

        calls = [item.kwargs for item in client.put_object.call_args_list]
        self.assertEqual(len(calls), counts["normal"] + counts["short"])
        self.assertEqual({item["Bucket"] for item in calls}, {"my-bucket"})
        self.assertTrue(
            all(item["Key"].startswith("output/") for item in calls)
        )

    def test_the_monitor_finds_every_lost_and_short_file(self) -> None:
        found = approved(
            aws={
                **AWS,
                "log_groups": [LOG_GROUP],
                "folders": [f"{BUCKET}/output/"],
            }
        )
        logs = FakeLogs.replace_in(found, "aws", [])
        aws = FakeAws.replace_in(found, "aws")
        assert isinstance(aws, FakeAws)
        aws.logs = logs
        definition = parse(load_yaml(DEFINITION))
        expected = {"files_arrive": set(), "files_are_complete": set()}
        broken: dict[str, set[str]] = {}

        with closing(Store(":memory:")) as store:
            runner = Runner(
                Engine(definition, store),
                create_nodes(definition.nodes, found),
            )

            for number in range(20):
                now = START_MS + number * MINUTE

                if number < 5:
                    minute = START + timedelta(minutes=number)
                    stored: dict[str, bytes] = {}
                    logs.lines += [
                        (now + 1000, json.dumps(entry))
                        for entry in write_minute(minute, 40, stored)
                    ]

                    for key, body in stored.items():
                        aws.store(key, now + 2000, body.decode())

                    for file in plan_files(minute, 40):
                        if file.case == "lost":
                            expected["files_arrive"].add(file.name)
                        elif file.case == "short":
                            expected["files_are_complete"].add(file.name)

                for item in runner.tick(now + 30_000):
                    if item.level != "good":
                        broken.setdefault(item.rule, set()).add(item.thing)

        self.assertEqual(len(expected["files_arrive"]), 2)
        self.assertEqual(broken, expected)


if __name__ == "__main__":
    unittest.main()
