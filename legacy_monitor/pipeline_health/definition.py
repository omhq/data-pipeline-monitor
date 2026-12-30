import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from legacy_monitor.investigation import validate_investigation
from observations.configuration import (
    InvalidConfiguration,
    duration,
    fields,
    name,
    within,
)
from observations.content import rules as content_rules
from observations.subscriptions import Consumer, manifest

from . import identity, schedules
from .adapters import ADAPTERS
from .evidence import Target

VERSION = 5


@dataclass(frozen=True)
class Source:
    name: str
    adapter: str
    resource: str
    options: Mapping[str, object]

    def target(
        self,
        resources: Mapping[str, Mapping[str, object]],
        delivery_id: str,
        account: str,
    ) -> Target:
        if (
            self.resource not in resources
            or resources[self.resource]["adapter"] != self.adapter
        ):
            raise InvalidConfiguration("Evidence resource is not approved")

        return ADAPTERS[self.adapter].resolve(
            self.resource,
            resources[self.resource],
            self.options,
            delivery_id,
            account,
        )

    def describe(self) -> dict[str, object]:
        return {
            "adapter": self.adapter,
            "resource": self.resource,
            **self.options,
        }


@dataclass(frozen=True)
class Expectation:
    name: str
    check: str
    source: Source
    content: content_rules.ContentRules | None = None

    def describe(self) -> dict[str, object]:
        description: dict[str, object] = {
            "id": self.name,
            "check": self.check,
            "source": self.source.name,
        }

        if self.content is not None:
            description["content"] = dict(self.content.settings)

        return description


@dataclass(frozen=True)
class Pipeline:
    name: str
    schedule: schedules.Schedule
    identity: identity.Identity
    grace_seconds: int
    expectations: tuple[Expectation, ...]
    investigation_sources: tuple[Source, ...]
    investigation: Mapping[str, str]
    revision: str

    def occurrence(self, value: object) -> schedules.Occurrence:
        return schedules.resolve(self.schedule, value)

    def deadline(self, occurrence: schedules.Occurrence) -> int:
        return occurrence.scheduled_at + self.grace_seconds

    def expectation(self, identifier: object) -> Expectation:
        for expectation in self.expectations:
            if expectation.name == identifier:
                return expectation

        raise InvalidConfiguration("Unknown pipeline expectation")

    def describe(
        self, *, include_instructions: bool = True
    ) -> dict[str, object]:
        return {
            "pipeline_id": self.name,
            "revision": self.revision,
            "schedule": self.schedule.describe(),
            "identity": self.identity.describe(),
            "grace_seconds": self.grace_seconds,
            "expectations": [item.describe() for item in self.expectations],
            "investigation_sources": [
                item.name for item in self.investigation_sources
            ],
            "investigation": {
                key: value
                for key, value in self.investigation.items()
                if include_instructions or key == "objective"
            },
        }


@dataclass(frozen=True)
class Definition:
    consumer: Consumer
    pipelines: tuple[Pipeline, ...]

    @property
    def sources(self) -> Mapping[str, Source]:
        return MappingProxyType(
            {
                source.name: source
                for pipeline in self.pipelines
                for source in (
                    *(item.source for item in pipeline.expectations),
                    *pipeline.investigation_sources,
                )
            }
        )


def file_source(identifier: str, value: object) -> Source:
    raw = fields(value, {"folder", "file"})
    return Source(
        identifier,
        "s3_object",
        name(raw["folder"]),
        ADAPTERS["s3_object"].source_options({"key_template": raw["file"]}),
    )


def log_source(identifier: str, value: object) -> Source:
    raw = fields(
        value,
        {"log", "delivery_field", "field", "equals"},
        {"settle_delay"},
    )
    return Source(
        identifier,
        "collected_events",
        name(raw["log"]),
        ADAPTERS["collected_events"].source_options(
            {
                "correlation_field": raw["delivery_field"],
                "event_field": raw["field"],
                "event_value": raw["equals"],
                "settle_delay": raw.get("settle_delay", "1m"),
            }
        ),
    )


def parse_expectation(
    pipeline_id: str, identifier: str, value: object
) -> Expectation:
    source_id = f"{pipeline_id}.{identifier}"

    if type(value) is dict and "log" in value:
        return Expectation(
            identifier, "event_observed", log_source(source_id, value)
        )

    raw = fields(value, {"folder", "file"}, {"rows", "fields", "format"})
    source = file_source(
        source_id, {"folder": raw["folder"], "file": raw["file"]}
    )
    settings = {
        key: setting
        for key, setting in raw.items()
        if key not in {"folder", "file"}
    }

    return Expectation(
        identifier,
        "object_content" if settings else "object_exists",
        source,
        content_rules.parse(settings, raw["file"]) if settings else None,
    )


def parse_pipeline(identifier: str, raw: object) -> Pipeline:
    pipeline = fields(
        raw,
        {"schedule", "identity", "grace_period", "expect"},
        {"investigation", "related_files"},
    )
    investigation = (
        validate_investigation(pipeline["investigation"])
        if "investigation" in pipeline
        else {}
    )

    with within("schedule"):
        schedule = schedules.parse(pipeline["schedule"])

    with within("identity"):
        mapping_identity = identity.parse(pipeline["identity"])

    if (
        isinstance(mapping_identity, identity.DateIdentity)
        and schedule.period_seconds < 86400
    ):
        raise InvalidConfiguration(
            "Date identity cannot distinguish subdaily deliveries"
        )

    raw_expectations = pipeline["expect"]
    raw_related = pipeline.get("related_files", {})

    if (
        type(raw_expectations) is not dict
        or not 1 <= len(raw_expectations) <= 8
    ):
        raise InvalidConfiguration("expect needs one to eight named checks")
    if type(raw_related) is not dict or len(raw_related) > 4:
        raise InvalidConfiguration("Name at most four related files")
    if raw_expectations.keys() & raw_related.keys():
        raise InvalidConfiguration(
            "Checks and related files need different names"
        )

    expectations = []

    for check_id, expectation in raw_expectations.items():
        name(check_id)

        with within(check_id):
            expectations.append(
                parse_expectation(identifier, check_id, expectation)
            )

    related = []

    for file_id, value in raw_related.items():
        name(file_id)

        with within(file_id):
            related.append(file_source(f"{identifier}.{file_id}", value))

    with within("grace_period"):
        grace_seconds = duration(pipeline["grace_period"], 1, 21600)

    revision = hashlib.sha256(
        json.dumps(pipeline, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()

    return Pipeline(
        identifier,
        schedule,
        mapping_identity,
        grace_seconds,
        tuple(expectations),
        tuple(related),
        MappingProxyType(investigation),
        revision,
    )


def parse(value: object) -> Definition:
    definition = fields(value, {"version", "consumer", "pipelines"})

    if (
        type(definition["version"]) is not int
        or definition["version"] != VERSION
    ):
        raise InvalidConfiguration(
            f"Pipeline health requires definition version {VERSION}"
        )

    consumer = manifest(definition)
    raw_pipelines = definition["pipelines"]

    if type(raw_pipelines) is not dict or len(raw_pipelines) > 8:
        raise InvalidConfiguration("Define at most eight pipelines")

    pipelines = []
    checks_per_day = 0

    for identifier, raw in raw_pipelines.items():
        name(identifier)

        with within(identifier):
            pipeline = parse_pipeline(identifier, raw)

        pipelines.append(pipeline)
        period = pipeline.schedule.period_seconds
        checks_per_day += ((86400 + period - 1) // period) * len(
            pipeline.expectations
        )

    if checks_per_day > 12000:
        raise InvalidConfiguration(
            "Expected checks exceed 12,000 deliveries per day"
        )

    return Definition(consumer, tuple(pipelines))


def approved_resources(
    config: dict[str, Any],
) -> Mapping[str, Mapping[str, object]]:
    raw = config.get("health_resources")

    if type(raw) is not dict or len(raw) > 32:
        raise InvalidConfiguration(
            "Trusted health_resources configuration is required"
        )

    resources = {}

    for identifier, profile in raw.items():
        identifier = name(identifier)
        if type(profile) is not dict:
            raise InvalidConfiguration("Invalid approved resource profile")

        adapter = name(profile.get("adapter"))

        if adapter not in ADAPTERS:
            raise InvalidConfiguration("Unknown approved resource adapter")

        resources[identifier] = ADAPTERS[adapter].resource_profile(
            profile, config
        )

    return MappingProxyType(resources)


def bind(
    definition: Definition,
    config: dict[str, Any],
) -> Mapping[str, Mapping[str, object]]:
    """Bind declared sources to host-approved resource profiles."""
    resources = approved_resources(config)

    for source in definition.sources.values():
        if not definition.consumer.enabled:
            continue

        with within(source.name):
            source.target(resources, "scope-probe", config["account_id"])

    return resources
