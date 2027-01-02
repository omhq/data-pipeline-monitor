import unittest
from typing import Any
from unittest.mock import patch

from connectors.approved import Approved
from connectors.command_line import split_command
from connectors.errors import ReadError, TooMuch
from engine.records import Record
from nodes.node import Node
from observations.configuration import InvalidConfiguration

from .support import AWS, MINUTE, approved, span

METRICS = "cloudwatch get-metric-statistics"
ALLOWED = {**AWS, "commands": [METRICS, "sqs get-queue-attributes"]}


class CommandTests(unittest.TestCase):
    def setUp(self) -> None:
        self.found: Approved = approved(aws=ALLOWED)
        self.answer: dict[str, Any] = {}

    def read(self, command: str, **settings: Any) -> list[Record]:
        node = Node.create(
            {"connector": "aws", "command": command, **settings}, self.found
        )

        with patch(
            "collector.providers.aws.client.AwsClient.call",
            return_value=self.answer,
        ) as self.call:
            return list(node.records(span(0, 9 * MINUTE)))

    def test_a_list_in_the_answer_becomes_records(self) -> None:
        self.answer = {
            "Datapoints": [
                {"Timestamp": "1970-01-01T00:01:00+00:00", "Sum": 5.0},
                {"Timestamp": "1970-01-01T00:20:00+00:00", "Sum": 6.0},
            ]
        }
        [found] = self.read(
            f"aws {METRICS} --start-time :start --end-time=:end "
            "--statistics Sum Average --dimensions Name=QueueName,Value=a",
            records="Datapoints",
            time="Timestamp",
        )
        self.assertEqual((found.time_ms, found.fields["Sum"]), (MINUTE, 5.0))
        self.assertEqual(
            self.call.call_args.args[:3],
            (
                "cloudwatch",
                "get-metric-statistics",
                [
                    "--start-time=1970-01-01T00:00:00.000Z",
                    "--end-time=1970-01-01T00:09:00.000Z",
                    '--statistics=["Sum", "Average"]',
                    "--dimensions=Name=QueueName,Value=a",
                ],
            ),
        )

    def test_an_answer_without_a_time_counts_as_the_end(self) -> None:
        self.answer = {"Attributes": {"ApproximateNumberOfMessages": "3"}}
        [found] = self.read(
            "sqs get-queue-attributes --queue-url q",
            records="Attributes",
            time="end",
        )
        self.assertEqual(found.time_ms, 9 * MINUTE - 1)

    def test_part_of_an_answer_is_never_taken_for_all_of_it(self) -> None:
        for answer in ({"NextToken": "x"}, {"IsTruncated": True}):
            self.answer = answer

            with self.assertRaises(TooMuch):
                self.read(METRICS, time="end")

        self.answer = {"Other": []}

        with self.assertRaisesRegex(ReadError, "no_records"):
            self.read(METRICS, records="Datapoints")

    def test_only_approved_commands_and_options_run(self) -> None:
        for command, message in (
            ("sqs purge-queue --queue-url q", "allows these commands"),
            (f"{METRICS} extra", "allows these commands"),
            (f"{METRICS} --endpoint-url http://x", "Leave out --endpoint"),
            (f"{METRICS} --endpoint http://x", "Leave out --endpoint"),
            (f"{METRICS} --prof=x", "Leave out --prof"),
            (f"{METRICS} --cli-input-json x", "Leave out --cli-input"),
            (f"{METRICS} --unit 'x", "Close every quote"),
            (f"{METRICS} --dimensions Name=a Name=b", "one JSON list"),
        ):
            with (
                self.subTest(command=command),
                self.assertRaisesRegex(InvalidConfiguration, message),
            ):
                self.read(command)

    def test_the_aws_cli_is_never_given_a_local_file(self) -> None:
        for value in ("file:///config/aws.json", "fileb://x"):
            with self.assertRaisesRegex(ReadError, "unsupported_name"):
                self.read(f"{METRICS} --metric-name {value}")

    def test_a_shell_is_never_involved(self) -> None:
        self.assertEqual(
            split_command("sqs x --a '$(rm) ; b' --c d /tmp/out")[1],
            ["--a=$(rm) ; b", '--c=["d", "/tmp/out"]'],
        )

    def test_commands_that_write_or_return_secrets_are_refused(self) -> None:
        for command in (
            "sqs delete-queue",
            "sqs receive-message",
            "sqs",
            "s3 rm",
            "secretsmanager get-secret-value",
            "ssm get-parameter",
            "sts get-session-token",
            "ecr get-login-password",
        ):
            with (
                self.subTest(command=command),
                self.assertRaisesRegex(InvalidConfiguration, "commands: "),
            ):
                approved(aws={**AWS, "commands": [command]})


if __name__ == "__main__":
    unittest.main()
