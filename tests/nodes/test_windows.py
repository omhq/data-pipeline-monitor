import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from typing import Any

from engine.definition import parse
from engine.engine import Engine
from engine.store import Store
from nodes.node import create_nodes
from nodes.runner import Runner
from nodes.workbench import Workbench
from readers.times import iso
from tests.readers.support import MINUTE, approved

HOUR = 60 * MINUTE


def total(table: str, **settings: Any) -> dict[str, Any]:
    return {
        "connector": "shop",
        "sql": f"SELECT count(*) AS total FROM {table} "
        "WHERE at >= :start AND at < :end",
        "time": "end",
        "window": "6h",
        **settings,
    }


DEFINITION: dict[str, Any] = {
    "version": 1,
    "nodes": {
        "queue": total("sent", delay="0s"),
        # Loading may take an hour longer.
        "warehouse": total("loaded", delay="1h"),
    },
    "pipelines": {
        "orders": {
            "things": {"window": {}},
            "events": {
                "sent": {
                    "node": "queue",
                    "thing": {"window": "window"},
                    "keep": {"messages": "total"},
                },
                "loaded": {
                    "node": "warehouse",
                    "thing": {"window": "window"},
                    "keep": {"rows": "total"},
                },
            },
            "rules": {
                "all_loaded": {
                    "value": "loaded.rows",
                    "equals": {"value": "sent.messages"},
                }
            },
        }
    },
}


class WindowTests(unittest.TestCase):
    """Two totals over the same six hours are compared."""

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "shop.sqlite3"
        self.found = approved(shop={"kind": "sqlite", "path": str(self.path)})

        with closing(sqlite3.connect(self.path)) as database:
            database.executescript(
                "CREATE TABLE sent (at); CREATE TABLE loaded (at);"
            )

        # Three in the first window, and two in the second.
        self.add("sent", 1, 2, 5, 7, 11)

    def add(self, table: str, *hours: float) -> None:
        with closing(sqlite3.connect(self.path)) as database, database:
            database.executemany(
                f"INSERT INTO {table} VALUES (?)",
                [(iso(round(hour * HOUR)),) for hour in hours],
            )

    def test_totals_are_compared_once_they_are_final(self) -> None:
        definition = parse(DEFINITION)
        self.add("loaded", 1, 2)

        with closing(Store(":memory:")) as store:
            runner = Runner(
                Engine(definition, store),
                create_nodes(definition.nodes, self.found),
            )
            findings = []

            for minutes in range(5, 14 * 60, 5):
                now_ms = minutes * MINUTE

                if minutes == 6 * 60 + 30:
                    self.add("loaded", 5.9)
                if minutes == 12 * 60 + 30:
                    self.add("loaded", 11.9)

                for item in runner.tick(now_ms):
                    findings.append(
                        (minutes / 60, item.thing, item.level, item.message)
                    )

        self.assertEqual(
            [item[:3] for item in findings if item[1] >= "1970"],
            [
                (7.0, "1970-01-01T00:00:00.000Z", "good"),
                (13.0, "1970-01-01T06:00:00.000Z", "bad"),
            ],
        )
        self.assertIn("rows is 1, expected 2", findings[-1][3])

    def test_the_past_can_be_tried_from_any_time(self) -> None:
        self.add("loaded", 1, 2, 5)
        found = Workbench(self.found).try_out(DEFINITION, HOUR, 13 * HOUR)
        self.assertTrue(found["complete"], found)
        self.assertEqual(
            [item["thing"] for item in found["examples"]],
            ["1970-01-01T06:00:00.000Z"],
        )

    def test_a_sample_is_the_last_whole_window(self) -> None:
        node = DEFINITION["nodes"]["queue"]
        found = Workbench(self.found).sample(node, 12 * HOUR, 13 * HOUR)
        self.assertEqual(
            [item["fields"] for item in found["records"]],
            [{"window": "1970-01-01T06:00:00.000Z", "total": 2}],
        )


if __name__ == "__main__":
    unittest.main()
