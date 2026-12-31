import json
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from legacy_monitor.pipeline_health.collection import with_collection
from legacy_monitor.pipeline_health.definition import parse
from legacy_monitor.pipeline_health.evaluator import DeliveryChecks
from legacy_monitor.pipeline_health.history import History
from legacy_monitor.state import CHECKS_FILENAME
from observations import store
from observations.configuration import InvalidConfiguration
from tool_boundary.catalog import ToolPackages
from tool_boundary.models import PolicyDenied, ResourceContext
from tool_boundary.providers.aws_identity import AwsIdentity
from tool_boundary.validation import fields, integer, require

from . import dispatch, scopes
from .policy import HealthPolicy

if TYPE_CHECKING:
    from tool_boundary.contracts import ReadBackend
    from tool_boundary.executor import Session
    from tool_boundary.models import ApprovedAction
    from tool_boundary.process import Deadline
    from tool_boundary.registry import ConfiguredTools
    from tool_boundary.resource_policy import ResourcePolicy
    from tool_boundary.services.base import Scope


class Extension:
    service = "pipeline_health"

    def validate_scope(self, scope: Scope) -> None:
        AwsIdentity.validate_scope(scope.context, self.config)

    def __init__(
        self,
        config: dict[str, Any],
        checks: DeliveryChecks,
        history: History,
        observation_store: Path | None = None,
    ) -> None:
        self.config = config
        self.checks = checks
        self.history = history
        self.observation_store = observation_store
        self.enabled = (
            "hermes-pipeline-health"
            in ToolPackages.from_executor_config(config).enabled
            and checks.consumer.enabled
        )

    def accepts_context(self, request: object) -> bool:
        return type(request) is dict and "pipeline_id" in request

    def context(
        self, request: object, clock: Callable[[], int]
    ) -> tuple[ResourcePolicy, ResourceContext, int]:
        request = fields(
            request,
            {
                "pipeline_id",
                "expectation_id",
                "occurrence",
                "revision",
                "source_scope",
            },
            {"ttl_seconds"},
        )
        require(self.enabled, "tool_disabled")
        name = request["pipeline_id"]
        require(
            type(name) is str and name in self.checks.pipelines,
            "pipeline_not_allowed",
        )
        pipeline = self.checks.pipelines[name]
        require(
            request["revision"] == pipeline.revision,
            "pipeline_definition_changed",
        )

        try:
            expectation = pipeline.expectation(request["expectation_id"])
            occurrence = pipeline.occurrence(request["occurrence"])
        except InvalidConfiguration:
            raise PolicyDenied("invalid_delivery") from None

        targets = self.checks.targets(pipeline, expectation, occurrence)
        require(
            request["source_scope"] == targets[0].scope, "source_scope_changed"
        )
        scheduled = occurrence.scheduled_at * 1000
        require(scheduled <= clock(), "future_delivery")
        ttl = integer(request.get("ttl_seconds", 300), 1, 300, "invalid_ttl")
        context = scopes.context(
            self.config,
            targets,
            max(1, scheduled - 300000),
            pipeline.deadline(occurrence) * 1000 + 300000,
            clock() + ttl * 1000,
        )
        policy = HealthPolicy(
            context,
            self.checks,
            clock,
            (name, expectation.name, occurrence.identifier),
            self.checks.identifier(pipeline, expectation, occurrence),
        )
        return policy, context, ttl

    def resource_policy(
        self,
        context: ResourceContext,
        clock: Callable[[], int],
        providers: ConfiguredTools,
    ) -> ResourcePolicy:
        return HealthPolicy(
            context,
            self.checks,
            clock,
            providers=providers,
        )

    def execute(
        self,
        session: Session,
        action: ApprovedAction,
        backend: ReadBackend,
        deadline: Deadline,
        now: int,
    ) -> dict[str, Any]:
        return dispatch.execute(
            self.checks,
            self.history,
            self.observation_store,
            session,
            action,
            backend,
            deadline,
            now,
        )

    def references(self, data: dict[str, Any]) -> list[dict[str, str]]:
        return dispatch.references(data)


def load(config: dict[str, Any], source: Path) -> Extension:
    definition = parse(json.loads(source.read_bytes()))
    plan = json.loads(Path(config["collection_plan"]).read_bytes())
    state = Path(config["monitor_state"])
    config = with_collection(config, definition, plan)
    return Extension(
        config,
        DeliveryChecks(definition, config),
        History(state / CHECKS_FILENAME, readonly=True),
        state / store.FILENAME,
    )
