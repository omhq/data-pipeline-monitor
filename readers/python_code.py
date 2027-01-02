import ast
import json
import os
import signal
import subprocess
import sys
import warnings
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from pathlib import Path
from threading import Event, Timer
from typing import IO, Any

from connectors.approved import Approved
from connectors.base import Connector
from connectors.errors import ReadError, TooMuch
from connectors.registry import CONNECTORS
from engine.records import Record
from observations.configuration import InvalidConfiguration
from observations.settings import Setting, anything_named, text

from .base import Reader, Span, id_setting, row_records, time_setting

BOX = Path(__file__).with_name("closed_box.py")
MAX_OUTPUT_BYTES = 64 * 1024 * 1024
MAX_MESSAGE_BYTES = 1024 * 1024
MAX_QUESTIONS = 200
EXAMPLE = """\
import json

def read(job):
    page = job.web("https://example.com/items.json")
    for item in json.loads(page):
        yield {"time": item["updated"], "item_id": item["id"]}
"""


class PythonCode(Reader):
    """Whatever Python code can find out, from inside a closed box.

    The code may come from an AI, so nothing it does is trusted. It runs in
    its own process, which can't open files, use the network, or start or stop
    programs. All it can do is ask this reader, which checks every question.
    """

    name = "python"
    purpose = (
        "Run Python for anything the other readers can't do. Define "
        "read(job) and yield dictionaries, each with a time. job.start_ms is "
        "included and job.end_ms is not. job.options holds the options. "
        "It can only read through the connectors that the node names, as one "
        "name or a list: job.web(url) returns the text of a page, "
        "job.sql(query, values) asks a database, and job.command(text) runs "
        "a command line. The code can't open files or use the network in any "
        "other way, and only common standard modules can be imported."
    )
    connector_type = Connector
    connector_optional = True
    several_connectors = True
    main = Setting("python", "The code.", text, EXAMPLE)
    settings = (
        Setting(
            "options",
            "Named values for the code, as job.options.",
            anything_named,
            {"region": "east"},
            {},
        ),
        time_setting("created"),
        id_setting("order_id"),
    )
    every = "1m"

    def prepare(self, approved: Approved) -> None:
        if not approved.python:
            raise InvalidConfiguration(
                "Python is not allowed. A person can add python: true to "
                "settings.yaml"
            )

        self.answers = by_method(self.connectors)
        check_code(self.setting["python"])

    def read(self, span: Span) -> Iterator[Record]:
        yield from row_records(self.run(span), self.setting, span)

    def run(self, span: Span) -> Iterator[dict[str, Any]]:
        request = {
            "code": self.setting["python"],
            "start_ms": span.start_ms,
            "end_ms": span.end_ms,
            "options": self.setting["options"],
            # Later than the timer, which is what says that it was too slow.
            "seconds": int(span.deadline.remaining()) + 3,
        }
        questions = 0

        with started(span.deadline.remaining()) as (process, too_slow):
            assert process.stdin is not None and process.stdout is not None
            send(process.stdin, request)

            for kind, value in messages(process.stdout):
                if kind == "record" and type(value) is dict:
                    yield value
                elif kind == "ask":
                    questions += 1

                    if questions > MAX_QUESTIONS:
                        raise TooMuch("too_many_questions")

                    send(process.stdin, self.answer(value, span))
                elif kind == "error":
                    raise ReadError("code_failed", str(value)[:800])
                elif kind == "unsafe":
                    raise ReadError("closed_box_unavailable", str(value)[:800])
                elif kind == "done":
                    return
                else:
                    raise ReadError("code_stopped", "It sent something else")

            if too_slow.is_set():
                raise TooMuch("code_too_slow")

        raise ReadError("code_stopped", "It ran out of time or memory")

    def answer(self, question: object, span: Span) -> Any:
        """Answer one question, if that is allowed.

        A failure ends the whole read. The code can't hide it, so nothing is
        taken for complete when it is not.
        """
        match question:
            case (
                ["web", [_]] | ["sql", [str(), list()]] | ["command", [str()]]
            ):
                method, arguments = question
            case _:
                raise ReadError("refused", "The code asked something else")

        if method not in self.answers:
            kinds = [
                kind
                for kind, connector in CONNECTORS.items()
                if method in connector.methods
            ]
            raise ReadError(
                "refused",
                f"job.{method} needs a connector of kind {' or '.join(kinds)}",
            )

        return self.answers[method].ask(method, arguments, span.deadline)


def by_method(connectors: tuple[Connector, ...]) -> dict[str, Connector]:
    """Say which connector answers what. Two for the same is unclear."""
    found: dict[str, Connector] = {}

    for connector in connectors:
        for method in connector.methods:
            if method in found:
                raise InvalidConfiguration(
                    f"connector: Name only one that answers job.{method}"
                )

            found[method] = connector

    return found


def check_code(code: str) -> None:
    """Find mistakes without running anything."""
    try:
        # A warning would quote the code in the monitor's own messages.
        with warnings.catch_warnings(action="ignore"):
            tree = ast.parse(code)
    except SyntaxError as error:
        raise InvalidConfiguration(
            f"python: {error.msg} on line {error.lineno}"
        ) from None
    except ValueError, RecursionError, MemoryError:
        raise InvalidConfiguration("python: This can't be read") from None

    if not any(
        isinstance(item, ast.FunctionDef) and item.name == "read"
        for item in tree.body
    ):
        raise InvalidConfiguration("python: Define a function read(job)")


@contextmanager
def started(
    seconds: float,
) -> Generator[tuple[subprocess.Popen[bytes], Event]]:
    """Start the closed box, and stop it in time."""
    too_slow = Event()

    with subprocess.Popen(
        [sys.executable, "-I", "-S", str(BOX)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"},
        cwd="/",
        start_new_session=True,
    ) as process:

        def stop() -> None:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

        def stop_slow() -> None:
            too_slow.set()
            stop()

        timer = Timer(seconds, stop_slow)
        timer.start()

        try:
            yield process, too_slow
        finally:
            timer.cancel()
            stop()


def send(pipe: IO[bytes], value: object) -> None:
    try:
        pipe.write(json.dumps(value, default=str).encode() + b"\n")
        pipe.flush()
    except BrokenPipeError:
        # Reading on will say why it stopped.
        pass


def messages(pipe: IO[bytes]) -> Iterator[tuple[object, Any]]:
    """Read what the box says, without believing that it is well formed."""
    left = MAX_OUTPUT_BYTES

    while line := pipe.readline(MAX_MESSAGE_BYTES + 1):
        left -= len(line)

        if len(line) > MAX_MESSAGE_BYTES or left < 0:
            raise TooMuch("response_too_large")
        if not line.endswith(b"\n"):
            # It was stopped in the middle of a line.
            return

        try:
            kind, value = json.loads(line)
        except ValueError, TypeError, RecursionError:
            raise ReadError("code_stopped", "It sent something else") from None

        yield kind, value
