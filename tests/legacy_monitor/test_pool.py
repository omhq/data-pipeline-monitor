import io
import json
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from legacy_monitor import events as command
from legacy_monitor import pool

EVENT = pool.MonitorEvent(
    identifier="health-1-fail",
    level="bad",
    kind="delivery_check",
    subject="daily_orders",
    account="111111111111",
    detected_at=1000,
    summary="daily_orders output is missing",
    details={"result": {}},
)


class PoolTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.path = self.root / pool.FILENAME
        self.database = pool.connect(self.path)
        self.addCleanup(self.database.close)

    def test_events_are_added_once_and_read_in_order(self) -> None:
        good = replace(EVENT, identifier="health-2-pass", level="good")

        with self.database:
            self.assertEqual(pool.emit(self.database, [EVENT, good]), 2)
            self.assertEqual(pool.emit(self.database, [EVENT]), 0)

        saved = pool.read_after(self.database, 0, 0, 10)
        self.assertEqual([item.event for item in saved], [EVENT, good])
        later = pool.read_after(self.database, saved[0].sequence, 0, 10)
        self.assertEqual([item.event for item in later], [good])
        self.assertEqual(
            pool.counts(self.database, 0), {"good": 1, "warning": 0, "bad": 1}
        )

    def test_full_pool_refuses_new_events_without_dropping_old_ones(
        self,
    ) -> None:
        with self.database:
            pool.emit(self.database, [EVENT])

        with patch.object(pool, "MAX_EVENTS", 1):
            with self.assertRaises(pool.PoolError):
                pool.emit(self.database, [replace(EVENT, identifier="other")])

        self.assertEqual(len(pool.read_after(self.database, 0, 0, 10)), 1)

    def test_retention_and_replacement_are_visible_to_readers(self) -> None:
        with self.database:
            pool.emit(self.database, [EVENT])
            pool.prune(self.database, 1000 + pool.RETENTION_SECONDS + 1)

        self.assertEqual(pool.read_after(self.database, 0, 0, 10), [])
        before = pool.pool_id(self.database)

        with self.database:
            pool.renew(self.database)

        with closing(pool.connect(self.path, readonly=True)) as reader:
            self.assertNotEqual(pool.pool_id(reader), before)

    def test_command_lists_filtered_events(self) -> None:
        with self.database:
            pool.emit(
                self.database,
                [EVENT, replace(EVENT, identifier="good", level="good")],
            )

        output = io.StringIO()

        with (
            patch(
                "sys.argv",
                ["events", "--state", str(self.root), "--level", "bad"],
            ),
            redirect_stdout(output),
        ):
            command.main()

        text = output.getvalue()
        self.assertIn(EVENT.identifier, json.dumps(text))
        self.assertNotIn('"good"', text)


if __name__ == "__main__":
    unittest.main()
