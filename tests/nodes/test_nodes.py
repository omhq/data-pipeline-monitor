import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from typing import Any

from collector.execution import Deadline
from nodes.base import Node, open_json
from nodes.connections import Connections
from nodes.databases import SnowflakeDatabase
from nodes.errors import NodeError, TooMuch
from nodes.registry import NODES, create_nodes
from nodes.settings import REQUIRED
from nodes.times import time_ms
from observations.configuration import InvalidConfiguration

from .support import AWS, FakeLogs, connections, span


def node(found: Connections, **settings: Any) -> Node:
    return create_nodes({"one": settings}, found)["one"]


class SharedTests(unittest.TestCase):
    def test_times_are_read_from_every_common_form(self) -> None:
        for value in (
            1_798_662_600_000,
            1_798_662_600,
            "1798662600.000000000",
            "2026-12-30T20:30:00Z",
            "2026-12-30 20:30:00",
            "2026-12-30T15:30:00-05:00",
        ):
            with self.subTest(value=value):
                self.assertEqual(time_ms(value), 1_798_662_600_000)

        for value in (None, True, "soon", "nan", -1, [1]):
            with self.subTest(value=value):
                self.assertIsNone(time_ms(value))

    def test_json_text_is_opened_only_where_asked(self) -> None:
        record = {"a": {"b": '{"c": 1}', "d": '{"c": 1}'}, "e": "not json"}
        self.assertEqual(
            open_json(record, ("a.b", "e", "missing.x")),
            {"a": {"b": {"c": 1}, "d": '{"c": 1}'}, "e": "not json"},
        )

    def test_every_example_is_a_valid_setting(self) -> None:
        for kind in NODES.values():
            for setting in kind.all_settings():
                with self.subTest(node=kind.name, setting=setting.name):
                    setting.read(setting.example)

                    if setting.default is not REQUIRED:
                        setting.read(setting.default)


class LogTests(unittest.TestCase):
    def setUp(self) -> None:
        self.found = connections(logs=AWS)
        self.source = {
            "node": "cloudwatch_logs",
            "connection": "logs",
            "log_group": "/app",
        }

    def test_reads_all_pages_and_only_its_own_time(self) -> None:
        lines = [(at, {"n": at}) for at in range(2500)]
        FakeLogs.replace_in(self.found, "logs", lines)
        records = list(node(self.found, **self.source).records(span(1, 2400)))
        self.assertEqual(
            [item.time_ms for item in records], list(range(1, 2400))
        )
        self.assertEqual(records[0].fields, {"n": 1})

    def test_large_lines_are_read_in_smaller_pages(self) -> None:
        lines: list[tuple[int, Any]] = [
            (at, "x" * 300_000) for at in range(30)
        ]
        FakeLogs.replace_in(self.found, "logs", lines)
        records = list(node(self.found, **self.source).records(span(0, 100)))
        self.assertEqual(len(records), 30)
        self.assertEqual(records[0].fields, {"message": "x" * 300_000})

    def test_other_log_groups_are_refused(self) -> None:
        with self.assertRaisesRegex(InvalidConfiguration, "allows /app"):
            node(self.found, **{**self.source, "log_group": "/secret"})


class SqlTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "app.sqlite3"

        with closing(sqlite3.connect(self.path)) as database:
            database.executescript(
                """
                CREATE TABLE orders (id, status, at);
                INSERT INTO orders VALUES
                    (1, 'new', '2026-12-30T20:00:00.000Z'),
                    (2, 'new', '2026-12-30T20:01:00.000Z'),
                    (3, 'new', '2026-12-30T20:02:00.000Z');
                """
            )

        self.found = connections(
            shop={"kind": "sqlite", "path": str(self.path)}
        )
        self.source = {
            "node": "sql",
            "connection": "shop",
            "time": "at",
            "query": "SELECT * FROM orders WHERE at < :end AND at >= :start",
        }

    def test_rows_become_records_with_a_stable_identity(self) -> None:
        start = time_ms("2026-12-30T20:00:00Z") or 0
        found = node(self.found, **self.source)
        first = list(found.records(span(start, start + 120_000)))
        self.assertEqual([item.fields["id"] for item in first], [1, 2])
        self.assertEqual(
            first, list(found.records(span(start, start + 120_000)))
        )

    def test_queries_that_could_change_data_are_refused(self) -> None:
        for query in (
            "DELETE FROM orders WHERE at < :end AND at > :start",
            "SELECT :start, :end; DROP TABLE orders",
            "SELECT * FROM orders",
        ):
            with (
                self.subTest(query=query),
                self.assertRaises(InvalidConfiguration),
            ):
                node(self.found, **{**self.source, "query": query})

    def test_slow_query_is_stopped(self) -> None:
        query = (
            "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n)"
            " SELECT max(i) AS at, :start, :end FROM n"
        )
        found = node(self.found, **{**self.source, "query": query})

        with self.assertRaises(TooMuch):
            list(found.records(span(0, 10, seconds=0.3)))


class SnowflakeTests(unittest.TestCase):
    def ask(self, *answers: tuple[int, dict[str, Any]]) -> list[Any]:
        self.sent: list[tuple[str, str, Any]] = []
        waiting = list(answers)

        def send(
            method: str, path: str, body: Any, deadline: Deadline
        ) -> tuple[int, dict[str, Any]]:
            self.sent.append((method, path, body))
            return waiting.pop(0)

        settings = {"role": "R", "warehouse": "W", "database": "D"}
        database = SnowflakeDatabase(settings, send)
        return list(database.query("SELECT ?", ["2026-12-30"], Deadline(20)))

    def test_waits_for_the_answer_and_reads_every_part(self) -> None:
        columns = [
            {"name": "ID", "type": "fixed"},
            {"name": "AT", "type": "TIMESTAMP_NTZ"},
            {"name": "EXTRA", "type": "variant"},
            {"name": "DONE", "type": "boolean"},
        ]
        rows = self.ask(
            (202, {"statementHandle": "h"}),
            (
                200,
                {
                    "resultSetMetaData": {
                        "rowType": columns,
                        "partitionInfo": [{}, {}],
                    },
                    "data": [["1", "1798662600.500000000", '{"a": 1}', None]],
                },
            ),
            (200, {"data": [["2", "1798662600500000000", None, "true"]]}),
        )
        self.assertEqual(rows[0]["extra"], {"a": 1})
        self.assertEqual(rows[0]["at"], rows[1]["at"])
        self.assertEqual(rows[1]["id"], "2")
        self.assertIs(rows[1]["done"], True)
        self.assertEqual(
            [item[1] for item in self.sent],
            [
                "/api/v2/statements",
                "/api/v2/statements/h",
                "/api/v2/statements/h?partition=1",
            ],
        )
        self.assertEqual(
            self.sent[0][2]["bindings"],
            {"1": {"type": "TEXT", "value": "2026-12-30"}},
        )

    def test_error_text_that_may_quote_data_is_dropped(self) -> None:
        with self.assertRaises(NodeError) as caught:
            self.ask((422, {"code": "100038", "message": "value 'Jane'"}))

        self.assertIn("100038", caught.exception.hint)
        self.assertNotIn("Jane", caught.exception.hint)


class CodeTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name)

    def run_code(self, code: str, seconds: float = 20) -> list[Any]:
        (self.folder / "mine.py").write_text(code)
        found = connections(
            scripts={"kind": "code", "folder": str(self.folder)}
        )
        made = node(
            found,
            node="python",
            connection="scripts",
            file="mine",
            options={"region": "east"},
        )
        return list(made.records(span(1000, 2000, seconds)))

    def test_yields_records_and_ignores_what_it_prints(self) -> None:
        [record] = self.run_code(
            "def read(start, end, options):\n"
            "    print('hello')\n"
            "    yield {'time': start / 1000 + 0.5, **options}\n"
        )
        self.assertEqual(record.time_ms, 1500)
        self.assertEqual(record.fields["region"], "east")

    def test_mistake_says_which_line(self) -> None:
        with self.assertRaises(NodeError) as caught:
            self.run_code("def read(start, end, options):\n    yield 1 / 0\n")

        self.assertEqual(
            caught.exception.hint,
            "ZeroDivisionError on line 2: division by zero",
        )

    def test_endless_code_is_stopped(self) -> None:
        with self.assertRaises(NodeError):
            self.run_code(
                "def read(start, end, options):\n"
                "    while True: pass\n    yield\n",
                seconds=1,
            )

    def test_memory_is_limited(self) -> None:
        with self.assertRaises(NodeError):
            self.run_code(
                "def read(start, end, options):\n"
                "    yield {'time': 1, 'x': len('x' * 10**10)}\n"
            )

    def test_environment_is_not_passed_on(self) -> None:
        with self.assertRaises(NodeError) as caught:
            self.run_code(
                "import os\n"
                "def read(start, end, options):\n"
                "    raise ValueError(sorted(os.environ))\n    yield\n"
            )

        names = json.loads(
            caught.exception.hint.split(": ", 1)[1].replace("'", '"')
        )
        self.assertLessEqual(set(names), {"LANG", "LC_CTYPE", "PATH"})


if __name__ == "__main__":
    unittest.main()
