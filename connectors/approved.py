from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from observations.configuration import InvalidConfiguration, name, within
from observations.settings import anything_named, read_settings, text

from .base import Connector
from .registry import CONNECTORS


@dataclass
class Approved:
    """Everything that a person has approved for definitions to use."""

    connectors: Mapping[str, Connector]
    # The folder with Python files that may be run.
    code: Path | None = None

    @classmethod
    def parse(cls, connectors: object, code: object = None) -> Approved:
        found = {}

        for identifier, value in anything_named(connectors).items():
            with within(f"connectors.{name(identifier)}"):
                found[identifier] = make_connector(value)

        with within("code"):
            return cls(found, None if code is None else Path(text(code)))

    def files(self) -> dict[str, Path]:
        """Find the Python files that may be run, by name."""
        if self.code is None:
            return {}

        return {path.stem: path for path in sorted(self.code.glob("*.py"))}

    def connector[T: Connector](
        self, identifier: object, wanted: type[T]
    ) -> T:
        found = (
            self.connectors.get(identifier)
            if type(identifier) is str
            else None
        )

        if not isinstance(found, wanted):
            fitting = [
                key
                for key, item in self.connectors.items()
                if isinstance(item, wanted)
            ]
            kinds = " or ".join(kinds_of(wanted))
            raise InvalidConfiguration(
                f"connector must name one of kind {kinds}. "
                f"Available: {', '.join(fitting) or 'none'}"
            )

        return found

    def describe(self) -> dict[str, Any]:
        return {
            "connectors": {
                key: {"kind": item.kind, **item.allows()}
                for key, item in self.connectors.items()
            },
            "code": list(self.files()),
        }


def kinds_of(wanted: type[Connector]) -> list[str]:
    """List the kinds of connector that fit."""
    return [
        kind
        for kind, connector in CONNECTORS.items()
        if issubclass(connector, wanted)
    ]


def make_connector(value: object) -> Connector:
    own = dict(anything_named(value))
    kind = own.pop("kind", None)

    if type(kind) is not str or kind not in CONNECTORS:
        raise InvalidConfiguration(f"kind is one of {', '.join(CONNECTORS)}")

    connector = CONNECTORS[kind]
    return connector(read_settings(connector.settings, own))
