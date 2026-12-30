import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from typing import Any

from incidents.database import connect
from incidents.queue import budget_status, claim, finish
from investigator import intake
from investigator.runtime.evidence import SessionEvidenceVerifier
from investigator.runtime.findings import FindingParser
from investigator.runtime.reports import export
from investigator.runtime.sessions import SessionUnavailable
from legacy_monitor.log_rules.definition import flatten
from legacy_monitor.log_rules.detection import detect
from legacy_monitor.pool import MonitorEvent
from observations.configuration import fingerprint

from .fixtures import EvidenceFixture
from .test_executor import CONFIG
from .test_observation_rules import definition

RUN = "a" * 24
BUCKET = "test-lab-bucket"


def event(run: str = RUN) -> dict[str, Any]:
    return {
        "eventId": "event-" + run,
        "timestamp": 1000000,
        "ingestionTime": 1000001,
        "logStreamName": "test-stream",
        "message": json.dumps(
            {
                "run_id": run,
                "attempt_id": "attempt-1",
                "pipeline": "synthetic-loader",
                "status": "failed",
            }
        ),
    }


def detected(record: dict[str, Any], now: int) -> MonitorEvent:
    """Build the event that the monitor emits for a matched record."""
    value = definition()
    (event,) = detect(
        "processor_logs",
        {
            "key": fingerprint([CONFIG["account_id"], CONFIG["log_group"]]),
            "account": CONFIG["account_id"],
            "connector": "cloudwatch_logs",
            "region": CONFIG["region"],
            "location": CONFIG["log_group"],
        },
        record,
        {"synthetic_loader.connection_failure": [[0, 1]]},
        flatten(value),
        now,
        {
            "synthetic_loader": value["pipelines"]["synthetic_loader"][
                "investigation"
            ]
        },
    )
    return event


def ingest(
    db: sqlite3.Connection, events: list[dict[str, Any]], now: int
) -> None:
    """Queue detected run events for persistence and budget tests."""
    with db:
        for item in events:
            intake.publish_event(db, detected(item, now))


def finding() -> dict[str, Any]:
    return {
        "run_id": RUN,
        "summary": "Invalid amount",
        "failed_stage": "validate",
        "explanation": "Input record has a nonnumeric amount.",
        "uncertainty": "No producer evidence is available.",
        "proposed_action": "Validate the producer schema.",
        "evidence": [
            {
                "evidence_id": "b" * 32,
                "reference": f"s3://{BUCKET}/input/{RUN}.json",
            }
        ],
    }


class CollectorTests(unittest.TestCase):
    def test_duplicate_delivery_retry_and_atomic_exports(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            db = connect(root / "ledger.sqlite")

            ingest(db, [event(), event()], 100)
            row = claim(db, 100)

            if row is None:
                self.fail("Expected a queued incident")

            finish(
                db,
                row["id"],
                claim_token=row["claim_token"],
                error="provider failure",
                now=100,
            )

            self.assertIsNone(claim(db, 699))

            row = claim(db, 700)

            if row is None:
                self.fail("Expected a retryable incident")

            fixture = EvidenceFixture()

            with fixture.session() as session:
                response = fixture.read(session)
                value = finding()
                value["evidence"][0]["evidence_id"] = response["evidence_id"]
                verified = FindingParser(
                    SessionEvidenceVerifier(session)
                ).parse(
                    json.dumps(
                        {
                            "type": "result",
                            "exit_code": 0,
                            "text": json.dumps(value),
                        }
                    ),
                    RUN,
                )

            finish(
                db,
                row["id"],
                claim_token=row["claim_token"],
                finding=verified,
                now=701,
            )

            ingest(db, [event()], 800)
            self.assertIsNone(claim(db, 800))

            export(db, root)

            self.assertEqual(
                len((root / "incidents.jsonl").read_text().splitlines()), 1
            )
            self.assertTrue((root / "reports" / f"{RUN}.md").exists())
            self.assertEqual(
                db.execute("SELECT attempts FROM incidents").fetchone()[0], 2
            )

    def test_crashed_investigation_keeps_retry_and_hourly_budget(self) -> None:
        db = connect(":memory:")
        ingest(db, [event()], 100)

        self.assertIsNotNone(claim(db, 100, hourly_limit=1))
        self.assertIsNone(claim(db, 800, hourly_limit=1))
        row = claim(db, 3700, hourly_limit=1)
        assert row is not None

        finish(
            db,
            RUN,
            claim_token=row["claim_token"],
            error="provider failure",
            now=3700,
        )

        row = claim(db, 7300, hourly_limit=1)
        assert row is not None
        finish(
            db,
            RUN,
            claim_token=row["claim_token"],
            error="provider failure",
            now=7300,
        )

        self.assertIsNone(claim(db, 10900))
        self.assertEqual(
            db.execute("SELECT status FROM incidents").fetchone()[0],
            "exhausted",
        )

    def test_final_result_requires_success_and_incident_scoped_evidence(
        self,
    ) -> None:
        payload = {
            "type": "result",
            "exit_code": 0,
            "text": json.dumps(finding()),
        }

        fixture = EvidenceFixture()

        with fixture.session() as session:
            response = fixture.read(session)
            parser = FindingParser(SessionEvidenceVerifier(session))

            valid = finding()
            valid["evidence"] = [
                {
                    "reference": valid["evidence"][0]["reference"],
                    "evidence_id": response["evidence_id"],
                }
            ]
            payload["text"] = json.dumps(valid)

            self.assertEqual(
                parser.parse(json.dumps(payload), RUN)["run_id"],
                RUN,
            )

            payload["exit_code"] = 1
            with self.assertRaises(ValueError):
                parser.parse(json.dumps(payload), RUN)

            payload["exit_code"] = 0
            invalid = {**valid, "explanation": {"observed": "Nonnumeric"}}
            payload["text"] = json.dumps(invalid)
            with self.assertRaises(ValueError):
                parser.parse(json.dumps(payload), RUN)

            invalid = {
                **valid,
                "evidence": [
                    {
                        "reference": "s3://unrelated-bucket/private.json",
                        "evidence_id": response["evidence_id"],
                    }
                ],
            }
            payload["text"] = json.dumps(invalid)
            with self.assertRaises(SessionUnavailable):
                parser.parse(json.dumps(payload), RUN)

    def test_three_attempts_across_clock_hour_boundary_and_expiry(
        self,
    ) -> None:
        with closing(connect(":memory:")) as database:
            runs = [f"{number:024x}" for number in range(1, 5)]
            ingest(database, [event(run) for run in runs], 100)

            for now in (3590, 3591, 3592):
                row = claim(database, now)
                if row is None:
                    self.fail("Expected a queued incident")

                finish(
                    database,
                    row["id"],
                    claim_token=row["claim_token"],
                    finding={"verified": True},
                    now=now,
                )

            self.assertIsNone(claim(database, 3600))
            self.assertIsNone(claim(database, 7189))
            self.assertIsNotNone(claim(database, 7190))
            self.assertEqual(
                database.execute("SELECT COUNT(*) FROM attempts").fetchone()[
                    0
                ],
                4,
            )

    def test_targeted_trial_keeps_hourly_budget(self) -> None:
        with closing(connect(":memory:")) as database:
            target = "b" * 24
            ingest(database, [event(RUN)], 100)
            ingest(database, [event(target)], 200)

            row = claim(database, 200, incident_id=target)

            if row is None:
                self.fail("Expected the targeted incident")

            self.assertEqual(row["id"], target)
            self.assertIsNone(claim(database, 201, hourly_limit=1))

    def test_hourly_status_preserves_existing_attempt_history(self) -> None:
        with closing(connect(":memory:")) as database:
            ingest(database, [event()], 0)
            database.executemany(
                "INSERT INTO attempts VALUES(?,?)",
                [(f"{started:024x}", started) for started in (10, 20, 30, 40)],
            )
            database.commit()

            status = budget_status(database, 100)

            self.assertEqual(status["used"], 4)
            self.assertEqual(status["remaining"], 0)
            self.assertEqual(status["next_available_at"], 3620)
            self.assertIsNone(claim(database, 3610))
            self.assertIsNotNone(claim(database, 3620))
            self.assertEqual(budget_status(database, 3620)["used"], 3)

    def test_explicit_retry_can_skip_backoff_without_resetting_attempts(
        self,
    ) -> None:
        with closing(connect(":memory:")) as database:
            ingest(database, [event()], 100)
            row = claim(database, 100)
            assert row is not None
            finish(
                database,
                RUN,
                claim_token=row["claim_token"],
                error="provider failure",
                now=100,
            )

            with database:
                database.execute(
                    "UPDATE incidents SET next_attempt = 0 WHERE id = ?",
                    (RUN,),
                )

            self.assertIsNotNone(claim(database, 101, incident_id=RUN))
            self.assertEqual(
                database.execute(
                    "SELECT attempts FROM incidents WHERE id = ?", (RUN,)
                ).fetchone()[0],
                2,
            )


if __name__ == "__main__":
    unittest.main()
