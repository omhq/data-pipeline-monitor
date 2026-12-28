import hashlib
import json
import unittest
from typing import TYPE_CHECKING, Any
from unittest.mock import Mock, patch

from investigator.runtime import sessions
from investigator.runtime.evidence import SessionEvidenceVerifier
from investigator.runtime.findings import FindingParser
from tests.tool_boundary.test_registry import ExampleProvider
from tool_boundary.executor import Executor
from tool_boundary.models import PolicyDenied
from tool_boundary.registry import ToolRegistry
from tool_boundary.server import Handler, Server
from tool_boundary.services.base import Scope
from tool_boundary.validation import require
from tool_boundary.wire import ExecutionError, encode

from .fixtures import EvidenceFixture
from .test_collector import finding
from .test_executor import CONFIG, NOW, RUN_ID

if TYPE_CHECKING:
    from investigator.runtime.sessions import InvestigationSession


class IncidentExampleProvider(ExampleProvider):
    modes = {"run": frozenset({"read_example"})}

    def validate_scope(self, scope: Scope) -> None:
        require(scope.incident().run_id == RUN_ID, "invalid_context")


class EvidenceReceiptTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fixture = EvidenceFixture()
        self.executor = self.fixture.executor

    def citation(
        self, response: dict[str, Any], index: int = 0
    ) -> dict[str, str]:
        return {
            "evidence_id": response["evidence_id"],
            "reference": response["references"][index]["reference"],
        }

    def parse(
        self,
        session: InvestigationSession,
        citations: list[dict[str, str]],
        **changes: Any,
    ) -> dict[str, Any]:
        value = {**finding(), "evidence": citations, **changes}

        return FindingParser(SessionEvidenceVerifier(session)).parse(
            json.dumps(
                {
                    "type": "result",
                    "exit_code": 0,
                    "text": json.dumps(value),
                }
            ),
            RUN_ID,
        )

    def test_report_gets_host_hash_source_and_observation(self) -> None:
        with self.fixture.session() as session:
            response = self.fixture.read(session)
            result = self.parse(session, [self.citation(response)])
            receipt = result["evidence"][0]

            self.assertEqual(receipt["sha256"], response["sha256"])
            self.assertEqual(receipt["source"]["Key"], f"input/{RUN_ID}.json")
            self.assertEqual(receipt["session_id"], session.session_id)
            self.assertEqual(receipt["observation"], "object_sample")
            self.assertEqual(result["evidence_warnings"], [])

    def test_new_tool_reference_format_needs_no_finding_rules(self) -> None:
        self.fixture.backend.execute.return_value = (
            {"items": [{"id": "delivery-1"}]},
            None,
        )
        self.fixture.executor = Executor(
            {
                **CONFIG,
                "tool_packages": ["example-evidence"],
                "example_target": "orders",
            },
            self.fixture.backend,
            self.fixture.audit,
            clock=lambda: NOW,
            registry=ToolRegistry(IncidentExampleProvider),
        )

        with self.fixture.session() as session:
            response = self.fixture.executor.execute(
                {
                    "context_id": session.token,
                    "request": {
                        "tool": "read_example",
                        "arguments": {"target": "orders"},
                    },
                }
            )
            self.assertTrue(response["ok"], response)
            citation = self.citation(response)
            result = self.parse(session, [citation])
            receipt = result["evidence"][0]

            self.assertEqual(receipt["reference"], "example:delivery-1")
            self.assertEqual(receipt["observation"], "record")
            self.assertEqual(receipt["session_id"], session.session_id)
            self.assertEqual(receipt["sha256"], response["sha256"])

            with self.assertRaises(sessions.SessionUnavailable):
                self.parse(
                    session, [{**citation, "reference": "example:delivery-2"}]
                )

    def test_malformed_or_mismatched_receipt_metadata_is_rejected(
        self,
    ) -> None:
        with self.fixture.session() as session:
            citation = self.citation(self.fixture.read(session))
            verified = self.executor.evidence(session.token, [citation])
            receipt = verified["receipts"][0]

            for changes in (
                {"evidence_id": "c" * 32},
                {"reference": "example:invented"},
                {"session_id": "c" * 32},
                {"run_id": "c" * 24},
                {"sha256": None},
                {"sha256": "wrong"},
                {"truncated": "false"},
                {"source": []},
                {"observed_at_ms": True},
                {"data_bytes": "2"},
            ):
                with (
                    self.subTest(changes=changes),
                    patch.object(
                        session,
                        "evidence",
                        return_value={
                            **verified,
                            "receipts": [{**receipt, **changes}],
                        },
                    ),
                    self.assertRaisesRegex(ValueError, "provenance mismatch"),
                ):
                    self.parse(session, [citation])

            with (
                patch.object(
                    session,
                    "evidence",
                    return_value={**verified, "receipts": []},
                ),
                self.assertRaisesRegex(ValueError, "incomplete evidence"),
            ):
                self.parse(session, [citation])

    def test_invented_id_wrong_reference_and_previous_session_are_rejected(
        self,
    ) -> None:
        with self.fixture.session() as first:
            response = self.fixture.read(first)
            citation = self.citation(response)

            for forged in (
                {**citation, "evidence_id": "b" * 32},
                {
                    **citation,
                    "reference": f"s3://{CONFIG['bucket']}/output/{RUN_ID}.json",
                },
            ):
                with self.assertRaises(sessions.SessionUnavailable):
                    self.parse(first, [forged])

        with self.fixture.session() as second:
            with self.assertRaises(sessions.SessionUnavailable):
                self.parse(second, [citation])

    def test_model_cannot_supply_hash_source_or_forge_verified_fields(
        self,
    ) -> None:
        with self.fixture.session() as session:
            response = self.fixture.read(session)
            citation = self.citation(response)

            for value in (
                {**citation, "sha256": "0" * 64},
                {**citation, "source": {}},
            ):
                with self.assertRaises(ValueError):
                    self.parse(session, [value])

            with self.assertRaises(ValueError):
                self.parse(session, [citation], evidence_warnings=[])

    def test_only_an_exact_complete_empty_listing_proves_absence(self) -> None:
        with self.fixture.session() as session:
            for truncated, expected in ((False, True), (True, False)):
                self.fixture.backend.execute.return_value = (
                    {
                        "Contents": [],
                        "IsTruncated": truncated,
                        "KeyCount": 0,
                        "Name": CONFIG["bucket"],
                        "Prefix": f"output/{RUN_ID}.json",
                    },
                    None,
                )

                response = self.fixture.read(
                    session, "list_run_objects", kind="output"
                )

                self.assertEqual(bool(response["references"]), expected)

                if expected:
                    result = self.parse(session, [self.citation(response)])
                    self.assertEqual(
                        result["evidence"][0]["observation"], "object_absent"
                    )

    def test_failed_reads_are_not_evidence_and_limitations_survive(
        self,
    ) -> None:
        with self.fixture.session() as session:
            good = self.fixture.read(session)

            self.fixture.backend.execute.side_effect = ExecutionError(
                "access_denied"
            )

            denied = self.fixture.read(session, kind="output")
            result = self.parse(session, [self.citation(good)])

            self.assertIn(
                "access_denied",
                [item["code"] for item in result["evidence_warnings"]],
            )

            with self.assertRaises(sessions.SessionUnavailable):
                self.parse(
                    session,
                    [
                        {
                            "evidence_id": denied["request_id"],
                            "reference": f"s3://{CONFIG['bucket']}/output/{RUN_ID}.json",
                        }
                    ],
                )

    def test_listing_cites_returned_objects_and_rejects_a_directory_prefix(
        self,
    ) -> None:
        key = f"runs/{RUN_ID}/attempt-1.json"
        self.fixture.backend.execute.return_value = (
            {"Contents": [{"Key": key, "Size": 10}], "IsTruncated": False},
            None,
        )

        with self.fixture.session() as session:
            response = self.fixture.read(
                session, "list_run_objects", kind="runs"
            )
            citation = self.citation(response)
            result = self.parse(session, [citation])

            self.assertEqual(
                result["evidence"][0]["observation"], "object_listed"
            )
            self.assertEqual(
                citation["reference"], f"s3://{CONFIG['bucket']}/{key}"
            )

            with self.assertRaises(sessions.SessionUnavailable):
                self.parse(
                    session,
                    [
                        {
                            **citation,
                            "reference": (
                                f"s3://{CONFIG['bucket']}/runs/{RUN_ID}/"
                            ),
                        }
                    ],
                )

    def test_partial_sample_is_preserved_as_a_report_limitation(self) -> None:
        self.fixture.backend.execute.return_value = (
            {"ContentRange": "bytes 0-1/100"},
            b"{}",
        )

        with self.fixture.session() as session:
            result = self.parse(
                session, [self.citation(self.fixture.read(session))]
            )

            self.assertTrue(result["evidence"][0]["truncated"])
            self.assertEqual(
                result["evidence_warnings"][0]["code"], "partial_evidence"
            )

    def test_audit_failure_never_creates_a_citeable_receipt(self) -> None:
        with self.fixture.session() as session:
            self.fixture.audit.write.side_effect = [
                None,
                OSError("private"),
                None,
            ]

            failed = self.fixture.read(session)

            with self.assertRaises(sessions.SessionUnavailable):
                self.parse(
                    session,
                    [
                        {
                            "evidence_id": failed["request_id"],
                            "reference": f"s3://{CONFIG['bucket']}/input/{RUN_ID}.json",
                        }
                    ],
                )

            self.fixture.audit.write.side_effect = None

    def test_collector_endpoint_cannot_open_resource_scope_or_take_chat_scope(
        self,
    ) -> None:
        handler = object.__new__(Handler)
        handler.server = Mock(
            spec=Server, collector=True, executor=self.executor
        )
        handler.owner_uid = 1000

        with self.assertRaises(PolicyDenied):
            handler.control(
                {"operation": "open", "context": {"profile": "lab"}}
            )

        root = self.executor.register({"profile": "lab"})

        for operation in ("check", "close"):
            with self.assertRaises(PolicyDenied):
                handler.control(
                    {"operation": operation, "context_id": root["context_id"]}
                )

        with self.assertRaises(PolicyDenied):
            self.executor.register({"profile": "lab"}, owner_uid=1000)

    def test_expiry_revocation_and_restart_invalidate_evidence_queries(
        self,
    ) -> None:
        with self.fixture.session() as session:
            citation = self.citation(self.fixture.read(session))

            self.executor.sessions[session.token].monotonic_end = 0

            with self.assertRaises(sessions.SessionUnavailable):
                self.parse(session, [citation])

        with self.fixture.session() as session:
            citation = self.citation(self.fixture.read(session))

            self.executor.sessions.clear()

            with self.assertRaises(sessions.SessionUnavailable):
                self.parse(session, [citation])

    def test_log_references_are_returned_events_with_bounded_reference_bytes(
        self,
    ) -> None:
        self.fixture.backend.execute.return_value = (
            {
                "events": [
                    {
                        "timestamp": NOW,
                        "message": json.dumps({"run_id": RUN_ID}),
                        "eventId": "event-" + str(index),
                    }
                    for index in range(30)
                ],
            },
            None,
        )

        with self.fixture.session() as session:
            response = self.executor.execute(
                {
                    "context_id": session.token,
                    "request": {
                        "tool": "search_run_logs",
                        "arguments": {
                            "run_id": RUN_ID,
                            "max_events": 30,
                        },
                    },
                }
            )

            self.assertEqual(len(response["references"]), 20)
            self.assertEqual(len(response["data"]["events"]), 20)
            self.assertEqual(
                {item["reference"] for item in response["references"]},
                {
                    "cloudwatch-event:" + item["event_id"]
                    for item in response["data"]["events"]
                },
            )
            self.assertEqual(
                response["sha256"],
                hashlib.sha256(encode(response["data"])).hexdigest(),
            )
            self.assertTrue(response["truncated"])

            result = self.parse(session, [self.citation(response)])

            self.assertEqual(result["evidence"][0]["observation"], "log_event")
            self.assertEqual(
                result["evidence"][0]["source"]["logGroupName"],
                CONFIG["log_group"],
            )

    def test_reference_byte_cap_also_trims_visible_events(self) -> None:
        self.fixture.backend.execute.return_value = (
            {
                "events": [
                    {
                        "timestamp": NOW,
                        "message": json.dumps({"run_id": RUN_ID}),
                        "eventId": str(index).zfill(4) + "a" * 252,
                    }
                    for index in range(30)
                ],
            },
            None,
        )

        with self.fixture.session() as session:
            response = self.executor.execute(
                {
                    "context_id": session.token,
                    "request": {
                        "tool": "search_run_logs",
                        "arguments": {"run_id": RUN_ID, "max_events": 30},
                    },
                }
            )
            self.assertTrue(response["ok"])
            self.assertLess(len(response["data"]["events"]), 20)
            self.assertEqual(
                len(response["data"]["events"]), len(response["references"])
            )
            self.assertLessEqual(len(encode(response["references"])), 4096)
            self.assertTrue(response["truncated"])
            last = self.citation(response, len(response["references"]) - 1)
            self.assertTrue(self.parse(session, [last])["evidence"])

    def test_reference_byte_cap_also_trims_s3_listing_entries(self) -> None:
        prefix = f"runs/{RUN_ID}/"
        keys = [
            prefix + "a" * 850 + str(index) + ".json" for index in range(20)
        ]
        self.fixture.backend.execute.return_value = (
            {
                "Name": CONFIG["bucket"],
                "Prefix": prefix,
                "Contents": [{"Key": key, "Size": 10} for key in keys],
                "KeyCount": 20,
                "IsTruncated": False,
            },
            None,
        )

        with self.fixture.session() as session:
            response = self.fixture.read(
                session, "list_run_objects", kind="runs"
            )
            self.assertTrue(response["ok"])
            self.assertLess(len(response["data"]["objects"]), 20)
            self.assertEqual(
                {item["reference"] for item in response["references"]},
                {
                    f"s3://{CONFIG['bucket']}/" + item["key"]
                    for item in response["data"]["objects"]
                },
            )
            self.assertLessEqual(len(encode(response["references"])), 4096)
            self.assertTrue(response["truncated"])
            self.assertTrue(
                self.parse(session, [self.citation(response)])["evidence"]
            )
