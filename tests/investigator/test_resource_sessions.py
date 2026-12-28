import json
import unittest
from dataclasses import replace
from typing import Any
from unittest.mock import Mock

from tool_boundary.executor import Executor
from tool_boundary.loader import load_tools
from tool_boundary.models import PolicyDenied
from tool_boundary.resource_policy import (
    ResourcePolicy,
    profile_context,
)

from .test_executor import CONFIG, NOW


class ResourceSessionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.now = NOW * 100
        self.context, _ = profile_context(CONFIG, {"profile": "lab"}, self.now)
        self.policy = ResourcePolicy(
            self.context, clock=lambda: self.now, providers=load_tools(CONFIG)
        )

    def request(
        self, tool: str = "read_s3_object", **arguments: Any
    ) -> dict[str, Any]:
        return {"tool": tool, "arguments": arguments}

    def denied(self, request: dict[str, Any], code: str) -> None:
        with self.assertRaises(PolicyDenied) as caught:
            self.policy.authorize(request)

        self.assertEqual(caught.exception.code, code)

    def test_inventory_is_fixed_by_host_and_all_calls_share_budget(
        self,
    ) -> None:
        action = self.policy.authorize(self.request("list_aws_resources"))

        self.assertEqual(action.service, "local")

        resources = (
            load_tools(CONFIG)
            .tool("list_aws_resources")
            .describe(self.policy.scope())
        )

        self.assertEqual(
            resources["s3"][0]["prefixes"], ["input/", "output/", "runs/"]
        )
        self.assertEqual(resources["max_calls"], 60)

        for _ in range(59):
            self.policy.authorize(self.request("list_aws_resources"))

        self.denied(
            self.request("list_aws_resources"), "call_budget_exhausted"
        )

    def test_all_current_lab_prefixes_can_be_read_across_runs(self) -> None:
        for key in (
            "input/first.json",
            "input/second.json",
            "output/second.json",
            "runs/third/attempt.json",
        ):
            action = self.policy.authorize(
                self.request(bucket=CONFIG["bucket"], key=key)
            )

            self.assertEqual(action.parameters["Key"], key)
            self.assertEqual(action.parameters["Range"], "bytes=0-65535")

    def test_s3_scope_escapes_and_other_buckets_are_denied(self) -> None:
        for key, code in (
            ("private/file", "resource_not_allowed"),
            ("input/../private/file", "invalid_object_key"),
            ("input//file", "invalid_object_key"),
            ("input/%2e%2e/file", "invalid_object_key"),
            ("input/", "invalid_object_key"),
            ("input/file\n", "invalid_object_key"),
        ):
            self.denied(self.request(bucket=CONFIG["bucket"], key=key), code)

        self.denied(
            self.request(bucket="other-bucket", key="input/file"),
            "resource_not_allowed",
        )

    def test_listing_limits_and_scoping_match_returned_keys(self) -> None:
        action = self.policy.authorize(
            self.request(
                "list_s3_objects",
                bucket=CONFIG["bucket"],
                prefix="runs/",
                max_keys=3,
            )
        )

        self.assertEqual(action.key_prefix, "runs/")
        self.assertEqual(action.parameters["MaxKeys"], 3)

        for prefix in ("", "private/", "input"):
            with self.assertRaises(PolicyDenied):
                self.policy.authorize(
                    self.request(
                        "list_s3_objects",
                        bucket=CONFIG["bucket"],
                        prefix=prefix,
                    )
                )

    def test_log_queries_have_fixed_group_window_and_no_unmask(self) -> None:
        action = self.policy.authorize(
            self.request(
                "search_log_events",
                log_group=CONFIG["log_group"],
                filter_pattern='{ $.status = "failed" }',
            )
        )

        self.assertEqual(
            action.parameters["startTime"], self.context.start_time_ms
        )
        self.assertEqual(action.parameters["endTime"], self.now)
        self.assertFalse(action.parameters["unmask"])
        self.assertEqual(action.run_id, "")

        for arguments, code in (
            ({"log_group": "other"}, "resource_not_allowed"),
            (
                {"start_time_ms": self.context.start_time_ms - 1},
                "outside_log_window",
            ),
            (
                {"end_time_ms": self.context.end_time_ms + 1},
                "outside_log_window",
            ),
            ({"unmask": True}, "unexpected_arguments"),
            ({"filter_pattern": "--debug"}, "invalid_log_filter"),
            ({"filter_pattern": "bad\nfilter"}, "invalid_log_filter"),
        ):
            self.denied(
                self.request(
                    "search_log_events",
                    **{"log_group": CONFIG["log_group"], **arguments},
                ),
                code,
            )

    def test_only_root_profile_configuration_controls_targets_and_limits(
        self,
    ) -> None:
        for arguments in (
            {"profile": "all"},
            {"profile": "lab", "bucket": "other"},
            {"profile": "lab", "ttl_seconds": 1801},
            {"profile": "lab", "lookback_seconds": 86401},
        ):
            with self.assertRaises(PolicyDenied):
                profile_context(CONFIG, arguments, self.now)

        with self.assertRaises(PolicyDenied):
            profile_context(CONFIG, {"profile": "lab"}, True)
        with self.assertRaises(PolicyDenied):
            ResourcePolicy(
                replace(self.context, prefixes=("private/",)),
                providers=load_tools(CONFIG),
            )

    def test_exhaustion_cannot_be_reset_by_later_chat_turns_or_refresh(
        self,
    ) -> None:
        backend = Mock()
        backend.execute.return_value = ({}, b"{}")

        executor = Executor(CONFIG, backend, Mock(), clock=lambda: self.now)
        token = executor.register({"profile": "lab"})["context_id"]

        request = {
            "context_id": token,
            "request": self.request(
                bucket=CONFIG["bucket"], key="input/file", max_bytes=262144
            ),
        }

        for index in range(16):
            if index == 3:
                executor.sessions[token].credentials_until = 0

            self.assertTrue(executor.execute(request)["ok"])

        self.assertEqual(
            executor.execute(request)["error"], "byte_budget_exhausted"
        )
        self.assertEqual(backend.authenticate.call_count, 2)

    def test_inventory_needs_no_aws_and_generic_logs_accept_plain_text(
        self,
    ) -> None:
        backend = Mock()
        executor = Executor(CONFIG, backend, Mock(), clock=lambda: self.now)
        opened = executor.register({"profile": "lab"})
        token = opened["context_id"]

        inventory = executor.execute(
            {
                "context_id": token,
                "request": self.request("list_aws_resources"),
            }
        )

        self.assertTrue(inventory["ok"])
        self.assertNotIn(token, json.dumps(inventory))
        backend.authenticate.assert_not_called()

        backend.execute.return_value = (
            {
                "events": [
                    {
                        "timestamp": self.now,
                        "eventId": "event",
                        "message": "unstructured log message",
                    }
                ]
            },
            None,
        )

        logs = executor.execute(
            {
                "context_id": token,
                "request": self.request(
                    "search_log_events", log_group=CONFIG["log_group"]
                ),
            }
        )

        self.assertEqual(
            logs["data"]["events"][0]["message"], "unstructured log message"
        )

        self.now += 1800000

        self.assertEqual(
            executor.execute(
                {
                    "context_id": token,
                    "request": self.request("list_aws_resources"),
                }
            )["error"],
            "context_expired",
        )

        self.assertTrue(executor.revoke(token)["revoked"])

        self.assertEqual(
            executor.execute(
                {
                    "context_id": token,
                    "request": self.request("list_aws_resources"),
                }
            )["error"],
            "unknown_context",
        )


if __name__ == "__main__":
    unittest.main()
