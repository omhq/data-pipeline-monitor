from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from observations.configuration import InvalidConfiguration
from observations.settings import anything_named, read_settings

from .base import Connector
from .registry import CONNECTORS


@dataclass
class Approved:
    """Everything that a person has approved for definitions to use."""

    connectors: Mapping[str, Connector]
    # Whether definitions may hold Python.
    python: bool = False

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
            "python_allowed": self.python,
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
