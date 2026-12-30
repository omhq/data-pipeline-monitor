import sqlite3
from typing import TYPE_CHECKING, Any

from tool_boundary.wire import ExecutionError

from .policy import HealthPolicy
from .reader import SessionReader

if TYPE_CHECKING:
    from pathlib import Path

    from legacy_monitor.pipeline_health.evaluator import DeliveryChecks
    from legacy_monitor.pipeline_health.history import History
    from tool_boundary.contracts import ReadBackend
    from tool_boundary.executor import Session
    from tool_boundary.models import ApprovedAction
    from tool_boundary.process import Deadline


def execute(
    checks: DeliveryChecks,
    history: History,
    store: Path | None,
    session: Session,
    action: ApprovedAction,
    backend: ReadBackend,
    deadline: Deadline,
    now: int,
) -> dict[str, Any]:
    """Answer a tool call without changing any monitoring state."""
    policy = session.policy

    if not isinstance(policy, HealthPolicy):
        raise ExecutionError("pipeline_scope_required")

    deadline.remaining()

    if action.operation == "DescribePipelineExpectations":
        selected = policy.selected
        requested = action.parameters.get("Pipeline")
        pipelines = [
            pipeline
            for pipeline in checks.pipelines.values()
            if (selected is None or pipeline.name == selected[0])
            and (requested is None or pipeline.name == requested)
        ]
        source_names = {
            source.name
            for pipeline in pipelines
            for source in (
                *(item.source for item in pipeline.expectations),
                *pipeline.investigation_sources,
            )
        }
        descriptions: dict[str, Any] = {
            "pipelines": [
                pipeline.describe(
                    include_instructions=(
                        selected is not None or requested is not None
                    )
                )
                for pipeline in pipelines
            ],
            "sources": {
                name: {
                    **checks.sources[name].describe(),
                    "approved_resource": dict(
                        checks.resources[checks.sources[name].resource]
                    ),
                }
                for name in sorted(source_names)
            },
        }

        if selected is not None:
            pipeline, expectation, occurrence = policy.delivery(
                {
                    "pipeline_id": selected[0],
                    "expectation_id": selected[1],
                    "occurrence": selected[2],
                }
            )
            descriptions["targets"] = [
                target.describe()
                for target in checks.targets(pipeline, expectation, occurrence)
            ]

        return descriptions

    pipeline = checks.pipelines[str(action.parameters["Pipeline"])]
    expectation = pipeline.expectation(action.parameters["Expectation"])
    occurrence = pipeline.occurrence(action.parameters["Occurrence"])

    if action.operation == "GetPipelineCheckHistory":
        return read_history(
            history, checks.identifier(pipeline, expectation, occurrence)
        )
    if action.operation != "CheckPipelineExpectations":
        raise ExecutionError("invalid_execution_plan")

    return checks.check(
        pipeline,
        expectation,
        occurrence,
        SessionReader(store, session, action, backend, deadline),
        now,
    )


def read_history(history: History, check_id: str) -> dict[str, Any]:
    try:
        return history.read(check_id)
    except OSError, sqlite3.Error, ValueError:
        raise ExecutionError("check_history_unavailable") from None


def references(data: dict[str, Any]) -> list[dict[str, str]]:
    if "observation_id" in data:
        identifiers = [data["observation_id"]]
    else:
        identifiers = [
            item["observation_id"] for item in data.get("observations", [])
        ]

    return [
        {
            "reference": "pipeline-health:" + identifier,
            "observation": "pipeline_check",
        }
        for identifier in identifiers
    ]
