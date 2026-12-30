import sqlite3
from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol

from observations.query import event_presence

type Status = Literal["pending", "pass", "warn", "fail", "unknown"]


class EvidenceUnavailable(RuntimeError):
    """A failed read, which can never prove that something is absent."""


@dataclass(frozen=True)
class Target:
    adapter: str
    resource: str
    scope: str
    location: Mapping[str, str]

    def describe(self) -> dict[str, object]:
        return {
            "adapter": self.adapter,
            "resource": self.resource,
            "scope": self.scope,
            **self.location,
        }


@dataclass(frozen=True)
class Observation:
    facts: Mapping[str, bool | int | str | None]
    coverage: Literal["complete", "partial", "unavailable"]
    reason: str
    limitation: str


class EvidenceReader(ABC):
    """Reads one resolved target. Implementations own credentials and scope."""

    def __init__(self, store: Path | None) -> None:
        self.store = store

    @abstractmethod
    def list_objects(self, bucket: str, prefix: str) -> dict[str, Any]:
        """Return one ListObjectsV2 page or raise EvidenceUnavailable."""

    def read_object(self, bucket: str, key: str, max_bytes: int) -> bytes:
        """Return a whole object or raise EvidenceUnavailable."""
        raise EvidenceUnavailable("object_contents_not_supported")

    def find_event(
        self, target: Target, start: int, end: int, settle_seconds: int
    ) -> dict[str, Any]:
        if self.store is None:
            raise EvidenceUnavailable("collected_evidence_unavailable")

        location = target.location

        try:
            return event_presence(
                self.store,
                location["source_key"],
                start,
                end,
                location["correlation_field"],
                location["correlation_value"],
                location["event_field"],
                location["event_value"],
                settle_seconds,
            )
        except OSError, sqlite3.Error, ValueError:
            raise EvidenceUnavailable(
                "collected_evidence_unavailable"
            ) from None


class EvidenceAdapter(Protocol):
    name: str

    def source_options(self, value: object) -> Mapping[str, object]: ...

    def resource_profile(
        self,
        value: object,
        config: dict[str, Any],
    ) -> Mapping[str, object]: ...

    def resolve(
        self,
        resource: str,
        profile: Mapping[str, object],
        options: Mapping[str, object],
        delivery_id: str,
        account: str,
    ) -> Target: ...

    def observe(
        self,
        target: Target,
        reader: EvidenceReader,
        *,
        start: int,
        end: int,
        now: int,
    ) -> Observation: ...
