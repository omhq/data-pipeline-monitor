import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from incidents.database import connect
from investigator import intake
from legacy_monitor import pool

from .test_collector import RUN, detected, event
from .test_executor import CONFIG

NOW = 200000
ACCOUNT = CONFIG["account_id"]


class IntakeTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / pool.FILENAME
        self.events = pool.connect(self.path)
        self.addCleanup(self.events.close)
        self.incidents = connect(":memory:")
        self.addCleanup(self.incidents.close)

    def emit(self, *events: pool.MonitorEvent) -> None:
        with self.events:
            pool.emit(self.events, list(events))

    def receive(self) -> int:
        return intake.receive(self.incidents, self.path, ACCOUNT, NOW)

    def saved(self) -> list[tuple[str, str, str]]:
        return [
            tuple(row)
            for row in self.incidents.execute(
                "SELECT id, kind, severity FROM incidents ORDER BY id"
            )
        ]

    def check(self, status: str, level: pool.Level) -> pool.MonitorEvent:
        identifier = "health-" + "c" * 32
        return pool.MonitorEvent(
            identifier=f"{identifier}-{status}",
            level=level,
            kind="delivery_check",
            subject="daily_orders",
            account=ACCOUNT,
            detected_at=NOW,
            summary="Delivery check",
            details={"result": {"check_id": identifier, "status": status}},
        )

    def test_only_actionable_recent_events_from_this_account_are_queued(
        self,
    ) -> None:
        log = detected({**event(), "message": "JDBC timed out"}, NOW)
        self.emit(
            self.check("pass", "good"),
            replace(log, identifier="log-old", detected_at=1000),
            replace(log, identifier="log-other", account="999999999999"),
            log,
        )
        self.assertEqual(self.receive(), 1)
        self.assertEqual(self.saved(), [(log.identifier, "log", "error")])
        self.assertEqual(self.receive(), 0)

    def test_repeated_delivery_problem_escalates_one_incident(self) -> None:
        self.emit(self.check("unknown", "warning"))
        self.receive()
        self.assertEqual(self.saved()[0][2], "warning")
        self.emit(self.check("fail", "bad"))
        self.receive()
        self.assertEqual(
            self.saved(), [("health-" + "c" * 32, "health", "error")]
        )

    def test_run_identifiers_group_events_from_one_run(self) -> None:
        self.emit(
            detected(event(), NOW),
            detected({**event(), "eventId": "retry"}, NOW),
        )
        self.assertEqual(self.receive(), 2)
        self.assertEqual(self.saved(), [(RUN, "run", "error")])

    def test_failed_publication_keeps_the_event_for_the_next_run(self) -> None:
        self.emit(detected(event(), NOW))

        with patch.object(intake, "publish_event", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                self.receive()

        self.assertEqual(self.receive(), 1)

    def test_replaced_pool_is_read_from_the_start(self) -> None:
        self.emit(detected(event(), NOW))
        self.receive()
        self.events.close()
        self.path.unlink()

        with closing(pool.connect(self.path)) as events, events:
            pool.emit(events, [self.check("fail", "bad")])

        self.assertEqual(self.receive(), 1)

    def test_missing_pool_queues_nothing(self) -> None:
        self.path = self.path.with_name("missing.sqlite3")
        self.assertEqual(self.receive(), 0)


if __name__ == "__main__":
    unittest.main()
