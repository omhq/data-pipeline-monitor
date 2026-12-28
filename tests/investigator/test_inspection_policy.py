import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from typing import Any, NoReturn, cast
from unittest.mock import Mock, patch

from tool_boundary.loader import load_tools
from tool_boundary.models import (
    IncidentContext,
    PolicyDenied,
    PolicyLimits,
)
from tool_boundary.policy import RequestPolicy

from .test_executor import CONFIG

RUN_ID = "a" * 24
NOW = 1_000_000


class InspectionPolicyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.context = IncidentContext(
            account_id="123456789012",
            region="us-east-1",
            bucket="test-lab-bucket",
            log_group="/aws/lambda/test-loader",
            run_id=RUN_ID,
            attempt_ids=("attempt-1", "attempt-2"),
            incident_time_ms=800_000,
            expires_at_ms=NOW + 180_000,
        )

        self.policy = RequestPolicy(
            self.context, clock=lambda: NOW, providers=load_tools(CONFIG)
        )

    def request(
        self, tool: object = "read_run_object", **arguments: Any
    ) -> dict[str, Any]:
        return {
            "tool": tool,
            "arguments": {"run_id": RUN_ID, **arguments},
        }

    def deny(self, request: object, code: str | None = None) -> None:
        with self.assertRaises(PolicyDenied) as result:
            self.policy.authorize(request)

        if code:
            self.assertEqual(result.exception.code, code)

    def test_reads_resolve_only_current_run_and_known_attempts(self) -> None:
        for kind, expected in (
            ("input", f"input/{RUN_ID}.json"),
            ("output", f"output/{RUN_ID}.json"),
            ("log", f"runs/{RUN_ID}/attempt-2.json"),
        ):
            with self.subTest(kind=kind):
                arguments = {"kind": kind, "max_bytes": 1024}

                if kind == "log":
                    arguments["attempt_id"] = "attempt-2"

                action = self.policy.authorize(self.request(**arguments))

                self.assertEqual(action.operation, "GetObject")
                self.assertEqual(action.parameters["Key"], expected)
                self.assertEqual(action.parameters["Range"], "bytes=0-1023")
                self.assertEqual(
                    action.parameters["Bucket"], "test-lab-bucket"
                )
                self.assertEqual(action.region, "us-east-1")
                self.assertEqual(action.account_id, "123456789012")
                self.assertEqual(action.max_pages, 1)
                self.assertEqual(action.exact_key, expected)

    def test_listings_preserve_exact_key_or_run_directory_scope(self) -> None:
        for kind in ("input", "output", "runs"):
            with self.subTest(kind=kind):
                action = self.policy.authorize(
                    self.request("list_run_objects", kind=kind, max_keys=3)
                )

                if kind == "runs":
                    expected = f"runs/{RUN_ID}/"
                    self.assertEqual(action.key_prefix, expected)
                    self.assertIsNone(action.exact_key)
                else:
                    expected = f"{kind}/{RUN_ID}.json"
                    self.assertEqual(action.exact_key, expected)

                self.assertEqual(action.parameters["Prefix"], expected)
                self.assertEqual(action.parameters["MaxKeys"], 3)

    def test_logs_are_bound_to_incident_time_run_and_log_group(self) -> None:
        action = self.policy.authorize(
            self.request(
                "search_run_logs",
                before_seconds=60,
                after_seconds=120,
                max_events=20,
            )
        )

        self.assertEqual(action.service, "logs")
        self.assertEqual(action.operation, "FilterLogEvents")
        self.assertEqual(action.parameters["startTime"], 740_000)
        self.assertEqual(action.parameters["endTime"], 920_000)
        self.assertEqual(
            action.parameters["logGroupName"], self.context.log_group
        )
        pattern = action.parameters["filterPattern"]

        if not isinstance(pattern, str):
            self.fail("Authorized log filter must be a string")

        self.assertIn(RUN_ID, pattern)
        self.assertFalse(action.parameters["unmask"])
        self.assertEqual(action.parameters["limit"], 20)

    def test_unknown_tools_and_raw_commands_are_denied(self) -> None:
        for tool in ("DeleteObject", "terminal", "aws", [], None, True):
            with self.subTest(tool=tool):
                self.deny(self.request(tool, kind="input"), "unknown_tool")

    def test_malformed_envelopes_and_unknown_fields_are_denied(self) -> None:
        requests = (
            None,
            [],
            {},
            {"tool": "read_run_object"},
            {"tool": "read_run_object", "arguments": None},
            {"tool": "read_run_object", "arguments": []},
            {**self.request(kind="input"), "approved": True},
        )

        for request in requests:
            with self.subTest(request=request):
                self.deny(request)

    def test_callers_cannot_override_trusted_resources_or_operation(
        self,
    ) -> None:
        for field in (
            "bucket",
            "key",
            "prefix",
            "account_id",
            "region",
            "role_arn",
            "endpoint",
            "profile",
            "command",
            "operation",
            "filter_pattern",
            "unmask",
            "next_token",
            "max_pages",
            "timeout_seconds",
        ):
            with self.subTest(field=field):
                self.deny(
                    self.request(kind="input", **{field: "override"}),
                    "unexpected_arguments",
                )

    def test_other_incidents_attempts_and_path_injection_are_denied(
        self,
    ) -> None:
        self.deny(
            self.request(kind="input", run_id="b" * 24), "wrong_incident"
        )

        for attempt in (
            "attempt-3",
            "../../other",
            "attempt-1; cat /secret",
            [],
        ):
            with self.subTest(attempt=attempt):
                self.deny(
                    self.request(kind="log", attempt_id=attempt),
                    "unapproved_attempt",
                )

        self.deny(
            self.request(kind="input", attempt_id="attempt-1"),
            "unexpected_arguments",
        )

        for kind in ("../input", "private", [], None):
            self.deny(self.request(kind=kind), "invalid_object_kind")

    def test_response_counts_reject_bool_strings_and_excessive_values(
        self,
    ) -> None:
        for field, tool, extra in (
            ("max_bytes", "read_run_object", {"kind": "input"}),
            ("max_events", "search_run_logs", {}),
            ("max_keys", "list_run_objects", {"kind": "runs"}),
        ):
            for value in (0, -1, True, "10", 1.5, None, 10**9):
                with self.subTest(field=field, value=value):
                    self.deny(self.request(tool, **extra, **{field: value}))

    def test_log_windows_cannot_expand_or_be_empty(self) -> None:
        for value in (-1, 901, True, "30", 1.5):
            self.deny(
                self.request("search_run_logs", before_seconds=value),
                "outside_log_window",
            )

        self.deny(
            self.request("search_run_logs", before_seconds=0, after_seconds=0),
            "empty_log_window",
        )

        action = self.policy.authorize(
            self.request(
                "search_run_logs", before_seconds=900, after_seconds=900
            )
        )

        self.assertEqual(action.parameters["startTime"], 0)

    def test_expired_context_and_invalid_clock_fail_closed(self) -> None:
        for value, expected in (
            (self.context.expires_at_ms, "context_expired"),
            (True, "invalid_clock"),
            (0, "invalid_clock"),
            ("now", "invalid_clock"),
        ):
            self.policy = RequestPolicy(
                self.context,
                clock=Mock(return_value=value),
                providers=load_tools(CONFIG),
            )
            self.deny(self.request(kind="input"), expected)

        def failed_clock() -> NoReturn:
            raise RuntimeError("untrusted-sensitive-detail")

        self.policy = RequestPolicy(
            self.context, clock=failed_clock, providers=load_tools(CONFIG)
        )
        self.deny(self.request(kind="input"), "policy_error")

    def test_timeout_cannot_outlive_context_expiry(self) -> None:
        self.policy = RequestPolicy(
            replace(self.context, expires_at_ms=NOW + 1500),
            clock=lambda: NOW,
            providers=load_tools(CONFIG),
        )

        action = self.policy.authorize(self.request(kind="input"))

        self.assertEqual(action.timeout_seconds, 1.5)
        self.assertEqual(action.expires_at_ms, NOW + 1500)

    def test_invalid_trusted_context_or_limits_never_default_to_allow(
        self,
    ) -> None:
        for context in (
            None,
            replace(self.context, account_id="wrong-account"),
            replace(self.context, run_id="../escape"),
            replace(self.context, bucket="--endpoint-url"),
            replace(self.context, log_group="bad\nlog"),
            replace(self.context, attempt_ids=["mutable-list"]),
            replace(self.context, attempt_ids=("../escape",)),
            replace(self.context, expires_at_ms=True),
        ):
            with self.subTest(context=context):
                with self.assertRaises(PolicyDenied):
                    # Deliberately violate the API to check runtime rejection.
                    RequestPolicy(
                        cast(IncidentContext, context),
                        providers=load_tools(CONFIG),
                    )

        for limits in (
            PolicyLimits(max_calls=0),
            PolicyLimits(max_bytes=True),
            PolicyLimits(default_bytes=100, max_bytes=10),
        ):
            with self.assertRaises(PolicyDenied):
                RequestPolicy(
                    self.context, limits, providers=load_tools(CONFIG)
                )

    def test_call_budget_is_reserved_before_execution(self) -> None:
        self.policy = RequestPolicy(
            self.context,
            PolicyLimits(max_calls=1),
            clock=lambda: NOW,
            providers=load_tools(CONFIG),
        )

        self.policy.authorize(self.request(kind="input"))
        # No AWS completion or success is required to consume the allowance.
        self.deny(self.request(kind="output"), "call_budget_exhausted")

    def test_total_byte_budget_reserves_full_allowances(self) -> None:
        self.policy = RequestPolicy(
            self.context,
            PolicyLimits(default_bytes=8, max_bytes=16, total_bytes=24),
            clock=lambda: NOW,
            providers=load_tools(CONFIG),
        )

        self.policy.authorize(self.request(kind="input", max_bytes=16))
        self.policy.authorize(self.request(kind="output", max_bytes=8))

        self.deny(
            self.request(kind="input", max_bytes=1), "byte_budget_exhausted"
        )

    def test_concurrent_requests_cannot_oversubscribe_call_budget(
        self,
    ) -> None:
        self.policy = RequestPolicy(
            self.context,
            PolicyLimits(max_calls=3),
            clock=lambda: NOW,
            providers=load_tools(CONFIG),
        )

        def authorize(_: int) -> bool:
            try:
                self.policy.authorize(self.request(kind="input"))
                return True
            except PolicyDenied as error:
                self.assertEqual(error.code, "call_budget_exhausted")
                return False

        with ThreadPoolExecutor(max_workers=8) as workers:
            self.assertEqual(sum(workers.map(authorize, range(20))), 3)

    def test_policy_never_executes_commands_or_echoes_untrusted_arguments(
        self,
    ) -> None:
        with patch(
            "subprocess.run", side_effect=AssertionError("No execution")
        ):
            self.policy.authorize(self.request(kind="input"))

            with self.assertRaises(PolicyDenied) as result:
                self.policy.authorize(self.request("sensitive-untrusted-text"))

        self.assertNotIn("sensitive-untrusted-text", str(result.exception))


if __name__ == "__main__":
    unittest.main()
