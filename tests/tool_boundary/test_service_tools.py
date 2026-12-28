import json
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import botocore.session
from botocore.validate import validate_parameters

from investigator.runtime.findings import Finding
from investigator.tools.aws_sqs.client import validate_response
from tests.investigator.test_executor import CONFIG, NOW, RUN_ID
from tool_boundary.executor import Executor
from tool_boundary.loader import load_tools
from tool_boundary.models import ApprovedAction, PolicyDenied
from tool_boundary.process import Deadline
from tool_boundary.providers.aws import AwsBackend
from tool_boundary.services.sqs import QUEUE_ATTRIBUTES

QUEUE = "arn:aws:sqs:us-east-1:123456789012:example-input"
FUNCTION = "arn:aws:lambda:us-east-1:123456789012:function:example-loader"
MAPPING = "12345678-1234-1234-1234-123456789012"
CONFIGURATION = {
    **CONFIG,
    "tool_packages": [*CONFIG["tool_packages"], "hermes-sqs", "hermes-lambda"],
    "sqs_queue_arns": [QUEUE],
    "lambda_function_arns": [FUNCTION],
    "lambda_event_source_mappings": {
        MAPPING: {"function_arn": FUNCTION, "queue_arn": QUEUE}
    },
}
READS = (
    ("get_sqs_queue_attributes", {"queue_arn": QUEUE}),
    ("get_lambda_function_configuration", {"function_arn": FUNCTION}),
    ("get_lambda_function_concurrency", {"function_arn": FUNCTION}),
    ("get_lambda_event_source_mapping", {"mapping_id": MAPPING}),
)


def provider_result(operation: str) -> dict[str, Any]:
    if operation == "GetQueueAttributes":
        return {
            "Attributes": {
                **{name: "0" for name in QUEUE_ATTRIBUTES[1:-1]},
                "QueueArn": QUEUE,
                "Policy": "unselected-secret-policy",
            }
        }
    if operation == "GetFunctionConfiguration":
        return {
            "FunctionArn": FUNCTION,
            "Runtime": "python3.14",
            "State": "Active",
            "Timeout": 30,
            "Environment": {"Variables": {"TOKEN": "private-secret"}},
            "Description": "unselected-description",
        }
    if operation == "GetFunctionConcurrency":
        return {"ReservedConcurrentExecutions": 0}

    return {
        "UUID": MAPPING,
        "EventSourceArn": QUEUE,
        "FunctionArn": FUNCTION,
        "State": "Enabled",
        "BatchSize": 10,
        "FilterCriteria": {"Filters": [{"Pattern": "private-secret"}]},
    }


class ServiceToolTests(unittest.TestCase):
    def setUp(self) -> None:
        self.backend = Mock()
        self.backend.authenticate.return_value = {}
        self.backend.execute.side_effect = self.upstream
        self.audit = Mock()
        self.executor = Executor(
            CONFIGURATION, self.backend, self.audit, clock=lambda: NOW
        )
        self.token = self.executor.register({"profile": "lab"})["context_id"]

    def upstream(
        self,
        action: ApprovedAction,
        environment: dict[str, str],
        deadline: Deadline,
    ) -> tuple[dict[str, Any], bytes | None]:
        return provider_result(action.operation), None

    def execute(
        self, tool: str, arguments: dict[str, Any], token: str | None = None
    ) -> dict[str, Any]:
        return self.executor.execute(
            {
                "context_id": token or self.token,
                "request": {"tool": tool, "arguments": arguments},
            }
        )

    def test_reads_are_bounded_redacted_and_citable(self) -> None:
        for tool, arguments in READS:
            response = self.execute(tool, {**arguments, "max_bytes": 4096})
            self.assertTrue(response["ok"], response)
            validate_response(response, {})
            self.assertLessEqual(response["data_bytes"], 4096)
            self.assertFalse(response["truncated"])
            self.assertEqual(len(response["references"]), 1)
            citation = {
                "evidence_id": response["evidence_id"],
                "reference": response["references"][0]["reference"],
            }
            receipt = self.executor.evidence(self.token, [citation])[
                "receipts"
            ][0]
            self.assertEqual(receipt["sha256"], response["sha256"])
            self.assertEqual(
                receipt["session_id"],
                self.executor.sessions[self.token].session_id,
            )
            serialized = json.dumps(response)
            self.assertNotIn("private-secret", serialized)
            self.assertNotIn("unselected-", serialized)

        self.assertNotIn("private-secret", str(self.audit.mock_calls))
        self.assertEqual(self.executor.sessions[self.token].policy._calls, 4)

    def test_incident_and_log_investigations_use_the_same_tools(self) -> None:
        for context in (
            {"run_id": RUN_ID, "attempt_ids": [], "incident_time_ms": NOW},
            {"observation_id": "log-" + "a" * 32, "incident_time_ms": NOW},
        ):
            token = self.executor.register(context, owner_uid=1000)[
                "context_id"
            ]

            for tool, arguments in READS:
                response = self.execute(tool, arguments, token)
                self.assertTrue(response["ok"], response)
                finding = Finding.from_value(
                    {
                        "run_id": context.get("run_id")
                        or context["observation_id"],
                        "summary": "Current configuration observed",
                        "failed_stage": "unknown",
                        "explanation": "Configuration requires review",
                        "uncertainty": "Historical state is unknown",
                        "proposed_action": "Compare the correlated logs",
                        "evidence": [
                            {
                                "evidence_id": response["evidence_id"],
                                "reference": response["references"][0][
                                    "reference"
                                ],
                            }
                        ],
                    },
                    context.get("run_id") or context["observation_id"],
                )
                self.assertTrue(finding.citations)

    def test_denied_resources_and_overrides_do_not_reach_aws(self) -> None:
        for tool, arguments in READS:
            field = next(iter(arguments))

            for changes in (
                {field: "outside"},
                {field: True},
                {"endpoint": "https://untrusted"},
                {"region": "us-west-2"},
                {"attribute_names": ["All"]},
                {"qualifier": "other"},
                {"max_bytes": True},
            ):
                response = self.execute(tool, {**arguments, **changes})
                self.assertFalse(response["ok"], response)

        self.backend.authenticate.assert_not_called()
        self.backend.execute.assert_not_called()
        self.assertEqual(self.executor.sessions[self.token].policy._calls, 0)

    def test_disabled_packages_do_not_spend_budget(self) -> None:
        executor = Executor(CONFIG, self.backend, Mock(), clock=lambda: NOW)
        token = executor.register({"profile": "lab"})["context_id"]

        for tool, arguments in READS:
            response = executor.execute(
                {
                    "context_id": token,
                    "request": {"tool": tool, "arguments": arguments},
                }
            )
            self.assertEqual(response["error"], "tool_disabled")

        self.backend.execute.assert_not_called()
        self.assertEqual(executor.sessions[token].policy._calls, 0)

    def test_wrong_resource_provenance_withholds_the_response(self) -> None:
        for tool, arguments, field in (
            (*READS[0], "QueueArn"),
            (*READS[1], "FunctionArn"),
            (*READS[3], "UUID"),
            (*READS[3], "EventSourceArn"),
            (*READS[3], "FunctionArn"),
        ):
            action = self.executor.sessions[self.token].policy.authorize(
                {"tool": tool, "arguments": arguments}
            )
            response = provider_result(action.operation)
            target = (
                response["Attributes"] if field == "QueueArn" else response
            )
            target[field] = "outside-private-secret"
            self.backend.execute.side_effect = None
            self.backend.execute.return_value = response, None
            result = self.execute(tool, arguments)
            self.assertEqual(result["error"], "invalid_aws_response")
            self.assertNotIn("private-secret", json.dumps(result))

    def test_zero_and_missing_concurrency_are_distinct(self) -> None:
        response = self.execute(*READS[2])
        self.assertEqual(response["data"]["reserved_concurrent_executions"], 0)
        self.backend.execute.side_effect = None
        self.backend.execute.return_value = {}, None
        response = self.execute(*READS[2])
        self.assertIsNone(response["data"]["reserved_concurrent_executions"])
        self.assertIn("unlimited", response["data"]["limitation"])
        self.backend.execute.return_value = (
            {"ReservedConcurrentExecutions": True},
            None,
        )
        self.assertEqual(
            self.execute(*READS[2])["error"], "invalid_aws_response"
        )

    def test_small_response_budget_and_forged_citations_fail_closed(
        self,
    ) -> None:
        response = self.execute(*READS[0])
        citation = {
            "evidence_id": response["evidence_id"],
            "reference": "aws-resource:" + FUNCTION,
        }

        with self.assertRaises(PolicyDenied):
            self.executor.evidence(self.token, [citation])

        limited = self.execute(READS[0][0], {**READS[0][1], "max_bytes": 1})
        self.assertEqual(limited["error"], "response_budget_exceeded")
        self.assertNotIn("references", limited)

    def test_allowlists_reject_other_accounts_regions_and_bad_bindings(
        self,
    ) -> None:
        for change in (
            {"sqs_queue_arns": []},
            {
                "sqs_queue_arns": [
                    QUEUE.replace("123456789012", "999999999999")
                ]
            },
            {
                "lambda_function_arns": [
                    FUNCTION.replace("us-east-1", "us-west-2")
                ]
            },
            {"lambda_function_arns": [FUNCTION + ":alias"]},
            {
                "lambda_event_source_mappings": {
                    MAPPING: {
                        "function_arn": "outside",
                        "queue_arn": QUEUE,
                    }
                }
            },
        ):
            with self.assertRaises(ValueError):
                load_tools({**CONFIGURATION, **change})

    def test_service_scopes_work_independently_without_aws(self) -> None:
        for package, tool, field in (
            ("hermes-sqs", "describe_sqs_scope", "sqs_queue_arns"),
            ("hermes-lambda", "describe_lambda_scope", "lambda_function_arns"),
        ):
            executor = Executor(
                {**CONFIGURATION, "tool_packages": [package]},
                self.backend,
                Mock(),
                clock=lambda: NOW,
            )
            token = executor.register({"profile": "lab"})["context_id"]
            response = executor.execute(
                {
                    "context_id": token,
                    "request": {"tool": tool, "arguments": {}},
                }
            )
            self.assertTrue(response["ok"], response)
            self.assertTrue(response["data"][field])
            self.assertNotIn("s3", response["data"])

        self.backend.execute.assert_not_called()

    def test_cli_plans_match_the_installed_sdk_without_network_calls(
        self,
    ) -> None:
        operations = {
            "GetQueueAttributes": "get-queue-attributes",
            "GetFunctionConfiguration": "get-function-configuration",
            "GetFunctionConcurrency": "get-function-concurrency",
            "GetEventSourceMapping": "get-event-source-mapping",
        }

        for tool, arguments in READS:
            action = self.executor.sessions[self.token].policy.authorize(
                {"tool": tool, "arguments": arguments}
            )
            model = botocore.session.Session().get_service_model(
                action.service
            )
            validate_parameters(
                action.parameters_dict(),
                model.operation_model(action.operation).input_shape,
            )
            calls: list[list[str]] = []

            def runner(
                command: list[str],
                environment: dict[str, str],
                deadline: Deadline,
                *,
                body: Path | None = None,
                body_limit: int = 0,
            ) -> dict[str, Any]:
                calls.append(command)
                return provider_result(action.operation)

            backend = AwsBackend(CONFIGURATION, runner)
            backend.execute(action, {}, Deadline(30, NOW + 30000, lambda: NOW))
            self.assertEqual(
                calls[0][1:3], [action.service, operations[action.operation]]
            )
            self.assertIn("--no-paginate", calls[0])
            self.assertNotIn("--endpoint-url", calls[0])


if __name__ == "__main__":
    unittest.main()
