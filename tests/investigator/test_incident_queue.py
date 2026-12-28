import json
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from typing import Any
from unittest.mock import patch

from incidents.database import connect
from incidents.queue import (
    LostClaim,
    budget_status,
    claim,
    finish,
)
from investigator.runtime import investigation_worker as worker
from investigator.runtime.locking import investigation_lock

from .test_collector import RUN, event, ingest
from .test_executor import CONFIG


class IncidentQueueTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.database = self.root / "incidents.sqlite3"
        self.config = self.root / "config.json"
        self.config.write_text(json.dumps(CONFIG))

        with closing(connect(self.database)) as db:
            ingest(db, [event()], 100)

    def run_worker(self) -> None:
        with (
            patch(
                "sys.argv",
                [
                    "investigation_worker",
                    "--config",
                    str(self.config),
                    "--findings",
                    str(self.root),
                ],
            ),
            patch.object(worker.os, "umask"),
        ):
            worker.main()

    def test_committed_claim_survives_abrupt_process_exit(self) -> None:
        script = """
import os
import sys
from incidents.database import connect
from incidents.queue import claim
connection = connect(sys.argv[1])
assert claim(connection, 100) is not None
os._exit(0)
"""
        subprocess.run(
            [sys.executable, "-c", script, str(self.database)],
            check=True,
            capture_output=True,
            timeout=10,
        )

        with closing(connect(self.database)) as db:
            self.assertEqual(db.execute("PRAGMA synchronous").fetchone()[0], 3)
            self.assertEqual(
                db.execute("PRAGMA journal_mode").fetchone()[0], "delete"
            )
            self.assertIsNone(
                claim(db, 699, incident_id=RUN, skip_backoff=True)
            )
            recovered = claim(db, 700)
            assert recovered is not None
            self.assertEqual(recovered["attempts"], 2)
            self.assertEqual(recovered["last_error"], "attempt_interrupted")
            self.assertEqual(budget_status(db, 700)["used"], 2)
            self.assertEqual(
                db.execute("PRAGMA integrity_check").fetchone()[0], "ok"
            )

    def test_uncommitted_detection_is_rolled_back_after_process_death(
        self,
    ) -> None:
        script = """
import os
import sys
from incidents.database import connect
connection = connect(sys.argv[1])
connection.execute("UPDATE incidents SET severity = 'critical'")
os._exit(0)
"""
        subprocess.run(
            [sys.executable, "-c", script, str(self.database)],
            check=True,
            capture_output=True,
            timeout=10,
        )
        with closing(connect(self.database)) as db:
            self.assertEqual(
                db.execute("SELECT severity FROM incidents").fetchone()[0],
                "error",
            )
            self.assertEqual(
                db.execute("PRAGMA integrity_check").fetchone()[0], "ok"
            )

    def test_expired_and_replaced_claims_cannot_publish(self) -> None:
        with closing(connect(self.database)) as db:
            original = claim(db, 100)
            assert original is not None
            with self.assertRaises(LostClaim):
                finish(
                    db,
                    RUN,
                    claim_token=original["claim_token"],
                    finding={"stale": True},
                    now=700,
                )

            recovered = claim(db, 700)
            assert recovered is not None
            with self.assertRaises(LostClaim):
                finish(
                    db,
                    RUN,
                    claim_token=original["claim_token"],
                    finding={"stale": True},
                    now=701,
                )

            finish(
                db,
                RUN,
                claim_token=recovered["claim_token"],
                finding={"current": True},
                now=701,
            )
            with self.assertRaises(LostClaim):
                finish(
                    db,
                    RUN,
                    claim_token=recovered["claim_token"],
                    error="late failure",
                    now=702,
                )
            self.assertEqual(
                json.loads(
                    db.execute("SELECT finding FROM incidents").fetchone()[0]
                ),
                {"current": True},
            )

    def test_competing_connections_spend_only_one_attempt(self) -> None:
        barrier = threading.Barrier(2)

        def compete(_index: int) -> dict[str, Any] | None:
            with closing(connect(self.database)) as db:
                barrier.wait(timeout=5)
                return claim(db, 100)

        with ThreadPoolExecutor(max_workers=2) as pool:
            attempts = list(pool.map(compete, range(2)))

        self.assertEqual(sum(row is not None for row in attempts), 1)
        with closing(connect(self.database)) as db:
            self.assertEqual(budget_status(db, 100)["used"], 1)

    def test_crashes_eventually_exhaust_without_refunding_attempts(
        self,
    ) -> None:
        for now in (100, 700, 1300):
            with closing(connect(self.database)) as db:
                self.assertIsNotNone(claim(db, now))

        with closing(connect(self.database)) as db:
            self.assertIsNone(
                claim(db, 1900, incident_id=RUN, skip_backoff=True)
            )
            self.assertEqual(
                tuple(
                    db.execute(
                        "SELECT status, attempts FROM incidents"
                    ).fetchone()
                ),
                ("exhausted", 3),
            )
            self.assertEqual(budget_status(db, 1900)["used"], 3)

    def test_collection_can_commit_while_model_is_running(self) -> None:
        def model(
            row: dict[str, Any], config: dict[str, Any]
        ) -> dict[str, Any]:
            self.assertEqual(config, CONFIG)
            self.assertEqual(row["id"], RUN)
            with closing(connect(self.database)) as collector:
                ingest(collector, [event("b" * 24)], 101)
            return {"validated": True}

        with (
            closing(connect(self.database)) as db,
            patch.object(worker, "investigate", side_effect=model),
            patch.object(worker.time, "time", return_value=101),
        ):
            worker.investigate_next(db, CONFIG)
            self.assertEqual(
                [
                    tuple(row)
                    for row in db.execute(
                        "SELECT status, attempts FROM incidents ORDER BY id"
                    )
                ],
                [("complete", 1), ("pending", 0)],
            )

    def test_busy_chat_does_not_consume_an_attempt(self) -> None:
        with (
            investigation_lock(self.root / ".investigation.lock"),
            patch.object(worker, "investigate") as model,
        ):
            self.run_worker()
        model.assert_not_called()
        with closing(connect(self.database)) as db:
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM attempts").fetchone()[0], 0
            )

    def test_recovery_checks_current_authorization_before_model_calls(
        self,
    ) -> None:
        with closing(connect(self.database)) as db:
            self.assertIsNotNone(claim(db, 100))

        with (
            closing(connect(self.database)) as db,
            patch.object(worker.time, "time", return_value=700),
            patch(
                "investigator.runtime.investigation.InvestigationSession"
            ) as session,
        ):
            worker.investigate_next(
                db, {**CONFIG, "account_id": "999999999999"}
            )
            session.assert_not_called()
            self.assertEqual(
                tuple(
                    db.execute(
                        "SELECT status, attempts, last_error FROM incidents"
                    ).fetchone()
                ),
                ("pending", 2, "ValueError"),
            )

    def test_exports_rebuild_after_result_commit_without_another_attempt(
        self,
    ) -> None:
        with closing(connect(self.database)) as db:
            claimed = claim(db, 100)
            assert claimed is not None
            # A minimal validated report keeps this test about persistence.
            result: dict[str, Any] = {
                key: "saved"
                for key in (
                    "summary",
                    "failed_stage",
                    "explanation",
                    "uncertainty",
                    "proposed_action",
                )
            }
            result["evidence"] = []
            finish(
                db,
                RUN,
                claim_token=claimed["claim_token"],
                finding=result,
                now=101,
            )

        with patch.object(worker, "investigate") as model:
            self.run_worker()
        model.assert_not_called()
        self.assertTrue((self.root / "reports" / f"{RUN}.md").exists())
        self.assertEqual(
            json.loads((self.root / "incidents.jsonl").read_text())[
                "attempts"
            ],
            1,
        )


if __name__ == "__main__":
    unittest.main()
