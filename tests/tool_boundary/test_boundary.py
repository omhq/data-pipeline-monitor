import copy
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from typing import Any, cast
from unittest.mock import Mock, patch

import tool_boundary
from tests.investigator.test_executor import CONFIG, NOW, RUN_ID
from tool_boundary.executor import Executor
from tool_boundary.models import ApprovedAction
from tool_boundary.process import Deadline, run_json
from tool_boundary.providers.aws import AwsBackend
from tool_boundary.wire import ExecutionError, decode, receive


class BoundaryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.backend = Mock()
        self.backend.authenticate.return_value = {}
        self.backend.execute.return_value = ({}, b"{}")
        self.audit = Mock()
        self.executor = Executor(
            CONFIG, self.backend, self.audit, clock=lambda: NOW
        )
        self.token = self.executor.register(
            {"run_id": RUN_ID, "attempt_ids": [], "incident_time_ms": NOW}
        )["context_id"]

    def request(self, tool: str = "read_run_object") -> dict[str, Any]:
        return {
            "context_id": self.token,
            "request": {
                "tool": tool,
                "arguments": {"run_id": RUN_ID, "kind": "input"},
            },
        }

    def test_whole_package_imports_alone_without_site_packages(self) -> None:
        probe = """
import importlib
import importlib.util
import pkgutil
import sys
from pathlib import Path

path = Path(sys.argv[1])
for name in ("aws_access", "observations", "tool_boundary"):
    spec = importlib.util.spec_from_file_location(
        name, path.parent / name / "__init__.py"
    )
    assert spec is not None and spec.loader is not None
    package = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = package
    spec.loader.exec_module(package)
for module in pkgutil.walk_packages(package.__path__, "tool_boundary."):
    importlib.import_module(module.name)
assert not any(name.startswith("investigator") for name in sys.modules)
"""
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "tool_boundary"
            shutil.copytree(
                Path(tool_boundary.__file__).parent,
                destination,
                ignore=shutil.ignore_patterns("__pycache__"),
            )
            shutil.copytree(
                Path(tool_boundary.__file__).parent.parent / "observations",
                Path(directory) / "observations",
            )
            shutil.copytree(
                Path(tool_boundary.__file__).parent.parent / "aws_access",
                Path(directory) / "aws_access",
            )
            result = subprocess.run(
                [sys.executable, "-I", "-S", "-c", probe, str(destination)],
                cwd=directory,
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )

        self.assertEqual(result.returncode, 0, result.stderr)

    def test_additional_approved_log_group_stays_pinned_to_its_session(
        self,
    ) -> None:
        config = {
            **CONFIG,
            "collection_log_groups": [CONFIG["log_group"], "/other/approved"],
        }
        executor = Executor(
            config, self.backend, self.audit, clock=lambda: NOW
        )
        self.backend.execute.return_value = ({"events": []}, None)
        opened = executor.register(
            {
                "observation_id": "log-" + "a" * 32,
                "incident_time_ms": NOW,
                "expected_source": {
                    "account_id": config["account_id"],
                    "region": config["region"],
                    "log_group": "/other/approved",
                },
            },
            owner_uid=1000,
        )
        token = opened["context_id"]
        result = executor.execute(
            {
                "context_id": token,
                "request": {
                    "tool": "search_log_events",
                    "arguments": {"log_group": "/other/approved"},
                },
            }
        )
        self.assertTrue(result["ok"], result)
        denied = executor.execute(
            {
                "context_id": token,
                "request": {
                    "tool": "search_log_events",
                    "arguments": {"log_group": config["log_group"]},
                },
            }
        )
        self.assertFalse(denied["ok"])
        self.backend.execute.assert_called_once()

    def test_plan_freezes_nested_inputs_and_provider_copies(self) -> None:
        parameters = {
            "LookupAttributes": [
                {"AttributeKey": "ResourceName", "AttributeValue": "loader"}
            ]
        }
        action = ApprovedAction(
            tool="lookup_cloudtrail_events",
            run_id=RUN_ID,
            account_id=CONFIG["account_id"],
            region=CONFIG["region"],
            service="cloudtrail",
            operation="LookupEvents",
            parameters=parameters,
            max_bytes=4096,
            timeout_seconds=30,
            expires_at_ms=NOW + 30000,
        )
        expected = action.parameters_dict()
        parameters["LookupAttributes"][0]["AttributeValue"] = "outside"
        payload = action.parameters_dict()
        payload["LookupAttributes"][0]["AttributeValue"] = "outside"

        self.assertEqual(action.parameters_dict(), expected)

        attributes = cast(
            tuple[dict[str, object], ...],
            action.parameters["LookupAttributes"],
        )
        with self.assertRaises(TypeError):
            attributes[0]["AttributeValue"] = "outside"

    def test_backend_rejects_mismatched_execution_plans(self) -> None:
        self.executor.execute(self.request())
        action = self.backend.execute.call_args.args[0]
        runner = Mock()
        backend = AwsBackend(CONFIG, runner)

        for altered in (
            replace(action, account_id="999999999999"),
            replace(action, region="eu-west-1"),
            replace(action, service="iam"),
            replace(action, operation="DeleteObject"),
            replace(action, max_pages=2),
        ):
            with self.assertRaises(ExecutionError) as raised:
                backend.execute(
                    altered, {}, Deadline(30, NOW + 30000, lambda: NOW)
                )

            self.assertEqual(raised.exception.code, "invalid_execution_plan")

        runner.assert_not_called()

    def test_json_rejects_ambiguous_and_nonfinite_values(self) -> None:
        for payload in (
            '{"arguments":{"key":1,"key":2}}',
            '{"value":NaN}',
            '{"value":Infinity}',
            '{"value":-Infinity}',
            '{"value":1e999}',
        ):
            with self.subTest(payload=payload):
                with self.assertRaises(ExecutionError) as raised:
                    decode(payload)

                self.assertEqual(raised.exception.code, "invalid_json")

    def test_slow_fragments_cannot_renew_the_request_deadline(self) -> None:
        connection = Mock(spec=socket.socket)
        connection.recv.side_effect = [b"{", b'"key"', b":null}\n"]

        with patch(
            "tool_boundary.wire.time.monotonic",
            side_effect=[0.0, 0.0, 4.0, 5.1],
        ):
            with self.assertRaises(ExecutionError) as raised:
                receive(connection)

        self.assertEqual(raised.exception.code, "request_timeout")
        self.assertEqual(connection.recv.call_count, 2)
        self.assertEqual(
            [call.args[0] for call in connection.settimeout.call_args_list],
            [5.0, 1.0],
        )

    def test_returned_receipts_cannot_modify_trusted_state(self) -> None:
        response = self.executor.execute(self.request())
        citation = {
            "evidence_id": response["evidence_id"],
            "reference": response["references"][0]["reference"],
        }
        response["source"]["Key"] = "outside"
        response["references"][0]["reference"] = "outside"
        selected = self.executor.evidence(self.token, [citation])
        selected["receipts"][0]["source"]["Key"] = "outside"
        retained = self.executor.evidence(self.token, [citation])

        self.assertEqual(
            retained["receipts"][0]["source"]["Key"],
            f"input/{RUN_ID}.json",
        )
        self.assertEqual(
            retained["receipts"][0]["reference"], citation["reference"]
        )

    def test_incomplete_listings_never_issue_absence_receipts(self) -> None:
        complete = {
            "Name": CONFIG["bucket"],
            "Prefix": f"input/{RUN_ID}.json",
            "KeyCount": 0,
            "IsTruncated": False,
        }

        for removed in complete:
            response = {
                key: value for key, value in complete.items() if key != removed
            }
            self.backend.execute.return_value = (response, None)
            result = self.executor.execute(self.request("list_run_objects"))

            self.assertTrue(result["ok"])
            self.assertTrue(result["truncated"])
            self.assertEqual(result["references"], [])

        self.backend.execute.return_value = (complete, None)
        result = self.executor.execute(self.request("list_run_objects"))

        self.assertFalse(result["truncated"])
        self.assertEqual(
            result["references"][0]["observation"], "object_absent"
        )

    def test_revocation_cancels_inflight_evidence_before_acknowledgement(
        self,
    ) -> None:
        entered = threading.Event()
        session = self.executor.sessions[self.token]

        def read(
            action: ApprovedAction,
            environment: dict[str, str],
            deadline: Deadline,
        ) -> tuple[dict[str, Any], bytes]:
            entered.set()
            self.assertTrue(session.revoked.wait(2))
            return {}, b"{}"

        self.backend.execute.side_effect = read

        with ThreadPoolExecutor(max_workers=2) as workers:
            execution = workers.submit(self.executor.execute, self.request())
            self.assertTrue(entered.wait(2))
            revocation = workers.submit(self.executor.revoke, self.token)
            result = execution.result(timeout=3)
            self.assertEqual(revocation.result(timeout=3), {"revoked": True})

        self.assertEqual(result["error"], "context_revoked")
        self.assertNotIn("data", result)
        self.assertFalse(session.receipts)
        self.assertFalse(session.environment)
        self.assertEqual(
            self.executor.execute(self.request())["error"], "unknown_context"
        )

    def test_configuration_is_a_detached_snapshot(self) -> None:
        configuration = copy.deepcopy(CONFIG)
        executor = Executor(
            configuration, self.backend, self.audit, clock=lambda: NOW
        )
        configuration["tool_packages"].append("hermes-cloudtrail")

        self.assertEqual(executor.config, CONFIG)
        self.assertNotIn("lookup_cloudtrail_events", executor.packages.tools)

    def test_expiry_during_audit_withholds_evidence(self) -> None:
        now = NOW

        def clock() -> int:
            return now

        def audit(record: dict[str, Any]) -> None:
            nonlocal now
            if record["status"] == "completed":
                now += 300000

        self.executor.clock = clock
        self.audit.write.side_effect = audit
        result = self.executor.execute(self.request())

        self.assertEqual(result["error"], "execution_timeout")
        self.assertFalse(self.executor.sessions[self.token].receipts)

    def test_cancellation_stops_the_provider_process(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            started = Path(directory) / "started"
            script = (
                "import sys, time\n"
                "from pathlib import Path\n"
                "Path(sys.argv[1]).touch()\n"
                "time.sleep(10)\n"
            )
            deadline = Deadline(
                5, NOW + 5000, lambda: NOW, cancelled=started.exists
            )
            before = time.monotonic()

            with self.assertRaises(ExecutionError) as raised:
                run_json(
                    [sys.executable, "-c", script, str(started)],
                    os.environ.copy(),
                    deadline,
                )

            self.assertEqual(raised.exception.code, "context_revoked")
            self.assertLess(time.monotonic() - before, 3)

    def test_scope_and_audit_denials_do_not_reach_the_backend(self) -> None:
        request = self.request()
        request["request"]["arguments"]["bucket"] = "outside"
        response = self.executor.execute(request)

        self.assertFalse(response["ok"])
        self.backend.authenticate.assert_not_called()

        self.audit.write.side_effect = OSError("private audit failure")
        response = self.executor.execute(self.request())

        self.assertEqual(response["error"], "audit_unavailable")
        self.assertNotIn("private", json.dumps(response))
        self.backend.execute.assert_not_called()


if __name__ == "__main__":
    unittest.main()
