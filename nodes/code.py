import json
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from engine.records import Record
from observations.configuration import InvalidConfiguration

from .base import Node, Span, row_record
from .connections import Code
from .errors import NodeError, TooMuch
from .settings import Setting, anything_named, text, texts

HARNESS = Path(__file__).with_name("code_process.py")
MAX_OUTPUT_BYTES = 64 * 1024 * 1024


class PythonCode(Node):
    """Whatever a Python file can find.

    The file runs in its own process, with limits and without this process's
    environment. That contains mistakes. It does not contain bad intent: the
    code can use the network and read files that this user can read.
    """

    name = "python"
    purpose = (
        "Run a Python file for anything the other nodes can't do. It defines "
        "read(start_ms, end_ms, options) and yields dictionaries, each with a "
        "time. start_ms is included and end_ms is not."
    )
    connection_type = Code
    settings = (
        Setting(
            "file", "The file to run, without .py.", text, "partner_orders"
        ),
        Setting(
            "options",
            "Named values that are passed to read.",
            anything_named,
            {"region": "east"},
            {},
        ),
        Setting("time", "The field that says when.", text, "created", "time"),
        Setting(
            "id",
            "Fields that tell records apart. Leave out to use all of them.",
            texts,
            ["order_id"],
            (),
        ),
    )
    every = "1m"

    def prepare(self) -> None:
        assert isinstance(self.connection, Code)
        files = self.connection.files()

        if self.setting["file"] not in files:
            raise InvalidConfiguration(
                f"file is one of {', '.join(files) or 'none'}"
            )

        self.path = files[self.setting["file"]]

    def read(self, span: Span) -> Iterator[Record]:
        for row in self.run(span):
            yield row_record(row, self.setting["id"], self.setting["time"])

    def run(self, span: Span) -> Iterator[dict[str, Any]]:
        request = {
            "file": str(self.path.absolute()),
            "start_ms": span.start_ms,
            "end_ms": span.end_ms,
            "options": self.setting["options"],
            "seconds": int(span.deadline.remaining()) + 1,
        }

        # A file holds the output, so a full pipe can never block either side.
        with tempfile.TemporaryFile() as output:
            try:
                finished = subprocess.run(
                    [sys.executable, "-I", str(HARNESS)],
                    input=json.dumps(request).encode(),
                    stdout=output,
                    stderr=subprocess.DEVNULL,
                    env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"},
                    cwd="/",
                    timeout=span.deadline.remaining(),
                    check=False,
                )
            except subprocess.TimeoutExpired:
                raise TooMuch("code_too_slow") from None

            if output.tell() > MAX_OUTPUT_BYTES:
                raise TooMuch("response_too_large")

            output.seek(0)
            done = False

            for line in output:
                kind, value = parse_line(line)

                if kind == "record":
                    yield value
                elif kind == "error":
                    raise NodeError("code_failed", value)
                else:
                    done = True

        if finished.returncode or not done:
            raise NodeError("code_stopped", "It ran out of time or memory")


def parse_line(line: bytes) -> tuple[str, Any]:
    try:
        kind, value = json.loads(line)
    except ValueError:
        raise NodeError("code_stopped", "Its output was cut short") from None

    return kind, value
