from dataclasses import dataclass
from typing import Any

from legacy_monitor.log_rules import definition as log_rules
from legacy_monitor.pipeline_health import definition as pipeline_health
from observations.configuration import (
    InvalidConfiguration,
    fields,
    name,
    within,
)
from observations.subscriptions import parse as parse_consumer

MAX_LOGS = 16
MAX_PIPELINES = 8
READ_SETTINGS = {
    "poll_interval": "2m",
    "initial_lookback": "24h",
    "overlap": "5m",
}
DELIVERY_SETTINGS = {"schedule", "identity", "grace_period", "expect"}
DELIVERY_OPTIONS = {"related_files"}


@dataclass(frozen=True)
class Compiled:
    """The separate inputs that each monitoring job reads."""

    catalog: dict[str, Any]
    log_rules: dict[str, Any]
    pipeline_health: dict[str, Any]


def used_logs(items: object) -> set[str]:
    if type(items) is not dict:
        return set()

    return {
        name(item["log"])
        for item in items.values()
        if type(item) is dict and "log" in item
    }


def consumer(
    identifier: str,
    logs: dict[str, dict[str, Any]],
    pipelines: dict[str, dict[str, Any]],
    section: str,
    *,
    enabled: bool,
) -> dict[str, Any]:
    subscriptions = {}

    for pipeline_id, pipeline in pipelines.items():
        for log in sorted(used_logs(pipeline[section])):
            if log not in logs:
                raise InvalidConfiguration(
                    f"{pipeline_id}: log {log} is not defined under logs"
                )

            subscriptions[log] = {
                key: logs[log].get(key, default)
                for key, default in READ_SETTINGS.items()
            }

    return {
        "id": identifier,
        "enabled": enabled,
        "subscriptions": subscriptions,
    }


def assemble(
    logs: dict[str, dict[str, Any]], pipelines: dict[str, dict[str, Any]]
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Give each monitoring job its own part of every pipeline."""
    rules = {}
    deliveries = {}

    for identifier, pipeline in pipelines.items():
        context = {
            key: pipeline[key] for key in ("investigation",) if key in pipeline
        }

        if "problems" in pipeline:
            rules[identifier] = {"problems": pipeline["problems"], **context}

        delivery = {
            key: value
            for key, value in pipeline.items()
            if key in DELIVERY_SETTINGS | DELIVERY_OPTIONS
        }

        if delivery:
            with within(identifier):
                fields(delivery, DELIVERY_SETTINGS, DELIVERY_OPTIONS)

            deliveries[identifier] = {**delivery, **context}

        if "problems" not in pipeline and not delivery:
            raise InvalidConfiguration(
                f"{identifier}: add expect, problems, or both"
            )

    log_definition = {
        "version": log_rules.VERSION,
        "consumer": consumer(
            "log_rules", logs, rules, "problems", enabled=bool(rules)
        ),
        "pipelines": rules,
    }
    health_definition = {
        "version": pipeline_health.VERSION,
        "consumer": consumer(
            "pipeline_health", logs, deliveries, "expect", enabled=True
        ),
        "pipelines": deliveries,
    }
    log_rules.validate(log_definition)
    pipeline_health.parse(health_definition)
    return log_definition, health_definition


def compile_definition(value: object) -> Compiled:
    """Split one description of healthy pipelines into each job's input."""
    definition = fields(value, {"version", "pipelines"}, {"logs"})

    if type(definition["version"]) is not int or definition["version"] != 1:
        raise InvalidConfiguration("pipelines.yaml requires version 1")

    logs = definition.get("logs", {})
    pipelines = definition["pipelines"]

    if type(logs) is not dict or len(logs) > MAX_LOGS:
        raise InvalidConfiguration("Define at most sixteen named logs")
    if type(pipelines) is not dict or len(pipelines) > MAX_PIPELINES:
        raise InvalidConfiguration("Define at most eight pipelines")

    sources = {}

    for identifier, log in logs.items():
        name(identifier)

        with within(identifier):
            if type(log) is not dict:
                raise InvalidConfiguration("A log needs a connector")

            # Check the settings even when no pipeline uses this log yet.
            parse_consumer(
                {
                    "id": identifier,
                    "enabled": False,
                    "subscriptions": {
                        identifier: {
                            key: log.get(key, default)
                            for key, default in READ_SETTINGS.items()
                        }
                    },
                }
            )

        sources[identifier] = {
            key: setting
            for key, setting in log.items()
            if key not in READ_SETTINGS
        }

    for identifier, pipeline in pipelines.items():
        name(identifier)

        with within(identifier):
            fields(
                pipeline,
                set(),
                DELIVERY_SETTINGS
                | DELIVERY_OPTIONS
                | {"enabled", "problems", "investigation"},
            )

            if type(pipeline.get("enabled", True)) is not bool:
                raise InvalidConfiguration("enabled must be true or false")

    # A disabled pipeline must stay valid so it can be enabled again.
    assemble(logs, pipelines)
    rules, health = assemble(
        logs,
        {
            identifier: pipeline
            for identifier, pipeline in pipelines.items()
            if pipeline.get("enabled", True)
        },
    )

    return Compiled({"version": 2, "sources": sources}, rules, health)
