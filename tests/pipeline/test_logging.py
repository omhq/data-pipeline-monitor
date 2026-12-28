import json
import unittest

from evals.pipeline_fixtures import PipelineFixture


class PipelineLoggingTests(unittest.TestCase):
    def test_processing_failures_have_error_level_without_provider_text(
        self,
    ) -> None:
        fixture = PipelineFixture()
        produced = fixture.produce()
        fixture.fail_read = True
        fixture.process([fixture.message(produced["input_key"])])

        failed = [
            item
            for item in fixture.entries
            if item.get("event") == "step_failed"
            or item.get("status") == "failed"
        ]
        self.assertEqual(len(failed), 2)
        self.assertTrue(all(item["level"] == "ERROR" for item in failed))
        self.assertNotIn(
            "private provider response", json.dumps(fixture.entries)
        )
        retries = [
            item
            for item in fixture.entries
            if item.get("event") == "message_finished"
        ]
        self.assertEqual(retries[0]["level"], "WARNING")
