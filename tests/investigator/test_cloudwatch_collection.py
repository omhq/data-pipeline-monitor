import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import Mock

from botocore.session import Session
from botocore.validate import validate_parameters

from collector.connectors.cloudwatch import CloudWatchConnector, validate_page
from collector.execution import CollectionError, Deadline
from collector.providers.aws.client import AwsClient
from collector.providers.aws.identity import AwsIdentity
from collector.reader import ConnectorReader
from collector.registered import CONNECTORS
from observations.models import Page

from .test_executor import CONFIG


def log_event(
    event_id: str = "event-1", message: str | None = None
) -> dict[str, Any]:
    return {
        "eventId": event_id,
        "timestamp": 1000000,
        "ingestionTime": 1000001,
        "logStreamName": "worker-7",
        "message": message or "opening JDBC\nCaused by: Read timed out",
    }


class ReaderTests(unittest.TestCase):
    def test_collection_uses_its_own_credentials_and_explicit_pagination(
        self,
    ) -> None:
        access = AwsIdentity.load(CONFIG)
        runner = Mock(
            side_effect=[
                {
                    "Version": 1,
                    "AccessKeyId": "host-id",
                    "SecretAccessKey": "host-secret",
                },
                {
                    "Account": access.account_id,
                    "UserId": "AROTEST:session",
                    "Arn": (
                        f"arn:aws:sts::{access.account_id}:"
                        "assumed-role/test-observer/session"
                    ),
                },
                {
                    "Credentials": {
                        "AccessKeyId": "temporary-id",
                        "SecretAccessKey": "temporary-secret",
                        "SessionToken": "temporary-token",
                        "Expiration": (
                            datetime.now(UTC) + timedelta(minutes=15)
                        ).isoformat(),
                    }
                },
                {
                    "Account": access.account_id,
                    "UserId": "AROTEST:session",
                    "Arn": (
                        f"arn:aws:sts::{access.account_id}:"
                        "assumed-role/test-investigator/session"
                    ),
                },
                {"events": [], "nextToken": "next"},
                {"events": []},
            ]
        )
        audit = Mock()
        connector = CloudWatchConnector(CONFIG, AwsClient(access, runner))
        configured = CONNECTORS.configure(CONFIG)
        configured.instances[connector.name] = connector
        reader = ConnectorReader(configured, audit)
        source = connector.resolve(
            {
                "connector": "cloudwatch_logs",
                "region": access.region,
                "location": CONFIG["log_group"],
            }
        )

        self.assertEqual(
            reader.read(source, 900000, 1000000, None),
            Page((), "next"),
        )
        reader.read(source, 900000, 1000000, "next")

        command, environment, _ = runner.call_args.args

        self.assertEqual(
            command[:3], ["/usr/bin/aws", "logs", "filter-log-events"]
        )
        self.assertEqual(command[command.index("--filter-pattern") + 1], "")
        self.assertEqual(command[command.index("--next-token") + 1], "next")
        self.assertEqual(
            command[command.index("--log-group-name") + 1], CONFIG["log_group"]
        )
        self.assertIn("--no-paginate", command)
        self.assertIn("--no-unmask", command)
        shape = (
            Session()
            .get_service_model("logs")
            .operation_model("FilterLogEvents")
            .input_shape
        )
        assert shape is not None
        validate_parameters(
            {
                "logGroupName": command[command.index("--log-group-name") + 1],
                "startTime": int(command[command.index("--start-time") + 1]),
                "endTime": int(command[command.index("--end-time") + 1]),
                "filterPattern": command[
                    command.index("--filter-pattern") + 1
                ],
                "limit": int(command[command.index("--limit") + 1]),
                "nextToken": command[command.index("--next-token") + 1],
                "unmask": False,
            },
            shape,
        )
        self.assertEqual(environment["AWS_EC2_METADATA_DISABLED"], "true")
        self.assertEqual(environment["AWS_ACCESS_KEY_ID"], "temporary-id")
        self.assertIn(
            "data-pipeline-monitor", runner.call_args_list[2].args[0]
        )
        self.assertEqual(runner.call_count, 6)
        self.assertNotIn("temporary-secret", str(audit.mock_calls))

        source = replace(source, location="/other")

        with self.assertRaises(CollectionError):
            reader.read(source, 900000, 1000000, None)

        self.assertEqual(runner.call_count, 6)

    def test_missing_fields_and_out_of_window_events_are_not_empty_success(
        self,
    ) -> None:
        for response in (
            {},
            {"events": [dict(log_event(), timestamp=1)]},
            {"events": [dict(log_event(), message=7)]},
            {"events": [], "nextToken": ""},
        ):
            with self.subTest(response=response):
                with self.assertRaises(CollectionError):
                    validate_page(response, 900000, 1000000)

    def test_collection_config_does_not_require_agent_tool_settings(
        self,
    ) -> None:
        collection_only = {
            key: CONFIG[key]
            for key in (
                "account_id",
                "region",
                "log_group",
                "authentication",
            )
        }

        minimal = CloudWatchConnector(collection_only)
        complete = CloudWatchConnector(CONFIG)
        self.assertEqual(minimal.identity, complete.identity)
        self.assertEqual(minimal.groups, complete.groups)

    def test_wrong_host_or_assumed_identity_stops_collection(self) -> None:
        access = AwsIdentity.load(CONFIG)
        host = {
            "Account": access.account_id,
            "UserId": "AROHOST:session",
            "Arn": (
                f"arn:aws:sts::{access.account_id}:"
                "assumed-role/test-observer/session"
            ),
        }
        credentials = {
            "Credentials": {
                "AccessKeyId": "id",
                "SecretAccessKey": "secret",
                "SessionToken": "token",
                "Expiration": (
                    datetime.now(UTC) + timedelta(minutes=15)
                ).isoformat(),
            }
        }
        for responses in (
            [{"Account": "999999999999", "Arn": "wrong"}],
            [host, credentials, host],
        ):
            runner = Mock(
                side_effect=[
                    {
                        "Version": 1,
                        "AccessKeyId": "host-id",
                        "SecretAccessKey": "host-secret",
                    },
                    *responses,
                ]
            )
            reader = CloudWatchConnector(CONFIG, AwsClient(access, runner))

            with self.assertRaisesRegex(
                CollectionError, "unexpected_aws_identity"
            ):
                reader.read(
                    reader.resolve(
                        {
                            "connector": "cloudwatch_logs",
                            "region": access.region,
                            "location": CONFIG["log_group"],
                        }
                    ),
                    900000,
                    1000000,
                    None,
                    Deadline(60),
                )

            self.assertTrue(
                all(
                    call.args[0][1] in ("sts", "configure")
                    for call in runner.call_args_list
                )
            )


if __name__ == "__main__":
    unittest.main()
