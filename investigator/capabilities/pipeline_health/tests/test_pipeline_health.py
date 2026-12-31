import copy
import json
import sqlite3
import tempfile
import unittest
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

from evals.pipeline_fixtures import PipelineFixture
from incidents.database import connect
from investigator import intake
from investigator.capabilities.pipeline_health.extension import Extension
from investigator.capabilities.pipeline_health.tools import register
from investigator.capabilities.pipeline_health.tools.client import (
    validate_response,
)
from investigator.runtime.investigation_worker import investigate_next
from investigator.runtime.sessions import InvestigationSession
from legacy_monitor import pool
from legacy_monitor.pipeline_health import cli
from legacy_monitor.pipeline_health.definition import Definition, parse
from legacy_monitor.pipeline_health.evaluator import DeliveryChecks
from legacy_monitor.pipeline_health.history import History
from tests.legacy_monitor.support import CONFIG as MONITOR_CONFIG
from tests.legacy_monitor.support import (
    FakeReader,
    documented_definitions,
    listing,
)
from tool_boundary.executor import Executor
from tool_boundary.models import ApprovedAction, PolicyDenied
from tool_boundary.process import Deadline

CONFIG: dict[str, Any] = {
    **MONITOR_CONFIG,
    "tool_packages": [
        "hermes-lab-aws",
        "hermes-cloudwatch",
        "hermes-pipeline-health",
    ],
}
KEY = "output/orders/2026-10-30.json"


class PipelineHealthTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)
        self.now = int(datetime(2026, 10, 30, 9, 20, tzinfo=UTC).timestamp())
        self.examples = documented_definitions()
        self.definition = self.examples[0]
        self.pipelines = parse(self.definition)
        self.history = History(self.directory / "checks.sqlite3")
        self.events = self.directory / pool.FILENAME
        self.backend = Mock()
        self.backend.authenticate.return_value = {"credential": "host-only"}
        self.backend.execute.return_value = (
            listing(KEY),
            None,
        )
        self.audit = Mock()
        self.use(self.pipelines)
        self.specification = {
            "pipeline_id": "daily_orders",
            "expectation_id": "output_arrived",
            "occurrence": "2026-10-30T09:00:00Z",
            "revision": self.pipelines.pipelines[0].revision,
            "source_scope": self.checks.scopes[0],
        }

    def use(self, definition: Definition) -> None:
        self.checks = DeliveryChecks(definition, CONFIG)
        self.executor = Executor(
            CONFIG,
            self.backend,
            self.audit,
            clock=lambda: self.now * 1000,
            extension=self.extension(CONFIG),
        )

    def extension(self, config: dict[str, Any]) -> Extension:
        return Extension(
            config, self.checks, History(self.history.path, readonly=True)
        )

    def monitor(
        self, respond: Callable[[str], dict[str, Any]] = listing
    ) -> None:
        """Run the independent engine once, as its own service would."""
        with closing(pool.connect(self.events)) as events:
            cli.tick(
                self.checks,
                self.history,
                events,
                FakeReader(respond),
                lambda: self.now,
            )

    def receive(self, database: sqlite3.Connection) -> int:
        return intake.receive(
            database, self.events, CONFIG["account_id"], self.now
        )

    def opened(self) -> str:
        return self.executor.register(self.specification, 1000)["context_id"]

    def check(
        self,
        token: str,
        tool: str = "check_pipeline_expectations",
        **arguments: object,
    ) -> dict[str, Any]:
        return self.executor.execute(
            {
                "context_id": token,
                "request": {
                    "tool": tool,
                    "arguments": {
                        "pipeline_id": self.specification["pipeline_id"],
                        "expectation_id": self.specification["expectation_id"],
                        "occurrence": self.specification["occurrence"],
                        **arguments,
                    },
                },
            }
        )

    def control(
        self, path: str | Path, request: dict[str, Any]
    ) -> dict[str, Any]:
        operation = request["operation"]

        if operation == "open":
            response = self.executor.register(request["context"], 1000)
        elif operation == "close":
            response = self.executor.revoke(request["context_id"], 1000)
        elif operation == "check":
            response = self.executor.status(request["context_id"], 1000)
        elif operation == "evidence":
            response = self.executor.evidence(
                request["context_id"], request["citations"], 1000
            )
        else:
            raise AssertionError(operation)

        return {"ok": True, **response}

    def test_complete_exact_listing_and_neighbor_keys(self) -> None:
        self.backend.execute.return_value = (
            listing(KEY, (KEY + ".backup",)),
            None,
        )
        result = self.check(self.opened())

        self.assertEqual(result["data"]["status"], "fail")
        self.assertTrue(result["references"])
        validate_response(result, {})
        action = self.backend.execute.call_args.args[0]
        self.assertEqual(action.operation, "ListObjectsV2")
        self.assertEqual(
            action.parameters["Prefix"], result["data"]["target"]["key"]
        )

    def test_scope_budgets_and_receipt_ownership(self) -> None:
        token = self.opened()
        result = self.check(token)
        citation = {
            "evidence_id": result["evidence_id"],
            "reference": result["references"][0]["reference"],
        }
        self.assertEqual(
            self.executor.evidence(token, [citation])["receipts"][0]["run_id"],
            result["data"]["check_id"],
        )

        with self.assertRaises(PolicyDenied):
            self.executor.evidence(self.opened(), [citation])

        for arguments in (
            {"occurrence": "2026-10-29"},
            {"pipeline_id": "another_pipeline"},
            {"bucket": "another-bucket"},
        ):
            self.assertFalse(self.check(token, **arguments)["ok"])

        for _ in range(9):
            self.assertTrue(
                self.check(token, "get_pipeline_check_history")["ok"]
            )

        self.assertEqual(self.check(token)["error"], "call_budget_exhausted")

    def test_disabled_capability_and_changed_definition_deny_access(
        self,
    ) -> None:
        config = {**CONFIG, "tool_packages": ["hermes-cloudwatch"]}
        executor = Executor(
            config,
            self.backend,
            self.audit,
            extension=self.extension(config),
        )

        with self.assertRaises(PolicyDenied):
            executor.register(self.specification, 1000)
        with self.assertRaises(PolicyDenied):
            self.executor.register(
                {**self.specification, "revision": "other"}, 1000
            )

    def test_investigation_listing_withholds_neighboring_objects(self) -> None:
        self.backend.execute.return_value = (
            listing(KEY, (KEY + ".backup",)),
            None,
        )
        response = self.executor.execute(
            {
                "context_id": self.opened(),
                "request": {
                    "tool": "list_s3_objects",
                    "arguments": {
                        "bucket": CONFIG["bucket"],
                        "prefix": "output/orders/2026-10-30.json",
                    },
                },
            }
        )

        self.assertTrue(response["ok"])
        self.assertEqual(response["data"]["objects"], [])
        self.assertTrue(response["truncated"])
        self.assertNotIn(".backup", json.dumps(response))

    def test_native_plugin_registers_only_the_three_capability_tools(
        self,
    ) -> None:
        context = Mock()
        register(context)
        names = {
            call.kwargs["name"]
            for call in context.register_tool.call_args_list
        }
        self.assertEqual(
            names,
            {
                "list_pipeline_expectations",
                "check_pipeline_expectations",
                "get_pipeline_check_history",
            },
        )

    def assert_central_worker(self) -> None:
        self.monitor()

        def session(
            specification: dict[str, Any], *, control_socket: Path
        ) -> InvestigationSession:
            return InvestigationSession(specification, request=self.control)

        def model(active: InvestigationSession, prompt: str) -> str:
            self.assertIn("unmet", prompt)
            settings = self.checks.pipelines[
                self.specification["pipeline_id"]
            ].investigation
            self.assertIn(settings["instructions"], prompt)
            self.assertIn(json.dumps(settings["objective"]), prompt)
            result = self.check(active.token)
            finding = {
                "run_id": result["data"]["check_id"],
                "summary": "Expected output is absent",
                "failed_stage": "delivery_expectation",
                "explanation": (
                    "The exact output key is absent after the deadline."
                ),
                "uncertainty": "The underlying cause is unverified.",
                "proposed_action": "Inspect the upstream delivery status.",
                "evidence": [
                    {
                        "evidence_id": result["evidence_id"],
                        "reference": result["references"][0]["reference"],
                    }
                ],
            }
            return json.dumps(
                {
                    "type": "result",
                    "exit_code": 0,
                    "text": json.dumps(finding),
                }
            )

        with (
            closing(connect(self.directory / "incidents.sqlite3")) as database,
            patch(
                "investigator.capabilities.pipeline_health.investigation.InvestigationSession",
                side_effect=session,
            ),
            patch(
                "investigator.capabilities.pipeline_health.investigation.run_once",
                side_effect=model,
            ),
        ):
            self.receive(database)
            investigate_next(database, CONFIG)
            row = database.execute("SELECT * FROM incidents").fetchone()
            self.assertEqual(row["status"], "complete", row["last_error"])
            self.assertEqual(row["attempts"], 1)
            finding = json.loads(row["finding"])
            self.assertTrue(finding["evidence"][0]["session_id"])
            self.assertEqual(finding["evidence"][0]["run_id"], row["id"])

    def test_each_incident_saves_its_configured_investigation(self) -> None:
        definition = copy.deepcopy(self.definition)
        second = copy.deepcopy(definition["pipelines"]["daily_orders"])
        second["investigation"] = {
            "objective": "Compare upstream delivery and downstream processing",
            "instructions": "Report competing causes and a safe next check.",
        }
        definition["pipelines"]["other_delivery"] = second
        expected = {
            name: copy.deepcopy(pipeline["investigation"])
            for name, pipeline in definition["pipelines"].items()
        }
        self.use(parse(definition))
        self.monitor()
        second["investigation"]["instructions"] = "Edited after detection."

        with closing(
            connect(self.directory / "incidents.sqlite3")
        ) as database:
            self.assertEqual(self.receive(database), 2)
            self.assertEqual(self.receive(database), 0)
            rows = database.execute(
                """
                SELECT incidents.source_id, observation_definitions.definition
                FROM incidents JOIN observation_definitions
                ON incidents.definition_revision =
                   observation_definitions.revision
                """
            ).fetchall()

        self.assertEqual(len(rows), 2)

        for row in rows:
            self.assertEqual(
                json.loads(row[1])["investigation"], expected[row[0]]
            )

        changed = parse(definition)
        original = self.checks.pipelines["other_delivery"]
        self.assertNotEqual(changed.pipelines[1].revision, original.revision)

        response = self.executor.execute(
            {
                "context_id": self.executor.register({"profile": "lab"})[
                    "context_id"
                ],
                "request": {
                    "tool": "list_pipeline_expectations",
                    "arguments": {"pipeline_id": "other_delivery"},
                },
            }
        )
        self.assertTrue(response["ok"], response)
        self.assertEqual(
            response["data"]["pipelines"][0]["investigation"],
            expected["other_delivery"],
        )

    def use_lab(self, milliseconds: bool = False) -> PipelineFixture:
        fixture = PipelineFixture()
        suffix = ".000Z" if milliseconds else "Z"
        fixture.produce(occurrence="2026-10-30T09:00:00" + suffix)
        fixture.produce(occurrence="2026-10-30T09:01:00" + suffix)
        definition = copy.deepcopy(self.examples[1])
        definition["pipelines"]["synthetic_loader"]["identity"][
            "timestamp_format"
        ] = "utc_milliseconds" if milliseconds else "utc_seconds"
        definition["pipelines"]["synthetic_loader"]["schedule"]["anchor"] = (
            "2026-10-30T09:00:00Z"
        )
        self.use(parse(definition))
        pipeline = self.checks.pipelines["synthetic_loader"]
        expectation = pipeline.expectations[0]
        occurrence = pipeline.occurrence("2026-10-30T09:00:00Z")
        self.now = pipeline.deadline(occurrence)
        self.specification = {
            "pipeline_id": pipeline.name,
            "expectation_id": expectation.name,
            "occurrence": occurrence.identifier,
            "revision": pipeline.revision,
            "source_scope": self.checks.target(
                pipeline, expectation, occurrence
            ).scope,
        }

        def execute(
            action: ApprovedAction,
            environment: dict[str, str],
            deadline: Deadline,
        ) -> tuple[dict[str, Any], bytes | None]:
            deadline.remaining()

            if action.operation == "GetObject":
                payload = json.dumps(
                    fixture.objects[action.parameters["Key"]]
                ).encode()
                return {
                    "ContentRange": (
                        f"bytes 0-{len(payload) - 1}/{len(payload)}"
                    )
                }, payload

            self.assertEqual(action.operation, "ListObjectsV2")
            prefix = action.parameters["Prefix"]
            keys = [key for key in fixture.objects if key.startswith(prefix)]
            return {
                "Name": CONFIG["bucket"],
                "Prefix": prefix,
                "Contents": [{"Key": key, "Size": 10} for key in keys],
                "KeyCount": len(keys),
                "IsTruncated": False,
            }, None

        self.backend.execute.side_effect = execute
        return fixture

    def test_on_demand_checks_leave_monitoring_history_unchanged(
        self,
    ) -> None:
        token = self.opened()
        self.assertEqual(self.check(token)["data"]["status"], "fail")
        before = self.check(token, "get_pipeline_check_history")["data"]
        self.assertEqual(before["observations"], [])
        self.assertEqual(before["coverage"], "unknown")
        self.monitor()
        after = self.check(token, "get_pipeline_check_history")["data"]
        self.assertEqual(
            [item["status"] for item in after["observations"]], ["fail"]
        )
        self.assertFalse(self.events.with_name("incidents.sqlite3").exists())

    def test_daily_incident_uses_central_worker(self) -> None:
        self.assert_central_worker()

    def test_minute_lab_incident_uses_same_central_worker(self) -> None:
        self.use_lab()
        self.assert_central_worker()

    def test_supporting_input_reads_use_exact_delivery_and_receipts(
        self,
    ) -> None:
        fixture = self.use_lab()
        record = fixture.entries[0]
        key = f"input/{record['run_id']}.json"
        token = self.opened()

        def read(selected_key: str) -> dict[str, Any]:
            return self.executor.execute(
                {
                    "context_id": token,
                    "request": {
                        "tool": "read_s3_object",
                        "arguments": {
                            "bucket": CONFIG["bucket"],
                            "key": selected_key,
                        },
                    },
                }
            )

        response = read(key)
        self.assertTrue(response["ok"], response)
        self.assertEqual(
            response["references"][0]["reference"],
            f"s3://{CONFIG['bucket']}/{key}",
        )
        self.assertFalse(read(key + ".backup")["ok"])
        self.assertFalse(read("input/another-delivery.json")["ok"])

    def test_off_schedule_occurrences_and_changed_scopes_are_denied(
        self,
    ) -> None:
        self.use_lab()

        for changes in (
            {"occurrence": "2026-10-30T09:00:30Z"},
            {"expectation_id": "not_configured"},
            {"source_scope": "0" * 64},
        ):
            with self.assertRaises(PolicyDenied):
                self.executor.register({**self.specification, **changes}, 1000)

        token = self.opened()
        self.now += 301
        self.assertEqual(self.check(token)["error"], "context_expired")

    def test_discovery_resolves_exact_supporting_sources(self) -> None:
        self.use_lab()
        response = self.executor.execute(
            {
                "context_id": self.opened(),
                "request": {
                    "tool": "list_pipeline_expectations",
                    "arguments": {},
                },
            }
        )
        self.assertTrue(response["ok"], response)
        self.assertEqual(
            set(response["data"]["sources"]),
            {"synthetic_loader.input", "synthetic_loader.output_arrived"},
        )
        self.assertEqual(len(response["data"]["targets"]), 2)
        self.assertEqual(response["references"], [])
        self.backend.execute.assert_not_called()

    def test_timestamp_identity_supports_direct_keys(self) -> None:
        fixture = self.use_lab()
        definition = copy.deepcopy(self.examples[1])
        definition["pipelines"]["synthetic_loader"]["identity"] = {
            "kind": "timestamp",
            "timestamp_format": "utc_seconds",
        }
        self.use(parse(definition))
        self.specification["revision"] = self.checks.pipelines[
            "synthetic_loader"
        ].revision
        key = "output/2026-10-30T09:00:00Z.json"
        fixture.objects[key] = {"loaded": True}
        token = self.opened()
        result = self.check(token)
        self.assertEqual(result["data"]["status"], "pass")
        self.assertEqual(result["data"]["target"]["key"], key)
        result = self.executor.execute(
            {
                "context_id": token,
                "request": {
                    "tool": "read_s3_object",
                    "arguments": {"bucket": CONFIG["bucket"], "key": key},
                },
            }
        )
        self.assertTrue(result["ok"], result)


if __name__ == "__main__":
    unittest.main()
