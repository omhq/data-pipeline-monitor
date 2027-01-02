import json
import platform
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from typing import Any
from unittest.mock import patch

from connectors.errors import ReadError, TooMuch
from nodes.node import Node
from observations.configuration import InvalidConfiguration
from readers.closed_box import ALLOWED_CALLS, filter_steps

from .support import approved, span


class CodeTestCase(unittest.TestCase):
    connectors: dict[str, Any] = {}

    def run_code(
        self, code: str, seconds: float = 20, **settings: Any
    ) -> list[Any]:
        pages = {"kind": "websites", "websites": ["example.com"]}
        made = Node.create(
            {"python": code, "options": {"region": "east"}, **settings},
            approved(python=True, pages=pages, **self.connectors),
        )
        return list(made.records(span(1000, 2000, seconds)))

    def failure(self, code: str, **settings: Any) -> ReadError:
        with self.assertRaises(ReadError) as caught:
            self.run_code(code, **settings)

        return caught.exception


class CodeTests(CodeTestCase):
    def test_yields_records_and_ignores_what_it_prints(self) -> None:
        [record] = self.run_code(
            "def read(job):\n"
            "    print('hello')\n"
            "    yield {'time': job.start_ms / 1000 + 0.5, **job.options}\n"
        )
        self.assertEqual(record.time_ms, 1500)
        self.assertEqual(record.fields["region"], "east")

    def test_common_modules_work_after_the_box_is_closed(self) -> None:
        [record] = self.run_code(
            "import csv, hashlib, io, json, statistics\n"
            "from datetime import datetime\n"
            "from decimal import Decimal\n"
            "from xml.etree import ElementTree\n"
            "from zoneinfo import ZoneInfo\n"
            "def read(job):\n"
            "    day = datetime.strptime('1 July 2026', '%d %B %Y')\n"
            "    zone = day.replace(tzinfo=ZoneInfo('Asia/Tokyo'))\n"
            "    yield {\n"
            "        'zone': zone.isoformat(),\n"
            "        'rows': len(list(csv.reader(io.StringIO('a\\n1')))),\n"
            "        'mean': statistics.mean([1, 2, 3]),\n"
            "        'text': ElementTree.fromstring('<a>x</a>').text,\n"
            "        'hash': hashlib.sha256(b'x').hexdigest()[:4],\n"
            "        'sum': str(Decimal('0.1') + Decimal('0.2')),\n"
            "        'bytes': 'é'.encode('utf-16').decode('utf-16'),\n"
            "    }\n",
            time="end",
        )
        self.assertEqual(
            record.fields,
            {
                "zone": "2026-07-01T00:00:00+09:00",
                "rows": 2,
                "mean": 2,
                "text": "x",
                "hash": "2d71",
                "sum": "0.3",
                "bytes": "é",
            },
        )

    def test_mistakes_say_which_line(self) -> None:
        self.assertEqual(
            self.failure("def read(job):\n    yield 1 / 0\n").hint,
            "ZeroDivisionError on line 2: division by zero",
        )
        self.assertIn(
            "requests is not in the closed box. Use job.web(url)",
            self.failure("import requests\ndef read(job): yield\n").hint,
        )

    def test_mistakes_are_found_before_it_runs(self) -> None:
        for code, message in (
            ("def read(job:\n", "was never closed on line 1"),
            ("x = 1", "Define a function read"),
        ):
            with self.assertRaisesRegex(InvalidConfiguration, message):
                self.run_code(code)

        with self.assertRaisesRegex(InvalidConfiguration, "not allowed"):
            Node.create({"python": "def read(job): yield"}, approved())

    def test_endless_or_greedy_code_is_stopped(self) -> None:
        with self.assertRaises(TooMuch):
            self.run_code("def read(job):\n    while 1: pass\n", seconds=1)

        for value in ("'x' * 10**10", "'x' * 2_000_000"):
            self.failure(f"def read(job):\n    yield {{'x': {value}}}\n")


ESCAPE = """
import ctypes
libc = ctypes.CDLL(None, use_errno=True)

def refused(number):
    ctypes.set_errno(0)
    answer = libc.syscall(number, -1, 0, 0, 0, 0, 0)
    return answer == -1 and ctypes.get_errno() == 1

def still_open(number):
    return libc.lseek(number, 0, 1) != -1 or ctypes.get_errno() != 9
"""


class ClosedBoxTests(CodeTestCase):
    """The code gets ctypes here, so it can ask the kernel for anything."""

    def found(self, expression: str) -> Any:
        [record] = self.run_code(
            f"{ESCAPE}\ndef read(job):\n    yield {{'found': {expression}}}\n",
            time="end",
        )
        return record.fields["found"]

    def test_every_other_system_call_is_refused(self) -> None:
        machine = platform.machine()
        known = set(ALLOWED_CALLS[machine][1].values())

        if machine == "x86_64":
            # Linux never filters uretprobe and uprobe, which are for its own
            # tracing. From anywhere else they fail or end the caller.
            known |= {335, 336}

        # Numbers from 1024 on do not exist on either processor.
        self.assertEqual(
            self.found(
                f"[n for n in range(1024) if n not in {known} "
                "and not refused(n)]"
            ),
            [],
        )

    def test_nothing_else_was_left_open(self) -> None:
        # Nothing for input, output, and errors, and two pipes to the reader.
        self.assertEqual(
            len(self.found("list(filter(still_open, range(256)))")), 5
        )

    def test_usual_ways_out_are_refused(self) -> None:
        for attempt in (
            "open('/proc/self/environ')",
            "job.__init__.__globals__['os'].open('/etc/passwd', 0)",
            "__import__('os').fork()",
            "__import__('os').execv('/bin/sh', ['sh'])",
            "__import__('os').kill(__import__('os').getppid(), 9)",
        ):
            with self.subTest(attempt=attempt):
                hint = self.failure(
                    f"def read(job):\n    yield {attempt}\n"
                ).hint
                self.assertIn("PermissionError", hint)

    def test_it_knows_nothing_about_the_monitor(self) -> None:
        names = self.found("sorted(__import__('os').environ)")
        self.assertLessEqual(set(names), {"LANG", "LC_CTYPE", "PATH"})

    def test_false_messages_get_nowhere(self) -> None:
        for message in (
            "'not json'",
            "'[' * 100_000",
            """'["ask", ["query", ["x"]]]'""",
            """'["ask", ["sql", ["SELECT 1", []]]]'""",
            """'["ask", ["web", [["https://example.com"]]]]'""",
            """'["ask", ["web", ["https://secret.example"]]]'""",
            """'["record", 5]'""",
        ):
            with self.subTest(message=message):
                error = self.failure(
                    "def read(job):\n"
                    f"    job._exchange.outgoing.write({message} + '\\n')\n"
                    "    job._exchange.outgoing.flush()\n"
                    "    yield {'time': 1}\n",
                    connector="pages",
                )
                self.assertIn(error.code, ("refused", "code_stopped"))

    def test_it_runs_nothing_if_the_box_stays_open(self) -> None:
        for change in (
            (
                "def close_box() -> None:",
                "def close_box() -> None:\n    return check_closed()\n\n"
                "def unused() -> None:",
            ),
            ("REFUSE = 0x00050000 | errno.EPERM", "REFUSE = ALLOW"),
        ):
            with tempfile.TemporaryDirectory() as directory:
                broken = Path(directory) / "box.py"
                source = Path("readers/closed_box.py").read_text()
                self.assertEqual(source.count(change[0]), 1)
                broken.write_text(source.replace(*change))

                with patch("readers.python_code.BOX", broken):
                    error = self.failure("def read(job): yield {'time': 1}")

            self.assertEqual(error.code, "closed_box_unavailable")

    def test_the_filter_covers_both_processors(self) -> None:
        for machine, (_, calls) in ALLOWED_CALLS.items():
            self.assertEqual(len(filter_steps(machine)), 5 + 2 * len(calls))


class QuestionTests(CodeTestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "shop.sqlite3"

        with closing(sqlite3.connect(path)) as database:
            database.executescript(
                "CREATE TABLE orders (id); INSERT INTO orders VALUES (1), (2);"
            )

        self.connectors = {"shop": {"kind": "sqlite", "path": str(path)}}

    def test_a_connector_answers(self) -> None:
        found = self.run_code(
            "def read(job):\n"
            "    query = 'SELECT * FROM orders WHERE id > ?'\n"
            "    yield from job.sql(query, [1])\n",
            connector="shop",
            time="end",
        )
        self.assertEqual([item.fields for item in found], [{"id": 2}])

    def test_an_approved_page_is_read(self) -> None:
        page = json.dumps([{"time": 1, "id": "a"}])

        with patch(
            "connectors.websites.Websites.read", return_value=page
        ) as read:
            [found] = self.run_code(
                "import json\n"
                "def read(job):\n"
                "    yield from json.loads(job.web('https://example.com/a'))\n",
                connector="pages",
            )

        self.assertEqual(found.fields["id"], "a")
        self.assertEqual(read.call_args.args[0], "https://example.com/a")

    def test_it_only_reaches_the_connectors_that_its_node_names(self) -> None:
        error = self.failure(
            "def read(job):\n    yield job.web('https://example.com/')\n",
            connector="shop",
        )
        self.assertIn("needs a connector of kind websites", error.hint)
        self.connectors["other"] = self.connectors["shop"]

        with self.assertRaisesRegex(InvalidConfiguration, "answers job.sql"):
            self.run_code("def read(job): yield", connector=["shop", "other"])

    def test_code_cannot_hide_that_a_question_failed(self) -> None:
        for call, code in (
            ("sql('SELECT * FROM missing')", "query_failed"),
            ("sql('DROP TABLE orders')", "refused"),
            ("command('sqs list-queues')", "refused"),
            ("web('https://other.example')", "refused"),
        ):
            with self.subTest(call=call):
                error = self.failure(
                    "def read(job):\n"
                    f"    try: job.{call}\n"
                    "    except BaseException: pass\n"
                    "    return []\n",
                    connector=["shop", "pages"],
                )
                self.assertEqual(error.code, code)


if __name__ == "__main__":
    unittest.main()
