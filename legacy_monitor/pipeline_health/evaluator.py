import hashlib
import uuid
from collections.abc import Mapping
from typing import Any

from .adapters import ADAPTERS
from .checks import CHECKS
from .checks import content as content_check
from .definition import Definition, Expectation, Pipeline, bind
from .evidence import EvidenceReader, Observation, Target
from .presentation import describe_observation
from .schedules import Occurrence

LOOKBACK_SECONDS = 86400
MAX_CHECKS_PER_TICK = 8


def delivery_check_id(
    scope: str,
    pipeline: Pipeline,
    expectation: Expectation,
    occurrence: Occurrence,
) -> str:
    identity = (
        f"v2:{scope}:{pipeline.name}:{pipeline.revision}:"
        f"{expectation.name}:{occurrence.identifier}"
    )
    return "health-" + hashlib.sha256(identity.encode()).hexdigest()[:32]


def first_watched(pipeline: Pipeline, since: int) -> int:
    """Start with the latest delivery due before the pipeline was added.

    Older deliveries may predate the pipeline itself, so a missing one says
    nothing about its health.
    """
    earlier = pipeline.schedule.occurrences(
        since - pipeline.schedule.period_seconds, since
    )
    return max((item.scheduled_at for item in earlier), default=since)


class DeliveryChecks:
    """Configured expectations bound to approved evidence locations."""

    def __init__(self, definition: Definition, config: dict[str, Any]) -> None:
        self.consumer = definition.consumer
        self.pipelines = {
            pipeline.name: pipeline
            for pipeline in definition.pipelines
            if definition.consumer.enabled
        }
        self.sources = (
            definition.sources if definition.consumer.enabled else {}
        )
        self.account = config["account_id"]
        self.resources = bind(definition, config)
        scopes = set()

        for source in self.sources.values():
            target = source.target(self.resources, "scope-probe", self.account)
            scopes.add(target.scope)

        self.scopes = tuple(sorted(scopes))

    def target(
        self,
        pipeline: Pipeline,
        expectation: Expectation,
        occurrence: Occurrence,
    ) -> Target:
        return expectation.source.target(
            self.resources, pipeline.identity.resolve(occurrence), self.account
        )

    def targets(
        self,
        pipeline: Pipeline,
        expectation: Expectation,
        occurrence: Occurrence,
    ) -> tuple[Target, ...]:
        primary = self.target(pipeline, expectation, occurrence)
        supporting = tuple(
            source.target(
                self.resources,
                pipeline.identity.resolve(occurrence),
                self.account,
            )
            for source in pipeline.investigation_sources
            if source != expectation.source
        )
        return (primary, *supporting)

    def identifier(
        self,
        pipeline: Pipeline,
        expectation: Expectation,
        occurrence: Occurrence,
    ) -> str:
        return delivery_check_id(
            self.target(pipeline, expectation, occurrence).scope,
            pipeline,
            expectation,
            occurrence,
        )

    def due(
        self,
        states: dict[str, tuple[int, str]],
        now: int,
        watched_since: Mapping[str, int] | None = None,
    ) -> list[tuple[Pipeline, Expectation, Occurrence]]:
        candidates = []

        for pipeline in self.pipelines.values():
            start = now - LOOKBACK_SECONDS - pipeline.grace_seconds
            end = now - pipeline.grace_seconds

            if watched_since is not None:
                start = max(
                    start,
                    first_watched(pipeline, watched_since[pipeline.name]),
                )

            for occurrence in pipeline.schedule.occurrences(start, end):
                for expectation in pipeline.expectations:
                    identifier = self.identifier(
                        pipeline, expectation, occurrence
                    )
                    next_check, status = states.get(identifier, (0, "new"))

                    if status == "pass" or next_check > now:
                        continue

                    candidates.append(
                        (
                            next_check,
                            pipeline.deadline(occurrence),
                            pipeline.name,
                            expectation.name,
                            pipeline,
                            expectation,
                            occurrence,
                        )
                    )

        candidates.sort(key=lambda item: item[:4])
        return [
            (item[4], item[5], item[6])
            for item in candidates[:MAX_CHECKS_PER_TICK]
        ]

    def check(
        self,
        pipeline: Pipeline,
        expectation: Expectation,
        occurrence: Occurrence,
        reader: EvidenceReader,
        now: int,
    ) -> dict[str, Any]:
        """Evaluate current evidence without changing any saved state."""
        target = self.target(pipeline, expectation, occurrence)
        deadline = pipeline.deadline(occurrence)
        finding = None

        if now < deadline:
            observation = Observation(
                {},
                "unavailable",
                "delivery_deadline_not_reached",
                "No evidence read before the deadline.",
            )
            status, reason = "pending", observation.reason
        else:
            observation = ADAPTERS[target.adapter].observe(
                target,
                reader,
                start=occurrence.scheduled_at * 1000,
                end=deadline * 1000,
                now=now * 1000,
            )
            status, reason = CHECKS[expectation.check].evaluate(observation)

            if status == "pass" and expectation.content is not None:
                status, reason, finding = content_check.evaluate(
                    target, observation, expectation.content, reader
                )

        result: dict[str, Any] = {
            "observation_id": uuid.uuid4().hex,
            "check_id": self.identifier(pipeline, expectation, occurrence),
            "source": target.scope,
            "pipeline_id": pipeline.name,
            "expectation_id": expectation.name,
            "revision": pipeline.revision,
            "occurrence": occurrence.identifier,
            "delivery_id": pipeline.identity.resolve(occurrence),
            "scheduled_at": occurrence.scheduled_at,
            "deadline": deadline,
            "observed_at": now,
            "check": expectation.check,
            "evidence_source": expectation.source.name,
            "target": target.describe(),
            "status": status,
            "reason": reason,
            "observation": {
                "facts": dict(observation.facts),
                "coverage": observation.coverage,
            },
            "limitation": observation.limitation,
        }

        if finding is not None:
            result["content"] = finding.describe()
            result["limitation"] = content_check.LIMITATION

        return describe_observation(result)
