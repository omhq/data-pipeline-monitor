import io
import json
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch

from evals.pipeline_fixtures import (
    BUCKET,
    ETAG,
    QUEUE_ARN,
    PipelineFixture,
)
from incidents.database import connect
from investigator.intake import publish_event
from monitor.configure import TEMPLATES
from monitor.log_rules.definition import load
from monitor.log_rules.detection import detect
from monitor.log_rules.matching import Matcher
from pipeline.processor.handler import handler
from pipeline.processor.processing import (
    MAX_INPUT_BYTES,
    InvalidInput,
    transform,
)


class ProcessorTests(unittest.TestCase):
    def test_batch_identifiers_are_validated_before_any_object_reads(
        self,
    ) -> None:
        fixture = PipelineFixture()
        message = fixture.message("input/" + "a" * 24 + ".json")

        for invalid in (None, "", True, 1, []):
            with self.subTest(identifier=invalid):
                with self.assertRaises(RuntimeError):
                    fixture.process(
                        [message, {**message, "messageId": invalid}]
                    )

        with self.assertRaisesRegex(RuntimeError, "unique"):
            fixture.process([message, message])

        self.assertEqual(fixture.reads, [])
        self.assertEqual(fixture.objects, {})

    def test_sqs_message_loads_input_and_writes_transformed_output(
        self,
    ) -> None:
        fixture = PipelineFixture()
        produced = fixture.produce()
        original = fixture.objects[produced["input_key"]]

        result = fixture.process([fixture.message(produced["input_key"])])

        self.assertEqual(result, {"batchItemFailures": []})

        output = fixture.objects[f"output/{produced['run_id']}.json"]

        self.assertEqual(
            [row["amount_doubled"] for row in output], [20, 40, 60, 80, 100]
        )
        self.assertEqual(fixture.objects[produced["input_key"]], original)
        self.assertEqual(fixture.reads, [(produced["input_key"], ETAG)])

        for entry in fixture.entries:
            if entry.get("component") != "processor":
                continue

            timestamp = datetime.fromisoformat(entry["timestamp"])
            self.assertIsNotNone(timestamp.tzinfo)
            self.assertEqual(timestamp.utcoffset(), timedelta(0))

            if "run_id" in entry:
                self.assertEqual(entry["run_id"], produced["run_id"])

        evidence = self.findings(fixture)[0]

        self.assertEqual(evidence["status"], "succeeded")
        self.assertEqual(
            evidence,
            {
                **fixture.objects[evidence["log_key"]],
                "level": "INFO",
                "logger": "pipeline.processor.processing",
            },
        )

    def findings(self, fixture: PipelineFixture) -> list[dict[str, Any]]:
        return [entry for entry in fixture.entries if "log_key" in entry]

    def test_mixed_batch_retries_only_failed_message(self) -> None:
        fixture = PipelineFixture()
        valid = fixture.produce("success", "valid-occurrence")
        invalid = fixture.produce("malformed", "invalid-occurrence")

        result = fixture.process(
            [
                fixture.message(valid["input_key"], "valid-message"),
                fixture.message(invalid["input_key"], "invalid-message"),
            ]
        )

        self.assertEqual(
            result,
            {"batchItemFailures": [{"itemIdentifier": "invalid-message"}]},
        )
        self.assertIn(f"output/{valid['run_id']}.json", fixture.objects)
        self.assertNotIn(f"output/{invalid['run_id']}.json", fixture.objects)

        failed = next(
            entry
            for entry in self.findings(fixture)
            if entry["status"] == "failed"
        )

        self.assertEqual(failed["stage"], "validate")
        self.assertEqual(failed["error"], "record[2].amount must be numeric")

    def test_duplicate_notifications_keep_output_and_separate_attempts(
        self,
    ) -> None:
        fixture = PipelineFixture()
        produced = fixture.produce()
        message = fixture.message(produced["input_key"])

        fixture.process([message], "request-1")
        first_output = fixture.objects[f"output/{produced['run_id']}.json"]

        fixture.process([message], "request-2")

        self.assertEqual(
            fixture.objects[f"output/{produced['run_id']}.json"], first_output
        )

        first, second = self.findings(fixture)

        self.assertEqual(first["run_id"], second["run_id"])
        self.assertNotEqual(first["log_key"], second["log_key"])

    def test_retries_keep_one_incident_with_terminal_failure_evidence(
        self,
    ) -> None:
        fixture = PipelineFixture()
        produced = fixture.produce("malformed")
        message = fixture.message(produced["input_key"])

        fixture.process([message], "request-1")
        fixture.process([message], "request-2")

        database = connect(":memory:")
        self.addCleanup(database.close)
        definition = load(TEMPLATES / "log-rules.yaml")
        source = {
            "key": "a" * 64,
            "account": QUEUE_ARN.split(":")[4],
            "connector": "cloudwatch_logs",
            "region": "us-east-1",
            "location": "/aws/lambda/processor",
        }

        events = [
            {
                "eventId": str(index),
                "timestamp": int(
                    datetime.fromisoformat(entry["timestamp"]).timestamp()
                    * 1000
                ),
                "logStreamName": "test-processor",
                "message": json.dumps(entry),
            }
            for index, entry in enumerate(fixture.entries)
        ]

        with Matcher(definition["rules"]) as matcher:
            matches = matcher.match([entry["message"] for entry in events])

        with database:
            for entry, matched in zip(events, matches):
                if not matched:
                    continue

                publish_event(
                    database,
                    detect(
                        "processor_logs",
                        source,
                        entry,
                        matched,
                        definition["rules"],
                        100,
                        definition["investigation"],
                    ),
                )

        rows = database.execute("SELECT * FROM incidents").fetchall()

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["id"], produced["run_id"])

        recorded = json.loads(rows[0]["evidence"])

        self.assertEqual(recorded["input_key"], produced["input_key"])
        self.assertEqual(recorded["stage"], "validate")
        self.assertIn("log_key", recorded)
        self.assertEqual(
            database.execute("SELECT COUNT(*) FROM log_matches").fetchone()[0],
            2,
        )

    def test_failed_reads_writes_and_evidence_persistence_retry_safely(
        self,
    ) -> None:
        for failure in ("read", "output/", "runs/"):
            with self.subTest(failure=failure):
                fixture = PipelineFixture()
                produced = fixture.produce()
                fixture.fail_read = failure == "read"
                fixture.fail_prefix = None if failure == "read" else failure

                result = fixture.process(
                    [fixture.message(produced["input_key"])]
                )

                self.assertEqual(
                    result["batchItemFailures"],
                    [{"itemIdentifier": "message-1"}],
                )

                evidence = self.findings(fixture)[0]

                self.assertEqual(evidence["status"], "failed")
                self.assertNotIn(
                    "private provider response", json.dumps(fixture.entries)
                )

                output_key = f"output/{produced['run_id']}.json"

                if failure == "runs/":
                    self.assertIn(output_key, fixture.objects)
                    self.assertEqual(evidence["stage"], "write_evidence")
                else:
                    self.assertNotIn(output_key, fixture.objects)
                    self.assertNotIn(
                        "output_written",
                        [entry.get("event") for entry in fixture.entries],
                    )

    def test_unapproved_or_malformed_notifications_never_read_s3(self) -> None:
        for invalid in ("bucket", "prefix", "body", "source", "etag", "empty"):
            with self.subTest(invalid=invalid):
                fixture = PipelineFixture()
                message = fixture.message("input/" + "a" * 24 + ".json")
                notification = json.loads(message["body"])
                record = notification["Records"][0]

                if invalid == "bucket":
                    record["s3"]["bucket"]["name"] = "unapproved"
                elif invalid == "prefix":
                    record["s3"]["object"]["key"] = (
                        "output/" + "a" * 24 + ".json"
                    )
                elif invalid == "source":
                    message["eventSourceARN"] = "unapproved"
                elif invalid == "etag":
                    record["s3"]["object"]["eTag"] = "invalid"
                elif invalid == "empty":
                    notification["Records"] = []

                message["body"] = (
                    "not JSON"
                    if invalid == "body"
                    else json.dumps(notification)
                )

                result = fixture.process([message])

                self.assertEqual(
                    result["batchItemFailures"],
                    [{"itemIdentifier": "message-1"}],
                )
                self.assertEqual(fixture.reads, [])
                self.assertEqual(fixture.objects, {})

    def test_s3_configuration_test_is_acknowledged_without_processing(
        self,
    ) -> None:
        fixture = PipelineFixture()
        message = fixture.message("unused")
        message["body"] = json.dumps(
            {"Service": "Amazon S3", "Event": "s3:TestEvent", "Bucket": BUCKET}
        )

        self.assertEqual(fixture.process([message]), {"batchItemFailures": []})
        self.assertEqual(fixture.objects, {})
        self.assertEqual(fixture.reads, [])

    def test_all_s3_records_are_processed_before_retrying_the_message(
        self,
    ) -> None:
        fixture = PipelineFixture()
        valid = fixture.produce("success", "valid")
        invalid = fixture.produce("malformed", "invalid")
        message = fixture.message(valid["input_key"])
        notification = json.loads(message["body"])
        notification["Records"].extend(
            json.loads(fixture.message(invalid["input_key"])["body"])[
                "Records"
            ]
        )
        message["body"] = json.dumps(notification)

        result = fixture.process([message])

        self.assertEqual(len(self.findings(fixture)), 2)
        self.assertEqual(
            result["batchItemFailures"], [{"itemIdentifier": "message-1"}]
        )

    def test_invalid_inputs_are_rejected_without_exposing_record_contents(
        self,
    ) -> None:
        for body in (
            b"not JSON",
            b"{}",
            b"[]",
            b"[null]",
            b'[{"amount": true}]',
            b'[{"amount": NaN}]',
            b'[{"amount": Infinity}]',
            b'[{"amount": 1e308}]',
            b"x" * (MAX_INPUT_BYTES + 1),
        ):
            with self.subTest(body=body[:40]):
                with self.assertRaises(InvalidInput):
                    transform(body)

    def test_sdk_reads_the_notified_etag_and_closes_the_bounded_stream(
        self,
    ) -> None:
        fixture = PipelineFixture()
        produced = fixture.produce()
        body = io.BytesIO(
            json.dumps(fixture.objects[produced["input_key"]]).encode()
        )

        client = Mock()
        client.get_object.return_value = {"Body": body}
        boto3 = SimpleNamespace(client=Mock(return_value=client))

        with (
            patch("pipeline.processor.handler.boto3", boto3),
            patch.dict(
                "os.environ",
                {"EVIDENCE_BUCKET": BUCKET, "PROCESSOR_QUEUE_ARN": QUEUE_ARN},
            ),
        ):
            result = fixture.capture(
                handler,
                {"Records": [fixture.message(produced["input_key"])]},
                SimpleNamespace(aws_request_id="request-1"),
            )

        self.assertEqual(result, {"batchItemFailures": []})
        client.get_object.assert_called_once_with(
            Bucket=BUCKET, Key=produced["input_key"], IfMatch=f'"{ETAG}"'
        )
        self.assertTrue(body.closed)
        self.assertEqual(client.put_object.call_count, 2)


if __name__ == "__main__":
    unittest.main()
