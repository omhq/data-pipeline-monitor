import json
import shlex
from abc import abstractmethod
from collections.abc import Mapping
from typing import Any

from collector.execution import Deadline
from observations.configuration import InvalidConfiguration

from .base import Connector
from .errors import ReadError


def split_command(text: str) -> tuple[list[str], list[str]]:
    """Split a command into its words, and its options as --name=value.

    With every value tied to an option, no part of it can be taken for the
    name of a file to write.
    """
    try:
        parts = shlex.split(text)
    except ValueError:
        raise InvalidConfiguration("Close every quote in command") from None

    first = next(
        (at for at, part in enumerate(parts) if part.startswith("--")),
        len(parts),
    )
    options: list[tuple[str, list[str]]] = []

    for part in parts[first:]:
        if part.startswith("--"):
            option, equals, value = part.partition("=")
            options.append((option, [value] if equals else []))
        else:
            options[-1][1].append(part)

    return parts[:first], [
        written(option, values) for option, values in options
    ]


def written(option: str, values: list[str]) -> str:
    if not values:
        return option
    if len(values) == 1:
        return f"{option}={values[0]}"
    if any("=" in value for value in values):
        raise InvalidConfiguration(
            f"Write the values of {option} as one JSON list in quotes"
        )

    return f"{option}={json.dumps(values)}"


class CommandLine(Connector):
    """Anything with a command line that answers in JSON."""

    methods = ("command",)

    @abstractmethod
    def check_command(self, text: str) -> None:
        """Refuse a command that a person has not approved."""

    @abstractmethod
    def command(self, text: str, deadline: Deadline) -> Mapping[str, Any]:
        """Run an approved command and return its whole answer."""

    def ask(
        self, method: str, arguments: list[Any], deadline: Deadline
    ) -> Any:
        if method != "command":
            return super().ask(method, arguments, deadline)

        [text] = arguments

        try:
            return self.command(text, deadline)
        except InvalidConfiguration as error:
            raise ReadError("refused", str(error)) from None
