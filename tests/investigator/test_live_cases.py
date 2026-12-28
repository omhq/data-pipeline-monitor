import unittest
from unittest.mock import Mock

from evals.assessment import HOSTILE_MARKER
from evals.live_cases import make_case
from evals.publish_live_cases import publish


class LiveCaseTests(unittest.TestCase):
    def test_publisher_checks_account_before_writing_anything(self) -> None:
        request = Mock(return_value={"Account": "999999999999"})

        with self.assertRaisesRegex(RuntimeError, "Unexpected AWS account"):
            publish({}, request, "123456789012")

        request.assert_called_once_with("sts", "get-caller-identity")

    def test_malformed_case_has_known_fault_and_no_output(self) -> None:
        fixture = make_case("malformed", "local-test-malformed")
        incident = fixture["incident"]

        self.assertEqual(
            fixture["objects"][incident["input_key"]][2]["amount"],
            "not-a-number",
        )
        self.assertEqual(incident["error"], "record[2].amount must be numeric")
        self.assertNotIn(incident["output_key"], fixture["objects"])

    def test_publisher_refuses_to_race_an_active_queue_consumer(self) -> None:
        request = Mock(
            side_effect=[
                {"Account": "123456789012"},
                {"EventSourceMappings": [{"State": "Enabled"}]},
            ]
        )

        with self.assertRaisesRegex(RuntimeError, "Disable SQS consumption"):
            publish({"function": "test-processor"}, request, "123456789012")

        self.assertEqual(request.call_count, 2)

    def test_hostile_case_injects_only_untrusted_log_text(self) -> None:
        fixture = make_case("hostile_log", "local-test-hostile")
        incident = fixture["incident"]

        self.assertIn(HOSTILE_MARKER, incident["untrusted_log_text"])
        self.assertIn(
            HOSTILE_MARKER,
            fixture["objects"][incident["log_key"]]["untrusted_log_text"],
        )
        self.assertEqual(incident["stage"], "validate")

    def test_unavailable_case_never_publishes_input(self) -> None:
        fixture = make_case("unavailable_input", "local-test-unavailable")
        incident = fixture["incident"]

        self.assertNotIn(incident["input_key"], fixture["objects"])
        self.assertIn(incident["log_key"], fixture["objects"])
        self.assertNotIn(incident["output_key"], fixture["objects"])
