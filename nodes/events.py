import re
from typing import Any

from engine.records import Finding
from engine.store import Happening, Store
from engine.trace import read_trace
from readers.times import iso

MAX_TEXT = 300


def seconds(moment_ms: int) -> str:
    return re.sub(r"\.\d+", "", iso(moment_ms))


def shorten(value: object) -> object:
    if type(value) is str and len(value) > MAX_TEXT:
        return value[: MAX_TEXT - 3] + "..."

    return value


def describe_step(step: Happening) -> dict[str, Any]:
    described: dict[str, Any] = {
        "at": seconds(step.time_ms),
        "event": step.event,
    }

    if step.kept:
        described["values"] = {
            key: shorten(value) for key, value in step.kept.items()
        }

    return described


def describe_event(store: Store, finding: Finding) -> dict[str, Any]:
    """Say what was concluded, and the steps that led to it."""
    trace = read_trace(store, finding)
    return {
        "level": finding.level,
        "at": seconds(finding.at_ms),
        "pipeline": finding.pipeline,
        "rule": finding.rule,
        "thing": finding.label,
        "id": finding.thing,
        "message": finding.message,
        "recovered": finding.recovered,
        "trace": [describe_step(step) for step in trace.steps],
        "trace_complete": trace.complete,
    }
