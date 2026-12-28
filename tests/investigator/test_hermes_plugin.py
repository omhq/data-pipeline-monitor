import hashlib
import importlib
import json
import os
import socket
import unittest
from typing import Any, Callable
from unittest.mock import Mock, patch

from investigator.tools.aws_cloudwatch import (
    schemas as log_schemas,
)
from investigator.tools.aws_cloudwatch import (
    tools as log_tools,
)
from investigator.tools.hermes_lab_aws import (
    client,
    schemas,
    tools,
)
from tool_boundary.executor import Executor

from .test_executor import CONFIG, NOW, RUN_ID

TOKEN = "b" * 64


def receipt(data: dict[str, Any] | None = None) -> dict[str, Any]:
    data = {"text": "synthetic evidence"} if data is None else data
    encoded = client.encode(data)

    return {
        "ok": True,
        "request_id": "c" * 32,
        "evidence_id": "c" * 32,
        "observed_at_ms": NOW,
        "source": {"Bucket": CONFIG["bucket"]},
        "data": data,
        "data_bytes": len(encoded),
        "sha256": hashlib.sha256(encoded).hexdigest(),
        "truncated": False,
        "untrusted_evidence": True,
        "references": [],
    }


class PluginTests(unittest.TestCase):
    def setUp(self) -> None:
        self.environment = patch.dict(
            os.environ, {client.CONTEXT_VARIABLE: TOKEN}
        )
        self.environment.start()
        self.addCleanup(self.environment.stop)

        self.connection = Mock()
        self.connection.__enter__ = Mock(return_value=self.connection)
        self.connection.__exit__ = Mock(return_value=False)

        self.socket_patch = patch.object(
            client.socket, "socket", return_value=self.connection
        )
        self.socket_factory = self.socket_patch.start()
        self.addCleanup(self.socket_patch.stop)

        self.respond(receipt())

    def respond(self, response: dict[str, Any]) -> None:
        self.connection.recv.side_effect = [client.encode(response) + b"\n"]

    def result(
        self,
        handler: Callable[..., str] = tools.read_run_object,
        /,
        **arguments: Any,
    ) -> dict[str, Any]:
        return json.loads(
            handler(
                {"run_id": RUN_ID, **arguments},
                task_id="ignored-context",
                context_id="untrusted-token",
            )
        )

    def test_fixed_unix_request_endpoint_uses_private_environment_token(
        self,
    ) -> None:
        response = self.result(kind="input")

        self.assertTrue(response["ok"])
        self.socket_factory.assert_called_once_with(
            socket.AF_UNIX, socket.SOCK_STREAM
        )
        self.connection.connect.assert_called_once_with(client.REQUEST_SOCKET)

        payload = json.loads(self.connection.sendall.call_args.args[0])

        self.assertEqual(payload["context_id"], TOKEN)
        self.assertNotIn("context_id", payload["request"]["arguments"])
        self.assertNotIn(TOKEN, json.dumps(response))

    def test_missing_or_malformed_context_never_connects(self) -> None:
        for token, expected in (
            ("", "context_required"),
            ("private-sensitive-text", "invalid_context"),
        ):
            with patch.dict(os.environ, {client.CONTEXT_VARIABLE: token}):
                response = self.result(kind="input")

                self.assertEqual(response["error"], expected)
                self.assertNotIn(token or "sensitive", json.dumps(response))

        self.socket_factory.assert_not_called()

    def test_invalid_or_oversized_arguments_never_connect(self) -> None:
        for arguments in (
            [],
            {"value": object()},
            {"value": float("nan")},
            {"value": "x" * 9000},
        ):
            response = json.loads(tools.read_run_object(arguments))

            self.assertFalse(response["ok"])

        self.socket_factory.assert_not_called()

    def test_denied_and_missing_responses_remain_distinct(self) -> None:
        for code in (
            "access_denied",
            "not_found",
            "context_expired",
            "call_budget_exhausted",
        ):
            self.respond({"ok": False, "request_id": "c" * 32, "error": code})

            self.assertEqual(self.result(kind="input")["error"], code)

    def test_invalid_or_unexpected_receipt_fields_are_not_released(
        self,
    ) -> None:
        for changes in (
            {"sha256": "invented"},
            {"data_bytes": True},
            {"data_bytes": 999},
            {"untrusted_evidence": False},
            {"evidence_id": "different"},
            {"truncated": 1},
            {"observed_at_ms": True},
            {"AWS_SECRET_ACCESS_KEY": "private"},
        ):
            self.respond({**receipt(), **changes})

            response = self.result(kind="input")

            self.assertEqual(response["error"], "invalid_executor_response")
            self.assertNotIn("private", json.dumps(response))

    def test_payload_limit_is_checked_again_after_transport(self) -> None:
        self.respond(receipt({"text": "x" * 100}))

        self.assertEqual(
            self.result(kind="input", max_bytes=30)["error"],
            "invalid_executor_response",
        )

    def test_partial_response_and_untrusted_marker_are_preserved(self) -> None:
        response = receipt({"events": []})
        response["truncated"] = True

        self.respond(response)

        self.assertEqual(self.result(log_tools.search_run_logs), response)

    def test_malformed_duplicate_extra_and_oversized_frames_fail_closed(
        self,
    ) -> None:
        for response in (
            b"{invalid}\n",
            b'{"ok":false,"ok":true}\n',
            b"{}\n{}\n",
            b"x" * (client.MAX_RESPONSE_BYTES + 1),
            b"",
        ):
            self.connection.recv.side_effect = [response]

            self.assertEqual(
                self.result(kind="input")["error"], "invalid_executor_response"
            )

    def test_socket_failure_timeout_and_unexpected_errors_are_sanitized(
        self,
    ) -> None:
        for error, expected in (
            (OSError("private-path"), "executor_unavailable"),
            (socket.timeout("private-timeout"), "executor_timeout"),
            (RuntimeError("private-context"), "tool_failure"),
        ):
            self.connection.connect.side_effect = error

            response = self.result(kind="input")

            self.assertEqual(response["error"], expected)
            self.assertNotIn("private", json.dumps(response))

    def test_real_executor_policy_denies_overrides_without_backend_calls(
        self,
    ) -> None:
        backend = Mock()
        executor = Executor(CONFIG, backend, Mock(), clock=lambda: NOW)
        token = executor.register(
            {
                "run_id": RUN_ID,
                "attempt_ids": ["attempt-1"],
                "incident_time_ms": NOW,
            }
        )["context_id"]

        def send(payload: bytes) -> None:
            envelope = json.loads(payload)
            self.respond(executor.execute(envelope))

        self.connection.sendall.side_effect = send

        with patch.dict(os.environ, {client.CONTEXT_VARIABLE: token}):
            for arguments in (
                {"bucket": "other"},
                {"run_id": "d" * 24},
                {"context_id": TOKEN},
            ):
                self.assertFalse(self.result(kind="input", **arguments)["ok"])

        backend.authenticate.assert_not_called()
        backend.execute.assert_not_called()

    def test_imports_do_not_access_network_or_files(self) -> None:
        with (
            patch("pathlib.Path.read_text") as read,
            patch.object(client.os.environ, "get") as environment,
        ):
            for module in (schemas, log_schemas, client, tools, log_tools):
                importlib.reload(module)

        self.socket_factory.assert_not_called()
        read.assert_not_called()
        environment.assert_not_called()


if __name__ == "__main__":
    unittest.main()
