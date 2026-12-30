import json
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from monitor import service
from monitor.access import load_access
from observations.configuration import InvalidConfiguration
from observations.yaml import dump_yaml

ROOT = Path(__file__).resolve().parents[2]
ACCOUNT = "111111111111"
ACCESS: dict[str, Any] = {
    "version": 1,
    "account_id": ACCOUNT,
    "region": "us-east-1",
    "bucket": "example-bucket",
    "log_group": "/aws/lambda/mock-s3-sqs-lambda-loader",
}


class ServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.config = Path(temporary.name) / "config"
        self.data = Path(temporary.name) / "data"
        self.config.mkdir()
        self.data.mkdir()
        self.write(ACCESS)
        shutil.copy(
            ROOT / "infra/pipelines/s3-sqs-lambda/pipelines.yaml", self.config
        )

    def write(self, access: dict[str, Any]) -> None:
        (self.config / "access.yaml").write_bytes(dump_yaml(access))

    def service(self) -> service.Service:
        return service.Service(service.load_settings(self.config), self.data)

    def test_mock_pipeline_configuration_is_ready_to_use(self) -> None:
        settings = service.load_settings(self.config)
        self.assertEqual(
            settings.access["health_resources"]["pipeline_output"]["prefix"],
            "output/",
        )
        self.assertEqual(
            list(settings.deliveries["pipelines"]), ["mock_s3_sqs_lambda"]
        )
        self.assertEqual(list(self.config.iterdir()).__len__(), 2)

    def test_unusable_configuration_is_explained(self) -> None:
        for change, message in (
            ({"account_id": 111111111111}, "in quotes"),
            ({"log_group": "/another/log"}, "does not allow"),
            ({"alert_topic_arn": "arn:aws:sns:eu-west-1:1:x"}, "SNS topic"),
            ({"bukcet": "typo"}, "Unknown settings: bukcet"),
        ):
            with self.subTest(change=change):
                self.write({**ACCESS, **change})

                with self.assertRaisesRegex(InvalidConfiguration, message):
                    service.load_settings(self.config)

        (self.config / "access.yaml").unlink()

        with self.assertRaisesRegex(InvalidConfiguration, "is missing"):
            service.load_settings(self.config)

    def test_local_sign_in_is_read_from_the_configuration_folder(
        self,
    ) -> None:
        access = load_access(self.config / "access.yaml")
        self.assertEqual(access["authentication"]["source"], "file")
        self.assertTrue(access["authentication"]["path"].endswith("aws.json"))

    def test_one_failed_step_does_not_stop_the_others(self) -> None:
        with (
            patch.object(
                service.poll, "run", side_effect=RuntimeError("private")
            ),
            patch.object(
                service.log_rules, "run", return_value={"sources": {}}
            ) as rules,
            patch.object(
                service.pipeline_health,
                "run",
                return_value={"check_errors": 1},
            ) as checks,
        ):
            status = self.service().cycle()

        rules.assert_called_once()
        checks.assert_called_once()
        self.assertEqual(
            status["issues"], ["collection_failed", "delivery_checks_failed"]
        )
        self.assertNotIn(
            "private", (self.data / service.STATUS_FILENAME).read_text()
        )

    def test_heartbeat_reports_health_once_a_minute(self) -> None:
        self.write({**ACCESS, "heartbeat_name": "data-pipeline-monitor"})
        running = self.service()

        with patch.object(service, "aws", return_value={}) as aws:
            running.beat()
            running.beat()

        aws.assert_called_once()
        metric = json.loads(aws.call_args.args[-1])[0]
        self.assertEqual(metric["Value"], 1)
        self.assertEqual(
            metric["Dimensions"],
            [{"Name": "Monitor", "Value": "data-pipeline-monitor"}],
        )

    def test_status_notices_a_stopped_monitor(self) -> None:
        self.assertFalse(service.is_running(self.data))
        path = self.data / service.STATUS_FILENAME
        value = {"healthy": True, "issues": [], "completed_at": 0}
        path.write_text(json.dumps(value))
        self.assertEqual(
            service.read_status(self.data)["issues"], ["monitor_stopped"]
        )
        path.write_text(json.dumps({**value, "completed_at": time.time()}))
        self.assertTrue(service.is_running(self.data))
        self.assertTrue(service.read_status(self.data)["healthy"])


if __name__ == "__main__":
    unittest.main()
