import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

from incidents.database import connect as connect_incidents
from incidents.queue import claim, finish
from investigator.runtime import notification_store as store
from investigator.runtime import notifications
from investigator.runtime.locking import investigation_lock
from investigator.runtime.notification_aws import AwsCallError

from .test_collector import RUN, event, finding, ingest
from .test_executor import CONFIG

OPERATIONS = {
    "account_id": CONFIG["account_id"],
    "region": CONFIG["region"],
    "alert_topic_arn": (
        f"arn:aws:sns:{CONFIG['region']}:{CONFIG['account_id']}:lab"
    ),
    "notification_role_arn": CONFIG["host_role_arn"],
    "authentication": {
        "source": "instance",
        "principal_arn": CONFIG["host_role_arn"],
    },
    "finding_notifications_enabled": True,
}
SETTINGS = notifications.NotificationConfig.load(OPERATIONS)


def message(incident_id: str = RUN) -> store.Message:
    return {
        "incident_id": incident_id,
        "subject": "Hermes report",
        "message": "Prose",
    }


class NotificationTests(unittest.TestCase):
    def database(self, root: Path) -> sqlite3.Connection:
        findings = root / "findings"
        findings.mkdir()
        (root / "operations.json").write_text(json.dumps(OPERATIONS))
        db = connect_incidents(findings / "incidents.sqlite3")
        self.addCleanup(db.close)

        return db

    def run_cli(self, root: Path, *arguments: str) -> Mock:
        publisher = Mock()
        publisher.publish.return_value = "sns-message-id"

        with (
            patch(
                "sys.argv", ["notifications", "--root", str(root), *arguments]
            ),
            patch.object(notifications, "Publisher", return_value=publisher),
            patch.object(notifications.os, "umask"),
        ):
            notifications.main()

        return publisher

    def test_initialization_skips_history_and_new_reports_send_once(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            db = self.database(root)
            ingest(db, [event()], 100)
            row = claim(db, 100, incident_id=RUN)
            assert row is not None
            finish(
                db,
                RUN,
                claim_token=row["claim_token"],
                finding=finding(),
                now=101,
            )

            self.run_cli(root).publish.assert_not_called()

            next_id = "d" * 24
            ingest(db, [event(next_id)], 200)
            value = {**finding(), "run_id": next_id}
            row = claim(db, 200, incident_id=next_id)
            assert row is not None
            finish(
                db,
                next_id,
                claim_token=row["claim_token"],
                finding=value,
                now=201,
            )
            publisher = self.run_cli(root)
            publisher.publish.assert_called_once()
            subject, body = publisher.publish.call_args.args
            self.assertIn("Hermes [error]: Invalid amount", subject)
            self.assertTrue(body.startswith("Invalid amount\n\nInput record"))
            self.assertIn(value["proposed_action"], body)
            self.assertIn(value["uncertainty"], body)
            self.assertIn(f"Incident: {next_id}", body)
            self.assertIn("Detected (UTC): 1970-01-01T00:03:20+00:00", body)
            self.assertNotIn('"evidence"', body)

            self.run_cli(root).publish.assert_not_called()

            with closing(
                store.connect(root / "findings" / store.DATABASE_NAME)
            ) as state:
                rows = state.execute("""
                    SELECT incident_id, status, attempts, message_id
                    FROM deliveries ORDER BY rowid
                    """).fetchall()

                self.assertEqual(
                    [tuple(row) for row in rows],
                    [
                        (RUN, "historical", 0, None),
                        (next_id, "sent", 1, "sns-message-id"),
                    ],
                )

    def test_pending_and_ineligible_accounts_never_email(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            db = self.database(root)
            self.run_cli(root)
            ingest(db, [event()], 100)
            self.run_cli(root).publish.assert_not_called()
            row = claim(db, 100, incident_id=RUN)
            assert row is not None
            finish(
                db,
                RUN,
                claim_token=row["claim_token"],
                finding=finding(),
                now=101,
            )

            with db:
                db.execute("UPDATE incidents SET account_id = '999999999999'")

            self.run_cli(root).publish.assert_not_called()

    def test_busy_collector_does_not_block_report_delivery(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            db = self.database(root)
            ingest(db, [event()], 100)

            with investigation_lock(root / "findings/.poll.lock"):
                self.run_cli(root).publish.assert_not_called()

            self.run_cli(root)
            row = claim(db, 100, incident_id=RUN)
            assert row is not None
            finish(
                db,
                RUN,
                claim_token=row["claim_token"],
                finding=finding(),
                now=101,
            )
            with investigation_lock(root / "findings/.poll.lock"):
                self.run_cli(root).publish.assert_called_once()

    def test_explicit_historical_report_can_be_sent_once(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            db = self.database(root)
            ingest(db, [event()], 100)
            row = claim(db, 100, incident_id=RUN)
            assert row is not None
            finish(
                db,
                RUN,
                claim_token=row["claim_token"],
                finding=finding(),
                now=101,
            )

            self.run_cli(
                root, "--send-incident", RUN
            ).publish.assert_called_once()
            self.run_cli(
                root, "--send-incident", RUN
            ).publish.assert_not_called()

    def test_disabled_notifications_do_not_read_or_create_delivery_state(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.database(root)
            (root / "operations.json").write_text(
                json.dumps(
                    {**OPERATIONS, "finding_notifications_enabled": False}
                )
            )

            self.run_cli(root).publish.assert_not_called()
            self.assertFalse(
                (root / "findings" / store.DATABASE_NAME).exists()
            )

    def test_attempts_survive_crashes_and_stop_at_three(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "notifications.sqlite3"

            with closing(store.connect(path)) as db:
                store.enqueue(db, SETTINGS.topic_arn, [], 0)
                store.enqueue(db, SETTINGS.topic_arn, [message()], 1)
                self.assertIsNotNone(store.claim(db, SETTINGS.topic_arn, 1))

            with closing(store.connect(path)) as db:
                self.assertIsNone(store.claim(db, SETTINGS.topic_arn, 300))
                self.assertIsNotNone(store.claim(db, SETTINGS.topic_arn, 301))
                self.assertIsNotNone(store.claim(db, SETTINGS.topic_arn, 601))
                self.assertIsNone(store.claim(db, SETTINGS.topic_arn, 10000))
                row = db.execute(
                    "SELECT status, attempts FROM deliveries"
                ).fetchone()
                self.assertEqual(tuple(row), ("exhausted", 3))

    def test_global_rate_limit_and_failure_do_not_discard_payloads(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "notifications.sqlite3"

            with closing(store.connect(path)) as db:
                store.enqueue(db, SETTINGS.topic_arn, [], 0)
                store.enqueue(
                    db, SETTINGS.topic_arn, [message(), message("d" * 24)], 1
                )
                publisher = Mock()
                publisher.publish.side_effect = RuntimeError(
                    "private provider error"
                )

                with self.assertLogs(
                    notifications.LOGGER, level="WARNING"
                ) as logs:
                    notifications.deliver_one(db, SETTINGS, publisher, 1)

                self.assertNotIn(
                    "private provider error", " ".join(logs.output)
                )
                self.assertIsNone(store.claim(db, SETTINGS.topic_arn, 60))
                second = store.claim(db, SETTINGS.topic_arn, 61)
                assert second is not None
                self.assertEqual(second["incident_id"], "d" * 24)
                self.assertEqual(
                    db.execute("SELECT COUNT(*) FROM deliveries").fetchone()[
                        0
                    ],
                    2,
                )

    def test_configuration_and_identity_must_match_trusted_account_and_role(
        self,
    ) -> None:
        with self.assertRaisesRegex(ValueError, "configuration"):
            notifications.NotificationConfig.load(
                {
                    **OPERATIONS,
                    "alert_topic_arn": (
                        "arn:aws:sns:us-east-1:999999999999:lab"
                    ),
                }
            )

        runner = Mock(
            side_effect=[
                {
                    "Version": 1,
                    "AccessKeyId": "host-id",
                    "SecretAccessKey": "host-secret",
                },
                {
                    "Account": SETTINGS.account_id,
                    "Arn": "wrong-role",
                    "UserId": "AROWRONG",
                },
            ]
        )
        publisher = notifications.Publisher(SETTINGS, runner)

        with self.assertRaisesRegex(AwsCallError, "unexpected_aws_identity"):
            publisher.publish("Subject", "Agent prose")

        self.assertEqual(runner.call_count, 2)

    def test_publisher_uses_host_credentials_and_plain_text_sns_message(
        self,
    ) -> None:
        assert SETTINGS.authentication.principal_arn is not None
        role = SETTINGS.authentication.principal_arn.rsplit("/", 1)[-1]
        runner = Mock(
            side_effect=[
                {
                    "Version": 1,
                    "AccessKeyId": "host-id",
                    "SecretAccessKey": "host-secret",
                },
                {
                    "Account": SETTINGS.account_id,
                    "UserId": "AROHOST:instance",
                    "Arn": (
                        f"arn:aws:sts::{SETTINGS.account_id}:"
                        f"assumed-role/{role}/instance"
                    ),
                },
                {"MessageId": "message-id"},
            ]
        )
        publisher = notifications.Publisher(SETTINGS, runner)
        self.assertEqual(
            publisher.publish("Subject", "Agent prose"), "message-id"
        )
        command, environment, _ = runner.call_args.args
        self.assertIn("--message", command)
        self.assertEqual(
            command[command.index("--message") + 1], "Agent prose"
        )
        self.assertEqual(
            command[command.index("--topic-arn") + 1], SETTINGS.topic_arn
        )
        self.assertNotIn("--message-structure", command)
        self.assertEqual(environment["AWS_MAX_ATTEMPTS"], "1")
        self.assertEqual(
            environment["AWS_SHARED_CREDENTIALS_FILE"], "/dev/null"
        )
        self.assertEqual(environment["AWS_ACCESS_KEY_ID"], "host-id")

    def test_subject_has_no_control_characters_and_preserves_uncertainty(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            db = self.database(root)
            ingest(db, [event()], 100)
            value: dict[str, Any] = {
                **finding(),
                "summary": "Long\n\t\x01" + "x" * 200,
            }
            value["evidence"][0]["truncated"] = True
            value["evidence_warnings"] = [{"code": "partial_evidence"}]
            row = claim(db, 100, incident_id=RUN)
            assert row is not None
            finish(
                db, RUN, claim_token=row["claim_token"], finding=value, now=101
            )
            result = notifications.snapshot(
                root / "findings/incidents.sqlite3", SETTINGS
            )[0]
            self.assertLess(len(result["subject"]), 100)
            self.assertTrue(
                all(character.isprintable() for character in result["subject"])
            )
            self.assertIn(value["uncertainty"], result["message"])
            self.assertIn("1 partial; 1 limitations", result["message"])


if __name__ == "__main__":
    unittest.main()
