from typing import Any

from legacy_monitor.investigation import validate_investigation
from observations.configuration import (
    InvalidConfiguration,
    fields,
    name,
    within,
)
from observations.subscriptions import manifest

VERSION = 2
SEVERITIES = {"warning": 1, "error": 2, "critical": 3}
MAX_CONDITIONS = 128
MAX_RULES = 64


def condition(
    value: object, depth: int = 0, count: list[int] | None = None
) -> None:
    count = [0] if count is None else count
    count[0] += 1

    if depth > 8 or count[0] > MAX_CONDITIONS:
        raise InvalidConfiguration("Match expression is too complex")
    if type(value) is not dict or len(value) != 1:
        raise InvalidConfiguration("Each match needs exactly one operator")

    operator, operand = next(iter(value.items()))

    if operator in {"contains", "regex"}:
        if type(operand) is not str or not 1 <= len(operand) <= 1024:
            raise InvalidConfiguration(
                "Match text must contain 1 to 1024 characters"
            )
    elif operator in {"any", "all"}:
        if type(operand) is not list or not 1 <= len(operand) <= 32:
            raise InvalidConfiguration("any/all needs 1 to 32 conditions")

        for child in operand:
            condition(child, depth + 1, count)
    else:
        raise InvalidConfiguration("Unsupported match operator")


def validate(value: object) -> dict[str, Any]:
    definition = fields(value, {"version", "consumer", "pipelines"})

    if (
        type(definition["version"]) is not int
        or definition["version"] != VERSION
    ):
        raise InvalidConfiguration(f"Log rules require version {VERSION}")

    subscribed = {item.source for item in manifest(definition).subscriptions}
    pipelines = definition["pipelines"]

    if type(pipelines) is not dict:
        raise InvalidConfiguration("Name each pipeline")

    for pipeline_id, raw in pipelines.items():
        name(pipeline_id)

        with within(pipeline_id):
            pipeline = fields(raw, {"problems"}, {"investigation"})

            if "investigation" in pipeline:
                validate_investigation(pipeline["investigation"])

            problems = pipeline["problems"]

            if type(problems) is not dict or not problems:
                raise InvalidConfiguration("Name at least one problem")

            for identifier, problem in problems.items():
                name(identifier)

                with within(identifier):
                    validate_problem(problem, subscribed)

    if len(flatten(definition)) > MAX_RULES:
        raise InvalidConfiguration("Define at most sixty-four problems")

    return definition


def validate_problem(value: object, subscribed: set[str]) -> None:
    problem = fields(value, {"log", "severity", "match"})

    if name(problem["log"]) not in subscribed:
        raise InvalidConfiguration("A problem must use a subscribed log")
    if (
        type(problem["severity"]) is not str
        or problem["severity"] not in SEVERITIES
    ):
        raise InvalidConfiguration("Unsupported severity")

    condition(problem["match"])


def flatten(definition: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Key every problem by pipeline, since pipelines may share a log."""
    return {
        f"{pipeline_id}.{identifier}": {
            "pipeline": pipeline_id,
            "id": identifier,
            **problem,
        }
        for pipeline_id, pipeline in definition["pipelines"].items()
        for identifier, problem in pipeline["problems"].items()
    }
