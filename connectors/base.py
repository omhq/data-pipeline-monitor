from abc import ABC, abstractmethod
from collections.abc import Mapping
from typing import Any, ClassVar

from collector.execution import Deadline
from observations.settings import Setting

from .errors import ReadError


class Connector(ABC):
    """Where something is, and the access that a person approved for it.

    Definitions only name a connector. They can't change one, see a secret,
    or reach anything that it does not list. This keeps an AI that writes
    definitions inside the access that it was given.

    To add one for a new system, subclass this, or ``Database`` or
    ``CommandLine`` so that the readers for those work on it right away.
    """

    kind: ClassVar[str]
    settings: ClassVar[tuple[Setting, ...]]
    # What Python code can ask, such as ``sql`` for ``job.sql``.
    methods: ClassVar[tuple[str, ...]] = ()

    def __init__(self, settings: Mapping[str, Any]) -> None:
        self.setting = settings

    @abstractmethod
    def allows(self) -> dict[str, Any]:
        """Say what can be reached, leaving out anything secret."""

    def ask(
        self, method: str, arguments: list[Any], deadline: Deadline
    ) -> Any:
        """Answer one question from Python code, which never sees the login."""
        raise ReadError(
            "unsupported_call", f"A {self.kind} connector has no {method}"
        )
