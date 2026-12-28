import os
import subprocess
import sys
import time
import unittest
from pathlib import Path

from collector.execution import CollectionError
from collector.providers.aws import process as collection_aws
from investigator.runtime import notification_aws


class AwsClientTests(unittest.TestCase):
    def test_investigation_and_notifications_import_without_collection_or_yaml(
        self,
    ) -> None:
        probe = """
import sys

class BlockCollection:
    def find_spec(
        self, fullname: str, path: object, target: object = None
    ) -> None:
        if fullname == "yaml" or fullname.startswith("collector"):
            raise AssertionError("Investigation imported collection code")

sys.meta_path.insert(0, BlockCollection())
import investigator.runtime.investigation_worker
import investigator.runtime.notifications
"""
        result = subprocess.run(
            [sys.executable, "-E", "-c", probe],
            cwd=Path(__file__).resolve().parents[2],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )

        self.assertEqual(result.returncode, 0, result.stderr)

    def test_aws_clients_parse_successful_json_responses(self) -> None:
        for client in (collection_aws, notification_aws):
            with self.subTest(client=client.__name__):
                result = client.run_json(
                    [
                        sys.executable,
                        "-c",
                        "import sys\nsys.stdout.write('{\"value\":42}')",
                    ],
                    {"PATH": os.defpath},
                    client.Deadline(2),
                )

                self.assertEqual(result, {"value": 42})

    def test_collection_and_notifications_import_without_tool_boundary(
        self,
    ) -> None:
        probe = """
import importlib
import sys

class BlockAgent:
    def find_spec(
        self, fullname: str, path: object, target: object = None
    ) -> None:
        if fullname.split(".")[0] in {"investigator", "tool_boundary"}:
            raise AssertionError("Collection imported agent code")

blocker = BlockAgent()
sys.meta_path.insert(0, blocker)
for module in (
    "collector.providers.aws.identity",
    "collector.audit",
    "collector.providers.aws.client",
    "collector.providers.aws.process",
    "collector.registered",
    "collector.connectors.cloudwatch",
    "collector.collection",
    "collector.configure",
    "collector.poll",
):
    importlib.import_module(module)
assert not any(name.startswith("investigator.runtime") for name in sys.modules)
assert "incidents.queue" not in sys.modules
sys.meta_path.remove(blocker)
importlib.import_module("investigator.runtime.notifications")
assert "tool_boundary" not in sys.modules
"""
        result = subprocess.run(
            [sys.executable, "-E", "-c", probe],
            cwd=Path(__file__).resolve().parents[2],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )

        self.assertEqual(result.returncode, 0, result.stderr)

    def test_aws_clients_enforce_time_and_output_bounds(self) -> None:
        for client, error_class in (
            (collection_aws, CollectionError),
            (notification_aws, notification_aws.AwsCallError),
        ):
            with self.subTest(client=client.__name__):
                for script, seconds, code in (
                    ("import time\ntime.sleep(5)", 0.1, "execution_timeout"),
                    (
                        "import sys\nsys.stdout.write('x' * 2200000)",
                        2,
                        "upstream_response_too_large",
                    ),
                ):
                    started = time.monotonic()

                    with self.assertRaises(error_class) as raised:
                        client.run_json(
                            [sys.executable, "-c", script],
                            os.environ.copy(),
                            client.Deadline(seconds),
                        )

                    self.assertEqual(raised.exception.code, code)
                    self.assertLess(time.monotonic() - started, 3)

    def test_provider_failures_expose_only_safe_codes(self) -> None:
        for client, error_class in (
            (collection_aws, CollectionError),
            (notification_aws, notification_aws.AwsCallError),
        ):
            with self.subTest(client=client.__name__):
                for script, code in (
                    (
                        "import sys\n"
                        "sys.stderr.write('(AccessDenied) private details')\n"
                        "sys.exit(1)",
                        "access_denied",
                    ),
                    (
                        "import sys\nsys.stdout.write('private invalid JSON')",
                        "invalid_aws_response",
                    ),
                    (
                        "import sys\n"
                        'sys.stdout.write(\'{"value":1,"value":2}\')',
                        "invalid_aws_response",
                    ),
                    (
                        "import sys\nsys.stdout.write('{\"value\":NaN}')",
                        "invalid_aws_response",
                    ),
                ):
                    with self.assertRaises(error_class) as raised:
                        client.run_json(
                            [sys.executable, "-c", script],
                            os.environ.copy(),
                            client.Deadline(2),
                        )

                    self.assertEqual(raised.exception.code, code)
                    self.assertNotIn("private", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
