import copy
import json
import re
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import yaml

from collector.definition import feeds, plan, resolve_sources
from collector.registered import CONNECTORS
from evals.pipeline_fixtures import PipelineFixture
from investigator.capabilities.pipeline_health.extension import Extension
from investigator.capabilities.pipeline_health.tests import (
    test_pipeline_health,
)
from legacy_monitor.configure import TEMPLATES, configure
from legacy_monitor.definition import compile_definition
from legacy_monitor.pipeline_health.collection import with_collection
from legacy_monitor.pipeline_health.definition import parse
from legacy_monitor.pipeline_health.evaluator import DeliveryChecks
from legacy_monitor.pipeline_health.history import History
from observations import store
from observations.models import Event
from observations.subscriptions import manifest
from tool_boundary.executor import Executor

CONFIG = {
    **test_pipeline_health.CONFIG,
    "authentication": {"source": "instance"},
    "host_role_arn": "arn:aws:iam::111111111111:role/test-observer",
    "role_arn": "arn:aws:iam::111111111111:role/test-investigator",
}
ROOT = Path(__file__).resolve().parents[2]


class HealthConsumerTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        guide = (ROOT / "docs/OBSERVATION_CONFIG.md").read_text()
        section = guide.split("### Expect a log line", 1)[1]
        block = re.search(r"```yaml\n(.*?)\n```", section, re.S)
        assert block is not None
        self.document = yaml.safe_load(block[1])
        self.document["logs"]["processor_logs"]["location"] = CONFIG[
            "log_group"
        ]
        self.definition = compile_definition(self.document).pipeline_health
        self.parsed = parse(self.definition)
        self.catalog = {
            "version": 2,
            "sources": {
                "processor_logs": {
                    "connector": "cloudwatch_logs",
                    "region": CONFIG["region"],
                    "location": CONFIG["log_group"],
                }
            },
        }
        self.plan = plan(
            resolve_sources(self.catalog, CONNECTORS.configure(CONFIG)),
            (manifest(self.definition),),
        )
        self.source = feeds(self.plan)[0].source
        self.config = with_collection(CONFIG, self.parsed, self.plan)
        self.path = self.root / "observations.sqlite3"
        self.database = store.connect(self.path)
        self.addCleanup(self.database.close)
        self.now = int(datetime(2026, 10, 30, 9, 20, tzinfo=UTC).timestamp())
        self.start = (
            int(datetime(2026, 10, 30, 9, 0, 0, tzinfo=UTC).timestamp()) * 1000
        )
        with self.database:
            store.register(self.database, self.source, self.start)
        self.checks = DeliveryChecks(self.parsed, self.config)
        self.backend = Mock()
        self.executor = Executor(
            self.config,
            self.backend,
            Mock(),
            clock=lambda: self.now * 1000,
            extension=Extension(
                self.config,
                self.checks,
                History(self.root / "checks.sqlite3", readonly=True),
                self.path,
            ),
        )
        self.pipeline = self.parsed.pipelines[0]
        self.expectation = self.pipeline.expectations[0]
        self.occurrence = self.pipeline.occurrence("2026-10-30T09:00:00Z")
        self.specification = {
            "pipeline_id": self.pipeline.name,
            "expectation_id": self.expectation.name,
            "occurrence": self.occurrence.identifier,
            "revision": self.pipeline.revision,
            "source_scope": self.checks.target(
                self.pipeline, self.expectation, self.occurrence
            ).scope,
        }

    def check(self, **arguments: object) -> dict[str, Any]:
        token = self.executor.register(self.specification, 1000)["context_id"]
        self.addCleanup(self.executor.revoke, token, owner_uid=1000)
        return self.executor.execute(
            {
                "context_id": token,
                "request": {
                    "tool": "check_pipeline_expectations",
                    "arguments": {
                        "pipeline_id": self.pipeline.name,
                        "expectation_id": self.expectation.name,
                        "occurrence": self.occurrence.identifier,
                        **arguments,
                    },
                },
            }
        )

    def cover(self, completed: int | None = None) -> None:
        with self.database:
            store.complete_window(
                self.database,
                self.source.key,
                self.start,
                self.start + 300000,
                completed or self.now,
            )
            self.database.execute(
                "UPDATE sources SET cursor_ms = ?, status = 'ready'",
                (self.now * 1000,),
            )

    def test_complete_coverage_establishes_absence_without_aws(
        self,
    ) -> None:
        self.cover()
        response = self.check()
        self.assertTrue(response["ok"], response)
        self.assertEqual(response["data"]["status"], "fail")
        self.assertTrue(response["references"])
        self.backend.authenticate.assert_not_called()
        self.backend.execute.assert_not_called()

    def test_collection_gaps_and_unsettled_reads_are_unknown(self) -> None:
        response = self.check()
        self.assertEqual(response["data"]["status"], "unknown")
        self.cover((self.start + 300000) // 1000)
        response = self.check()
        self.assertEqual(response["data"]["status"], "unknown")
        self.assertEqual(
            response["data"]["observation"]["coverage"], "partial"
        )

    def test_ingestion_allowance_stays_pending(
        self,
    ) -> None:
        self.now = self.start // 1000 + 300
        response = self.check()
        self.assertEqual(response["data"]["status"], "pending")
        self.backend.execute.assert_not_called()

    def test_real_lab_log_satisfies_configured_event_without_pipeline_changes(
        self,
    ) -> None:
        fixture = PipelineFixture()
        delivery = fixture.produce(occurrence=self.occurrence.identifier)
        fixture.process([fixture.message(delivery["input_key"])])
        entry = next(
            record
            for record in fixture.entries
            if record.get("event") == "input_read_started"
        )
        self.assertEqual(
            entry["run_id"], self.pipeline.identity.resolve(self.occurrence)
        )
        timestamp = self.start + 1000
        with self.database:
            store.append(
                self.database,
                self.source,
                (
                    Event(
                        "existing-log-event",
                        timestamp,
                        {
                            "eventId": "existing-log-event",
                            "timestamp": timestamp,
                            "logStreamName": "loader",
                            "message": json.dumps(entry),
                        },
                    ),
                ),
                self.now,
            )
        response = self.check()
        self.assertTrue(response["ok"], response)
        self.assertEqual(response["data"]["status"], "pass")
        self.assertEqual(
            response["data"]["observation"]["facts"]["event_id"],
            "existing-log-event",
        )
        self.backend.execute.assert_not_called()

    def test_tool_cannot_supply_source_or_correlation_fields(self) -> None:
        response = self.check(source="another-source")
        self.assertFalse(response["ok"])
        self.backend.execute.assert_not_called()

    def test_compiler_resolves_consumer_graph_and_preserves_operator_yaml(
        self,
    ) -> None:
        approved = {
            **CONFIG,
            "authentication": {"source": "instance"},
            "host_role_arn": "arn:aws:iam::111111111111:role/host",
            "role_arn": "arn:aws:iam::111111111111:role/reader",
        }
        operator = self.root / "operator"
        operator.mkdir()
        source = operator / "pipelines.yaml"
        original = yaml.safe_dump(self.document)
        source.write_text(original)
        compiled = configure(
            operator,
            TEMPLATES,
            approved,
            self.root / "compiled",
        )
        self.assertEqual(len(compiled["feeds"]), 1)
        self.assertEqual(
            set(compiled["consumers"]), {"log_rules", "pipeline_health"}
        )
        self.assertEqual(source.read_text(), original)
        self.assertTrue((self.root / "compiled/collection.json").exists())
        before = (self.root / "compiled/collection.json").read_bytes()
        invalid = copy.deepcopy(self.document)
        invalid["logs"]["outside"] = invalid["logs"].pop("processor_logs")
        source.write_text(yaml.safe_dump(invalid))
        with self.assertRaises(ValueError):
            configure(
                operator,
                TEMPLATES,
                approved,
                self.root / "compiled",
            )
        self.assertEqual(
            (self.root / "compiled/collection.json").read_bytes(), before
        )
