import unittest
from dataclasses import replace
from typing import Any

from tests.investigator.test_executor import CONFIG, NOW
from tool_boundary.loader import load_tools
from tool_boundary.models import PolicyDenied, PolicyLimits
from tool_boundary.resource_policy import ResourcePolicy, profile_context
from tool_boundary.services.base import Scope


class ScopeValidationTests(unittest.TestCase):
    def policy(self, configuration: dict[str, Any]) -> ResourcePolicy:
        context, _ = profile_context(configuration, {"profile": "lab"}, NOW)
        return ResourcePolicy(
            context, clock=lambda: NOW, providers=load_tools(configuration)
        )

    def test_cloudwatch_does_not_validate_disabled_s3_resources(self) -> None:
        configuration = {
            **CONFIG,
            "tool_packages": ["hermes-cloudwatch"],
            "bucket": "--unused-bucket",
        }
        context, _ = profile_context(configuration, {"profile": "lab"}, NOW)
        policy = ResourcePolicy(
            replace(context, prefixes=("unrelated/",)),
            clock=lambda: NOW,
            providers=load_tools(configuration),
        )
        action = policy.authorize(
            {
                "tool": "search_log_events",
                "arguments": {"log_group": CONFIG["log_group"]},
            }
        )
        self.assertEqual(action.service, "logs")
        self.assertEqual(
            action.parameters["logGroupName"], CONFIG["log_group"]
        )

    def test_s3_does_not_validate_disabled_cloudwatch_resources(self) -> None:
        policy = self.policy(
            {
                **CONFIG,
                "tool_packages": ["hermes-lab-aws"],
                "log_group": "unused\nlog-group",
            }
        )
        action = policy.authorize(
            {
                "tool": "read_s3_object",
                "arguments": {"bucket": CONFIG["bucket"], "key": "input/a"},
            }
        )
        self.assertEqual(action.service, "s3")
        self.assertEqual(action.parameters["Bucket"], CONFIG["bucket"])

    def test_service_scope_is_rechecked_when_authorizing_a_read(self) -> None:
        providers = load_tools(CONFIG)
        context, _ = profile_context(CONFIG, {"profile": "lab"}, NOW)
        cases = (
            (
                replace(context, bucket="other-valid-bucket"),
                "read_s3_object",
                {"bucket": CONFIG["bucket"], "key": "input/a"},
            ),
            (
                replace(context, log_group="/other/valid-group"),
                "search_log_events",
                {"log_group": CONFIG["log_group"]},
            ),
            (
                replace(context, region="us-west-2"),
                "read_s3_object",
                {"bucket": CONFIG["bucket"], "key": "input/a"},
            ),
        )

        for invalid_context, tool, arguments in cases:
            with self.subTest(tool=tool, context=invalid_context):
                with self.assertRaisesRegex(PolicyDenied, "invalid_context"):
                    providers.authorize(
                        Scope(invalid_context, PolicyLimits(), "resources"),
                        tool,
                        arguments,
                        1024,
                        NOW,
                    )
