import json
import os
import signal
import subprocess
import sys
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from pathlib import Path
from threading import Event, Timer
from typing import IO, Any

from connectors.approved import Approved
from connectors.base import Connector
from connectors.errors import ReadError, TooMuch
from engine.records import Record
from observations.configuration import InvalidConfiguration
from observations.settings import Setting, anything_named, text

from .base import Reader, Span, id_setting, row_records, time_setting

HARNESS = Path(__file__).with_name("code_process.py")
MAX_OUTPUT_BYTES = 64 * 1024 * 1024


class PythonCode(Reader):
    """Whatever a Python file can find.

    The file runs in its own process, with limits and without this process's
    environment. That contains mistakes. It does not contain bad intent: the
    code can use the network and read files that this user can read. So only
    files that a person approved are run.
    """

    name = "python"
    purpose = (
        "Run a Python file for anything the other readers can't do. It "
        "defines read(start_ms, end_ms, options) and yields dictionaries, "
        "each with a time. start_ms is included and end_ms is not. If the "
        "node names a connector, read gets it as a fourth argument, with "
        "connector.sql(query, values) for a database, or "
        "connector.command(text) for a command line."
    )
    connector_type = Connector
    connector_optional = True
    main = Setting(
        "python", "The approved file to run, without .py.", text, "partners"
    )
    settings = (
        Setting(
            "options",
            "Named values that are passed to read.",
            anything_named,
            {"region": "east"},
            {},
        ),
        time_setting("created"),
        id_setting("order_id"),
    )
    every = "1m"

    def prepare(self, approved: Approved) -> None:
        files = approved.files()

        if self.setting["python"] not in files:
            raise InvalidConfiguration(
                f"python is one of the approved files: "
                f"{', '.join(files) or 'none'}"
            )

        self.path = files[self.setting["python"]]

    def read(self, span: Span) -> Iterator[Record]:
        yield from row_records(self.run(span), self.setting, span)

    def run(self, span: Span) -> Iterator[dict[str, Any]]:
        request = {
            "file": str(self.path.absolute()),
            "start_ms": span.start_ms,
            "end_ms": span.end_ms,
            "options": self.setting["options"],
            "seconds": int(span.deadline.remaining()) + 1,
            "connector": self.connector is not None,
        }

        with started(span.deadline.remaining()) as (process, too_slow):
            assert process.stdin is not None and process.stdout is not None
            send(process.stdin, request)

            for kind, value in messages(process.stdout):
                if kind == "record":
                    yield value
                elif kind == "ask":
                    send(process.stdin, self.answer(value, span))
                elif kind == "error":
                    raise ReadError("code_failed", value)
                else:
                    return

            if too_slow.is_set():
                raise TooMuch("code_too_slow")

        raise ReadError("code_stopped", "It ran out of time or memory")

    def answer(self, question: list[Any], span: Span) -> Any:
        """Ask the connector, which checks what is allowed.

        A failure ends the whole read. The code can't hide it, so nothing is
        taken for complete when it is not.
        """
        assert self.connector is not None
        method, arguments = question
        return self.connector.ask(method, arguments, span.deadline)


@contextmanager
def started(
    seconds: float,
) -> Generator[tuple[subprocess.Popen[bytes], Event]]:
    """Run the harness, and stop it with everything it started."""
    too_slow = Event()

    with subprocess.Popen(
        [sys.executable, "-I", str(HARNESS)],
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


def messages(pipe: IO[bytes]) -> Iterator[tuple[str, Any]]:
    left = MAX_OUTPUT_BYTES

    while line := pipe.readline(left + 1):
        left -= len(line)

        if left < 0:
            raise TooMuch("response_too_large")

        try:
            kind, value = json.loads(line)
        except ValueError:
            # It was stopped in the middle of a line.
            return

        yield kind, value
