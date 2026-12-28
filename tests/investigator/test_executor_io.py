import os
import socket
import sys
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import patch

from aws_access.configuration import AccessPolicy
from tool_boundary.loader import load_tools
from tool_boundary.models import IncidentContext
from tool_boundary.policy import RequestPolicy
from tool_boundary.process import Deadline, run_json
from tool_boundary.providers.aws import AwsBackend
from tool_boundary.validation import wall_time_ms
from tool_boundary.wire import ExecutionError, decode, receive

from .test_executor import CONFIG, RUN_ID


class ExecutorIoTests(unittest.TestCase):
    def test_wire_rejects_duplicate_fields_oversize_and_trailing_requests(
        self,
    ) -> None:
        for payload, code in (
            (b'{"tool":1,"tool":2}\n', "invalid_json"),
            (b"x" * 8193, "request_too_large"),
            (b"{}\n{}\n", "invalid_frame"),
            (b"{invalid}\n", "invalid_json"),
        ):
            left, right = socket.socketpair()

            with left, right, ThreadPoolExecutor(max_workers=1) as workers:
                left.settimeout(2)
                sent = workers.submit(left.sendall, payload)

                with self.assertRaises(ExecutionError) as caught:
                    receive(right)

                sent.result(timeout=2)

                self.assertEqual(caught.exception.code, code)

        with self.assertRaises(ExecutionError):
            decode(b"[" * 2000)

    def deadline(self, seconds: float = 2) -> Deadline:
        return Deadline(seconds, wall_time_ms() + 10_000, wall_time_ms)

    def test_pipe_output_limit_and_timeout_stop_child_process(self) -> None:
        for script, seconds, code in (
            ("import time\ntime.sleep(5)", 0.1, "execution_timeout"),
            (
                "import sys\nsys.stdout.write('x' * 2200000)",
                2,
                "upstream_response_too_large",
            ),
        ):
            started = time.monotonic()

            with self.assertRaises(ExecutionError) as caught:
                run_json(
                    [sys.executable, "-c", script],
                    os.environ.copy(),
                    self.deadline(seconds),
                )

            self.assertEqual(caught.exception.code, code)
            self.assertLess(time.monotonic() - started, 3)

    def test_cli_errors_preserve_denied_vs_missing_without_raw_stderr(
        self,
    ) -> None:
        for marker, expected in (
            ("AccessDenied", "access_denied"),
            ("NoSuchKey", "not_found"),
            ("PrivateFailure", "aws_failure"),
        ):
            script = (
                "import sys\n"
                f"sys.stderr.write('An error occurred ({marker}): secret')\n"
                "sys.exit(1)"
            )

            with self.assertRaises(ExecutionError) as caught:
                run_json(
                    [sys.executable, "-c", script],
                    os.environ.copy(),
                    self.deadline(),
                )

            self.assertEqual(caught.exception.code, expected)
            self.assertNotIn("secret", str(caught.exception))

    def test_fresh_environment_ignores_saved_profiles_and_endpoint_overrides(
        self,
    ) -> None:
        with patch.dict(
            os.environ,
            {
                "AWS_PROFILE": "operator",
                "AWS_ENDPOINT_URL": "http://untrusted",
                "HTTPS_PROXY": "http://proxy",
                "AWS_ACCESS_KEY_ID": "operator-key",
            },
        ):
            environment = AccessPolicy.load(CONFIG).environment()

        for field in (
            "AWS_PROFILE",
            "AWS_ENDPOINT_URL",
            "AWS_ACCESS_KEY_ID",
            "HTTPS_PROXY",
        ):
            self.assertNotIn(field, environment)
        self.assertEqual(
            environment["AWS_SHARED_CREDENTIALS_FILE"], "/dev/null"
        )

    def test_backend_validates_both_identities_and_never_uses_host_for_reads(
        self,
    ) -> None:
        calls = []

        def runner(
            command: list[str],
            environment: dict[str, str],
            deadline: Deadline,
            **kwargs: Any,
        ) -> dict[str, Any]:
            calls.append((command, dict(environment)))
            operation = command[2]

            if operation == "export-credentials":
                return {
                    "Version": 1,
                    "AccessKeyId": "host-id",
                    "SecretAccessKey": "host-secret",
                }

            if operation == "get-caller-identity":
                role = (
                    "test-investigator"
                    if environment.get("AWS_ACCESS_KEY_ID") == "temporary-id"
                    else "test-observer"
                )

                return {
                    "Account": CONFIG["account_id"],
                    "UserId": "AROTEST:session",
                    "Arn": (
                        f"arn:aws:sts::{CONFIG['account_id']}:"
                        f"assumed-role/{role}/session"
                    ),
                }

            if operation == "assume-role":
                return {
                    "Credentials": {
                        "AccessKeyId": "temporary-id",
                        "SecretAccessKey": "temporary-secret",
                        "SessionToken": "temporary-token",
                        "Expiration": (
                            datetime.now(UTC) + timedelta(minutes=15)
                        ).isoformat(),
                    }
                }

            return {"events": []}

        backend = AwsBackend(CONFIG, runner=runner)
        environment = backend.authenticate(self.deadline())

        self.assertEqual(environment["AWS_EC2_METADATA_DISABLED"], "true")

        context = IncidentContext(
            CONFIG["account_id"],
            CONFIG["region"],
            CONFIG["bucket"],
            CONFIG["log_group"],
            RUN_ID,
            (),
            wall_time_ms(),
            wall_time_ms() + 60_000,
        )

        action = RequestPolicy(
            context, providers=load_tools(CONFIG)
        ).authorize(
            {"tool": "search_run_logs", "arguments": {"run_id": RUN_ID}}
        )

        backend.execute(action, environment, self.deadline())

        command, environment = calls[-1]

        self.assertEqual(
            command[:3], ["/usr/bin/aws", "logs", "filter-log-events"]
        )
        self.assertIn("--no-paginate", command)
        self.assertIn("--no-unmask", command)
        self.assertIn(RUN_ID, command[command.index("--filter-pattern") + 1])
        self.assertEqual(environment["AWS_ACCESS_KEY_ID"], "temporary-id")
        self.assertNotIn("temporary-secret", " ".join(command))

    def test_wrong_host_identity_stops_before_assuming_role(self) -> None:
        calls = []

        def runner(*args: object, **kwargs: object) -> dict[str, Any]:
            calls.append(args)
            command = args[0]
            if isinstance(command, list) and "export-credentials" in command:
                return {
                    "Version": 1,
                    "AccessKeyId": "host-id",
                    "SecretAccessKey": "host-secret",
                }
            return {"Account": "999999999999", "Arn": "wrong-role"}

        with self.assertRaises(ExecutionError) as caught:
            AwsBackend(CONFIG, runner).authenticate(self.deadline())

        self.assertEqual(caught.exception.code, "unexpected_aws_identity")
        self.assertEqual(len(calls), 2)

    def test_s3_read_uses_required_explicit_flags_and_a_bounded_private_file(
        self,
    ) -> None:
        calls = []

        def runner(
            command: list[str],
            environment: dict[str, str],
            deadline: Deadline,
            **kwargs: Any,
        ) -> dict[str, Any]:
            calls.append(command)

            self.assertEqual(kwargs["body_limit"], 1024)

            kwargs["body"].write_bytes(b"{}")

            return {"ContentRange": "bytes 0-1/2"}

        context = IncidentContext(
            CONFIG["account_id"],
            CONFIG["region"],
            CONFIG["bucket"],
            CONFIG["log_group"],
            RUN_ID,
            (),
            wall_time_ms(),
            wall_time_ms() + 60_000,
        )

        action = RequestPolicy(
            context, providers=load_tools(CONFIG)
        ).authorize(
            {
                "tool": "read_run_object",
                "arguments": {
                    "run_id": RUN_ID,
                    "kind": "input",
                    "max_bytes": 1024,
                },
            }
        )

        _, body = AwsBackend(CONFIG, runner).execute(
            action, {}, self.deadline()
        )

        self.assertEqual(body, b"{}")

        command = calls[0]

        self.assertEqual(
            command[command.index("--bucket") + 1], CONFIG["bucket"]
        )
        self.assertEqual(
            command[command.index("--key") + 1], f"input/{RUN_ID}.json"
        )
        self.assertEqual(command[command.index("--range") + 1], "bytes=0-1023")
        self.assertEqual(
            command[command.index("--expected-bucket-owner") + 1],
            CONFIG["account_id"],
        )


if __name__ == "__main__":
    unittest.main()
