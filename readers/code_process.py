import json
import os
import resource
import runpy
import traceback
from collections.abc import Sequence
from typing import Any

MEMORY_BYTES = 512 * 1024 * 1024
FILE_BYTES = 64 * 1024 * 1024


def limit(kind: int, amount: int) -> None:
    resource.setrlimit(kind, (amount, amount))


class Connector:
    """The connector that the node names. The login stays outside."""

    def __init__(self, exchange: Exchange) -> None:
        self.exchange = exchange

    def sql(self, query: str, values: Sequence[object] = ()) -> Any:
        """Return the rows of a query as dictionaries."""
        return self.exchange.ask("sql", [query, list(values)])

    def command(self, text: str) -> Any:
        """Return the answer of an approved command."""
        return self.exchange.ask("command", [text])


class Exchange:
    """Messages to and from the reader that started this process."""

    def __init__(self) -> None:
        # Anything the file reads or prints must not mix with them.
        self.incoming = os.fdopen(os.dup(0))
        self.outgoing = os.fdopen(os.dup(1), "w")
        nothing = os.open(os.devnull, os.O_RDONLY)
        os.dup2(nothing, 0)
        os.dup2(2, 1)

    def receive(self) -> Any:
        return json.loads(self.incoming.readline())

    def send(self, kind: str, value: object) -> None:
        self.outgoing.write(json.dumps([kind, value]) + "\n")

    def ask(self, method: str, arguments: list[object]) -> Any:
        self.send("ask", [method, arguments])
        self.outgoing.flush()
        return self.receive()


def main() -> None:
    """Run one file and send its records. Started by the python reader."""
    exchange = Exchange()
    request = exchange.receive()
    limit(resource.RLIMIT_CPU, request["seconds"])
    limit(resource.RLIMIT_FSIZE, FILE_BYTES)
    limit(resource.RLIMIT_AS, MEMORY_BYTES)
    arguments = [request["start_ms"], request["end_ms"], request["options"]]

    if request["connector"]:
        arguments.append(Connector(exchange))

    try:
        read = runpy.run_path(request["file"])["read"]

        for record in read(*arguments):
            if type(record) is not dict:
                raise TypeError("read must yield dictionaries")

            exchange.send("record", record)

        exchange.send("done", None)
    except Exception as error:
        exchange.send("error", explain(error, request["file"]))

    exchange.outgoing.flush()


def explain(error: Exception, file: str) -> str:
    lines = [
        frame.lineno
        for frame in traceback.extract_tb(error.__traceback__)
        if frame.filename == file
    ]
    place = f" on line {lines[-1]}" if lines else ""
    return f"{type(error).__name__}{place}: {str(error)[:300]}"


if __name__ == "__main__":
    main()
