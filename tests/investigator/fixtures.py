from pathlib import Path
from typing import Any
from unittest.mock import Mock

from investigator.runtime.sessions import InvestigationSession
from tool_boundary.executor import Executor
from tool_boundary.models import PolicyDenied

from .test_executor import CONFIG, NOW, RUN_ID


class EvidenceFixture:
    def __init__(self) -> None:
        self.backend = Mock()
        self.backend.authenticate.return_value = {}
        self.backend.execute.return_value = (
            {"ContentRange": "bytes 0-1/2"},
            b"{}",
        )

        self.audit = Mock()
        self.executor = Executor(
            CONFIG, self.backend, self.audit, clock=lambda: NOW
        )

        self.operations = []

    def control(
        self, path: str | Path, request: dict[str, Any]
    ) -> dict[str, Any]:
        operation = request["operation"]
        self.operations.append(operation)

        try:
            if operation == "open":
                response = self.executor.register(request["context"], 1000)
            elif operation == "check":
                response = self.executor.status(request["context_id"], 1000)
            elif operation == "close":
                response = self.executor.revoke(request["context_id"], 1000)
            elif operation == "evidence":
                response = self.executor.evidence(
                    request["context_id"], request["citations"], 1000
                )
            else:
                raise AssertionError(operation)

            return {"ok": True, **response}
        except PolicyDenied as error:
            return {"ok": False, "error": error.code}

    def session(
        self, specification: dict[str, Any] | None = None, **kwargs: Any
    ) -> InvestigationSession:
        specification = specification or {
            "run_id": RUN_ID,
            "attempt_ids": ["attempt-1"],
            "incident_time_ms": NOW,
        }

        return InvestigationSession(
            specification, request=self.control, **kwargs
        )

    def read(
        self,
        session: InvestigationSession,
        tool: str = "read_run_object",
        **arguments: Any,
    ) -> dict[str, Any]:
        return self.executor.execute(
            {
                "context_id": session.token,
                "request": {
                    "tool": tool,
                    "arguments": {
                        "run_id": RUN_ID,
                        "kind": "input",
                        **arguments,
                    },
                },
            }
        )
