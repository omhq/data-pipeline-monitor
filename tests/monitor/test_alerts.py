import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path

from monitor import alerts, pool
from monitor.pool import Level
from tests.monitor.test_pool import EVENT

NOW = 1_800_000_000


class AlertTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.sent: list[tuple[str, str]] = []

    def add(
        self, identifier: str, level: Level = "bad", *, recovered: bool = False
    ) -> None:
        event = replace(
            EVENT,
            identifier=identifier,
            level=level,
            detected_at=NOW - 60,
            summary=f"summary of {identifier}",
            details={"recovered": recovered},
        )

        with closing(pool.connect(self.directory / pool.FILENAME)) as events:
            with events:
                pool.emit(events, [event])

    def send(self, now: int = NOW) -> int:
        result = alerts.send(
            self.directory,
            lambda subject, message: self.sent.append((subject, message)),
            now,
        )
        return result["events_sent"]

    def test_only_bad_events_and_recoveries_are_sent_once(self) -> None:
        self.assertEqual(self.send(), 0)
        self.add("fine", "good")
        self.add("odd", "warning")
        self.assertEqual(self.send(), 0)
        self.add("broken")
        self.add("fixed", "good", recovered=True)
        self.assertEqual(self.send(), 2)
        self.assertIn("1 problem in", self.sent[0][0])
        self.assertIn("BAD  summary of broken", self.sent[0][1])
        self.assertIn("RECOVERED  summary of fixed", self.sent[0][1])
        self.assertNotIn("summary of odd", self.sent[0][1])
        self.assertEqual(self.send(NOW + alerts.INTERVAL_SECONDS), 0)

    def test_later_problems_wait_for_the_next_hourly_email(self) -> None:
        self.add("first")
        self.assertEqual(self.send(), 1)
        self.add("second")
        self.add("third")
        self.assertEqual(self.send(NOW + 60), 0)
        self.assertEqual(self.send(NOW + alerts.INTERVAL_SECONDS), 2)
        self.assertEqual(len(self.sent), 2)

    def test_a_failed_email_is_tried_again(self) -> None:
        self.add("first")

        def fail(_subject: str, _message: str) -> None:
            raise RuntimeError("not sent")

        with self.assertRaises(RuntimeError):
            alerts.send(self.directory, fail, NOW)

        self.assertEqual(self.send(), 1)

    def test_long_lists_are_shortened(self) -> None:
        for number in range(alerts.MAX_LINES + 3):
            self.add(f"event-{number}")

        self.send()
        self.assertIn("and 3 more", self.sent[0][1])


if __name__ == "__main__":
    unittest.main()
