import copy
import json
import unittest
from typing import TYPE_CHECKING, Any
from unittest.mock import Mock, patch

from investigator.runtime.evidence import SessionEvidenceVerifier
from investigator.runtime.findings import FindingParser
from investigator.runtime.investigation import (
    incident_specification,
    investigate,
)
from tool_boundary.models import PolicyDenied
from tool_boundary.server import Handler, Server

from .fixtures import EvidenceFixture
from .test_cloudwatch_collection import log_event
from .test_collector import finding
from .test_executor import CONFIG, NOW, RUN_ID

if TYPE_CHECKING:
    from investigator.runtime.sessions import InvestigationSession


INCIDENT_ID = "log-" + "b" * 32


class LogInvestigationTests(unittest.TestCase):
    def run_row(self) -> dict[str, Any]:
        return {
            "id": RUN_ID,
            "kind": "run",
            "account_id": CONFIG["account_id"],
            "definition": {
                "investigation": {
                    "objective": "Explain the matched run failure",
                    "instructions": "Read evidence and cite returned receipts",
                }
            },
            "evidence": json.dumps(
                {
                    "run_id": RUN_ID,
                    "attempt_id": "attempt-1",
                    "timestamp": "1900-01-01T00:00:00Z",
                    "observation": {
                        "account_id": CONFIG["account_id"],
                        "region": CONFIG["region"],
                        "log_group": CONFIG["log_group"],
                        "event": log_event(),
                    },
                }
            ),
        }

    def test_run_scope_uses_provider_timestamp_only(self) -> None:
        specification = incident_specification(self.run_row())

        self.assertEqual(specification["incident_time_ms"], NOW)

    def test_incomplete_incidents_fail_before_scope_opens(self) -> None:
        baseline = self.run_row()
        variants = []

        for field in ("account_id", "definition"):
            row = copy.deepcopy(baseline)
            del row[field]
            variants.append(row)

        row = copy.deepcopy(baseline)
        row["account_id"] = None
        variants.append(row)

        row = copy.deepcopy(baseline)
        row["kind"] = "unknown"
        variants.append(row)

        for field in ("observation", "timestamp"):
            row = copy.deepcopy(baseline)
            incident = json.loads(row["evidence"])
            if field == "observation":
                del incident["observation"]
            else:
                del incident["observation"]["event"]["timestamp"]
            row["evidence"] = json.dumps(incident)
            variants.append(row)

        with patch(
            "investigator.runtime.investigation.InvestigationSession"
        ) as opened:
            for index, row in enumerate(variants):
                with self.subTest(case=index):
                    with self.assertRaises((KeyError, ValueError)):
                        investigate(row, CONFIG)

        opened.assert_not_called()

    def setUp(self) -> None:
        self.fixture = EvidenceFixture()
        self.specification = {
            "observation_id": INCIDENT_ID,
            "incident_time_ms": NOW,
        }

        self.fixture.backend.execute.return_value = (
            {"events": [log_event()]},
            None,
        )

    def read(
        self,
        session: InvestigationSession,
        tool: str = "search_log_events",
        arguments: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self.fixture.executor.execute(
            {
                "context_id": session.token,
                "request": {
                    "tool": tool,
                    "arguments": arguments
                    or {"log_group": CONFIG["log_group"]},
                },
            }
        )

    def test_collector_log_scope_denies_other_resources_and_tools(
        self,
    ) -> None:
        with self.fixture.session(self.specification) as session:
            response = self.read(session)

            self.assertTrue(response["ok"])
            self.assertIn("JDBC", response["data"]["events"][0]["message"])

            for tool, arguments in (
                (
                    "read_s3_object",
                    {"bucket": CONFIG["bucket"], "key": "input/private"},
                ),
                ("search_log_events", {"log_group": "/other"}),
                (
                    "search_log_events",
                    {"log_group": CONFIG["log_group"], "start_time_ms": 1},
                ),
                ("search_run_logs", {"run_id": "a" * 24}),
            ):
                self.assertFalse(self.read(session, tool, arguments)["ok"])

            self.assertEqual(self.fixture.backend.execute.call_count, 1)

    def test_report_receipt_binds_to_log_incident_and_session(self) -> None:
        with self.fixture.session(self.specification) as session:
            response = self.read(session)

            value = finding()
            value["run_id"] = INCIDENT_ID
            value["evidence"] = [
                {
                    "evidence_id": response["evidence_id"],
                    "reference": "cloudwatch-event:event-1",
                }
            ]

            stdout = json.dumps(
                {
                    "type": "result",
                    "exit_code": 0,
                    "text": json.dumps(value),
                }
            )

            result = FindingParser(SessionEvidenceVerifier(session)).parse(
                stdout, INCIDENT_ID
            )

            self.assertEqual(result["evidence"][0]["run_id"], INCIDENT_ID)
            self.assertEqual(
                result["evidence"][0]["session_id"], session.session_id
            )

            with self.fixture.session(self.specification) as other:
                with self.assertRaises(RuntimeError):
                    FindingParser(SessionEvidenceVerifier(other)).parse(
                        stdout, INCIDENT_ID
                    )

    def test_configured_objective_reaches_model_and_large_evidence_is_sampled(
        self,
    ) -> None:
        row = {
            "id": INCIDENT_ID,
            "kind": "log",
            "account_id": CONFIG["account_id"],
            "definition": {
                "investigation": {
                    "objective": "Explain warehouse connectivity",
                    "instructions": "Saved YAML instructions",
                }
            },
            "evidence": json.dumps(
                {
                    "observation": {
                        "account_id": CONFIG["account_id"],
                        "region": CONFIG["region"],
                        "log_group": CONFIG["log_group"],
                        "event": log_event(message="untrusted text\n" * 10000),
                    }
                }
            ),
        }

        def model(session: InvestigationSession, prompt: str) -> str:
            self.assertIn("Saved YAML instructions", prompt)
            self.assertIn("Explain warehouse connectivity", prompt)
            self.assertIn("search_log_events", prompt)
            self.assertLess(len(prompt.encode()), 32768)

            response = self.read(session)
            value = finding()
            value["run_id"] = INCIDENT_ID
            value["evidence"] = [
                {
                    "evidence_id": response["evidence_id"],
                    "reference": "cloudwatch-event:event-1",
                }
            ]

            return json.dumps(
                {
                    "type": "result",
                    "exit_code": 0,
                    "text": json.dumps(value),
                }
            )

        with (
            patch(
                "investigator.runtime.investigation.InvestigationSession",
                side_effect=self.fixture.session,
            ),
            patch(
                "investigator.runtime.investigation.run_once",
                side_effect=model,
            ),
        ):
            result = investigate(row, CONFIG)

        self.assertEqual(result["run_id"], INCIDENT_ID)
        self.assertEqual(self.fixture.operations[-1], "close")

    def test_invalid_log_scope_cannot_supply_a_location_or_long_ttl(
        self,
    ) -> None:
        for extra in (
            {"log_group": "/other"},
            {"ttl_seconds": 301},
            {
                "expected_source": {
                    "account_id": "999999999999",
                    "region": CONFIG["region"],
                    "log_group": CONFIG["log_group"],
                }
            },
        ):
            with self.assertRaises(PolicyDenied):
                self.fixture.executor.register(
                    {**self.specification, **extra}, 1000
                )

    def test_collector_control_accepts_log_context_but_rejects_chat_profile(
        self,
    ) -> None:
        handler = object.__new__(Handler)
        handler.server = Mock(
            spec=Server, collector=True, executor=self.fixture.executor
        )
        handler.owner_uid = 1000

        opened = handler.control(
            {
                "operation": "open",
                "context": self.specification,
            }
        )

        self.assertIn("context_id", opened)

        for context in (
            {"profile": "lab"},
            {**self.specification, "log_group": "/other"},
        ):
            with self.assertRaises(PermissionError):
                handler.control({"operation": "open", "context": context})

    def test_saved_incident_account_cannot_change_on_retry(self) -> None:
        row = {
            "id": INCIDENT_ID,
            "kind": "log",
            "account_id": "999999999999",
            "evidence": "{}",
        }

        with patch(
            "investigator.runtime.investigation.InvestigationSession"
        ) as opened:
            with self.assertRaisesRegex(ValueError, "account"):
                investigate(row, CONFIG)

        opened.assert_not_called()


if __name__ == "__main__":
    unittest.main()
