import json
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch

from evals.pipeline_fixtures import PipelineFixture
from pipeline.producer.handler import handler, scheduled_minute


class PreconditionFailed(RuntimeError):
    """Model the provider's conditional-write failure without its SDK."""

    response = {"Error": {"Code": "PreconditionFailed"}}


class ProducerTests(unittest.TestCase):
    def test_producer_uploads_input_without_processing_it(self) -> None:
        fixture = PipelineFixture()
        result = fixture.produce()

        self.assertEqual(list(fixture.objects), [result["input_key"]])
        self.assertEqual(fixture.objects[result["input_key"]][0]["amount"], 10)
        self.assertEqual(result["record_count"], 5)
        self.assertEqual(fixture.reads, [])
        self.assertTrue(result["created"])

        for entry in fixture.entries:
            self.assertEqual(entry["component"], "producer")
            self.assertEqual(entry["run_id"], result["run_id"])

            timestamp = datetime.fromisoformat(entry["timestamp"])

            self.assertIsNotNone(timestamp.tzinfo)
            self.assertEqual(timestamp.utcoffset(), timedelta(0))

    def test_redelivery_preserves_original_input_even_if_scenario_changes(
        self,
    ) -> None:
        fixture = PipelineFixture()
        first = fixture.produce("malformed")
        second = fixture.produce("success")

        self.assertEqual(first["run_id"], second["run_id"])
        self.assertFalse(second["created"])
        self.assertEqual(
            fixture.objects[first["input_key"]][2]["amount"], "not-a-number"
        )

    def test_random_fault_is_deterministic_for_the_occurrence(self) -> None:
        first = PipelineFixture()
        second = PipelineFixture()

        first_result = first.produce("random")
        second_result = second.produce("random")

        self.assertEqual(first_result["run_id"], second_result["run_id"])
        self.assertEqual(first.objects, second.objects)

    def test_failed_upload_logs_no_success_or_provider_body(self) -> None:
        fixture = PipelineFixture()
        fixture.fail_prefix = "input/"

        with self.assertRaisesRegex(RuntimeError, "input upload failed"):
            fixture.produce()

        self.assertEqual(fixture.objects, {})
        self.assertEqual(fixture.entries[-1]["status"], "failed")
        self.assertNotIn(
            "private provider response", json.dumps(fixture.entries)
        )
        self.assertNotIn(
            "input_written", [entry["event"] for entry in fixture.entries]
        )

    def test_sdk_upload_is_conditional_and_stays_in_the_configured_bucket(
        self,
    ) -> None:
        fixture = PipelineFixture()
        client = Mock()
        boto3 = SimpleNamespace(client=Mock(return_value=client))

        with (
            patch("pipeline.producer.handler.boto3", boto3),
            patch.dict("os.environ", {"EVIDENCE_BUCKET": "approved-bucket"}),
        ):
            result = fixture.capture(
                handler,
                {"scheduled_at": "2026-01-01T00:00:00Z"},
                SimpleNamespace(aws_request_id="request-1"),
            )

        arguments = client.put_object.call_args.kwargs

        self.assertEqual(arguments["Bucket"], "approved-bucket")
        self.assertEqual(arguments["Key"], result["input_key"])
        self.assertEqual(arguments["IfNoneMatch"], "*")
        client.get_object.assert_not_called()

    def test_runs_are_named_by_the_scheduled_minute(self) -> None:
        for value in (
            "2026-01-01T00:00:00Z",
            "2026-01-01T00:00:43Z",
            "2026-01-01T00:00:00.000Z",
        ):
            self.assertEqual(scheduled_minute(value), "2026-01-01T00:00:00Z")

        with self.assertRaises(ValueError):
            scheduled_minute(None)

    def test_existing_sdk_input_is_acknowledged_without_overwriting_it(
        self,
    ) -> None:
        fixture = PipelineFixture()
        error = PreconditionFailed("private provider response")

        client = Mock()
        client.put_object.side_effect = error
        boto3 = SimpleNamespace(client=Mock(return_value=client))

        with (
            patch("pipeline.producer.handler.boto3", boto3),
            patch.dict("os.environ", {"EVIDENCE_BUCKET": "approved-bucket"}),
        ):
            result = fixture.capture(
                handler,
                {"scheduled_at": "2026-01-01T00:00:00Z"},
                SimpleNamespace(aws_request_id="request-1"),
            )

        self.assertFalse(result["created"])
        self.assertNotIn(
            "private provider response", json.dumps(fixture.entries)
        )


if __name__ == "__main__":
    unittest.main()
