import contextlib
import io
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import Mock, patch

from collector import poll
from collector.definition import plan, resolve_sources
from collector.registered import CONNECTORS
from incidents.database import connect
from investigator.runtime import investigation_worker
from investigator.runtime.locking import investigation_lock
from legacy_monitor import pool
from legacy_monitor.log_rules.consumer import consume
from observations import store
from observations.models import Event, Page
from observations.subscriptions import manifest

from .fixtures import EvidenceFixture
from .test_cloudwatch_collection import log_event
from .test_collector import event, finding, ingest
from .test_executor import CONFIG, RUN_ID
from .test_observation_rules import definition

if TYPE_CHECKING:
    from investigator.runtime.sessions import InvestigationSession


class PollTests(unittest.TestCase):
    def prepare(self, root: Path) -> tuple[list[str], Path]:
        config = root / "config.json"
        config.write_text(json.dumps(CONFIG))

        collection = root / "collection.json"
        value = definition()
        value["pipelines"]["synthetic_loader"]["problems"] = {
            "failure": {
                "log": "processor_logs",
                "severity": "error",
                "match": {"contains": "failed"},
            }
        }
        (root / "rules.json").write_text(json.dumps(value))
        collection.write_text(
            json.dumps(
                plan(
                    resolve_sources(
                        {
                            "version": 2,
                            "sources": {
                                "processor_logs": {
                                    "connector": "cloudwatch_logs",
                                    "region": CONFIG["region"],
                                    "location": CONFIG["log_group"],
                                }
                            },
                        },
                        CONNECTORS.configure(CONFIG),
                    ),
                    (manifest(value),),
                )
            )
        )

        findings = root / "findings"
        findings.mkdir()

        return [
            "poll",
            "--config",
            str(config),
            "--plan",
            str(collection),
            "--state",
            str(root),
        ], findings

    def test_busy_chat_keeps_polling_without_spending_an_attempt(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            arguments, findings = self.prepare(Path(directory))

            with contextlib.closing(
                connect(findings / "incidents.sqlite3")
            ) as db:
                ingest(db, [event("d" * 24)], 100)

            reader = Mock(account_id=CONFIG["account_id"])
            reader.read.return_value = Page((), None)

            with (
                investigation_lock(findings / ".investigation.lock"),
                patch("sys.argv", arguments),
                patch.object(poll, "ConnectorReader", return_value=reader),
                patch.object(poll.time, "time", return_value=1000),
                patch.object(poll.os, "umask"),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                poll.main()

            reader.read.assert_called_once()

            with sqlite3.connect(findings / "incidents.sqlite3") as db:
                self.assertEqual(
                    db.execute("SELECT COUNT(*) FROM attempts").fetchone()[0],
                    0,
                )
                self.assertEqual(
                    db.execute("SELECT status FROM incidents").fetchone()[0],
                    "pending",
                )

            self.assertTrue((findings.parent / "last-poll.json").exists())

    def test_independent_worker_consumes_committed_incident(
        self,
    ) -> None:
        fixture = EvidenceFixture()
        incident = {
            "pipeline": "synthetic-loader",
            "status": "failed",
            "run_id": RUN_ID,
            "attempt_id": "attempt-1",
            "timestamp": "1970-01-01T00:16:40Z",
        }

        reader = Mock(account_id=CONFIG["account_id"])
        entry = log_event(message=json.dumps(incident))
        reader.read.return_value = Page(
            (Event(entry["eventId"], entry["timestamp"], entry),), None
        )

        def model(session: InvestigationSession, prompt: str) -> str:
            self.assertIn("untrusted", prompt.lower())

            response = fixture.read(session)
            value = finding()
            value["evidence"] = [
                {
                    "evidence_id": response["evidence_id"],
                    "reference": response["references"][0]["reference"],
                }
            ]

            return json.dumps(
                {
                    "type": "result",
                    "exit_code": 0,
                    "text": json.dumps(value),
                }
            )

        with tempfile.TemporaryDirectory() as directory:
            arguments, findings = self.prepare(Path(directory))

            with (
                patch("sys.argv", arguments),
                patch.object(poll, "ConnectorReader", return_value=reader),
                patch.object(poll.time, "time", return_value=1000),
                patch.object(poll.os, "umask"),
                patch(
                    "investigator.runtime.investigation.InvestigationSession",
                    side_effect=fixture.session,
                ),
                patch(
                    "investigator.runtime.investigation.run_once",
                    side_effect=model,
                ),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                poll.main()
                root = Path(directory)
                with (
                    contextlib.closing(
                        store.connect(root / store.FILENAME)
                    ) as observations,
                    contextlib.closing(
                        pool.connect(root / pool.FILENAME)
                    ) as events,
                ):
                    result = consume(
                        json.loads((root / "rules.json").read_text()),
                        json.loads((root / "collection.json").read_text()),
                        observations,
                        events,
                        1000,
                    )

                self.assertEqual(result["events_emitted"], 1)
                self.assertFalse((findings / "incidents.sqlite3").exists())
                self.assertFalse((findings / "reports").exists())
                with patch(
                    "sys.argv",
                    [
                        "investigate",
                        "--config",
                        str(Path(directory) / "config.json"),
                        "--findings",
                        str(findings),
                        "--events",
                        str(root / pool.FILENAME),
                    ],
                ):
                    investigation_worker.main()

            with sqlite3.connect(findings / "incidents.sqlite3") as db:
                self.assertEqual(
                    db.execute(
                        "SELECT id, status, attempts, severity FROM incidents"
                    ).fetchone(),
                    (RUN_ID, "complete", 1, "error"),
                )

            exported = json.loads((findings / "incidents.jsonl").read_text())
            receipt = exported["finding"]["evidence"][0]

            self.assertEqual(receipt["observation"], "object_sample")

            report = (findings / "reports" / f"{RUN_ID}.md").read_text()

            self.assertIn(receipt["sha256"], report)
            self.assertIn("Severity: **error**", report)
            self.assertEqual(fixture.operations[-1], "close")


if __name__ == "__main__":
    unittest.main()
