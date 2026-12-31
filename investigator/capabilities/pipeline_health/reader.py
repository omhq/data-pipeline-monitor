import time
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from legacy_monitor.pipeline_health.evidence import (
    EvidenceReader,
    EvidenceUnavailable,
    Target,
)
from tool_boundary.models import ApprovedAction
from tool_boundary.wire import ExecutionError

if TYPE_CHECKING:
    from tool_boundary.contracts import ReadBackend
    from tool_boundary.executor import Session
    from tool_boundary.process import Deadline

CREDENTIAL_SECONDS = 840


class SessionReader(EvidenceReader):
    """Reads check evidence within one authorized Hermes session."""

    def __init__(
        self,
        store: Path | None,
        session: Session,
        action: ApprovedAction,
        backend: ReadBackend,
        deadline: Deadline,
    ) -> None:
        super().__init__(store)
        self.session = session
        self.action = action
        self.backend = backend
        self.deadline = deadline

    def list_objects(self, bucket: str, prefix: str) -> dict[str, Any]:
        session = self.session
        listing = replace(
            self.action,
            service="s3",
            operation="ListObjectsV2",
            parameters={"Bucket": bucket, "Prefix": prefix, "MaxKeys": 20},
            key_prefix=prefix,
            exact_key=None,
        )

        try:
            if (
                not session.environment
                or time.monotonic() >= session.credentials_until
            ):
                session.environment = self.backend.authenticate(self.deadline)
                session.credentials_until = (
                    time.monotonic() + CREDENTIAL_SECONDS
                )

            response, _ = self.backend.execute(
                listing, session.environment, self.deadline
            )
            self.deadline.remaining()
        except ExecutionError as error:
            raise EvidenceUnavailable(error.code) from None

        if type(response) is not dict:
            raise EvidenceUnavailable("invalid_aws_response")

        return response

    def find_event(
        self, target: Target, start: int, end: int, settle_seconds: int
    ) -> dict[str, Any]:
        result = super().find_event(target, start, end, settle_seconds)
        self.deadline.remaining()
        return result
