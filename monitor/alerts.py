import json
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from observations.files import install_bytes

from . import pool
from .pool import MonitorEvent

FILENAME = "alerts.json"
INTERVAL_SECONDS = 3600
LOOKBACK_SECONDS = 86400
MAX_EVENTS = 5000
MAX_LINES = 10

type Publish = Callable[[str, str], None]


def load(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"pool": None, "sequence": 0, "sent_at": 0}

    return json.loads(path.read_text())


def recovered(event: MonitorEvent) -> bool:
    return event.level == "good" and event.details.get("recovered") is True


@dataclass
class Group:
    """The same problem, or the same kind of recovery, seen many times."""

    label: str
    text: str
    times: int = 0
    latest: int = 0

    def describe(self) -> str:
        count = "once," if self.times == 1 else f"{self.times:,} times, last"
        latest = datetime.fromtimestamp(self.latest, UTC)
        return (
            f"  {self.label}  {self.text} "
            f"({count} at {latest:%Y-%m-%d %H:%M} UTC)"
        )


def latest_states(events: list[MonitorEvent]) -> list[MonitorEvent]:
    """Keep only the newest event for each delivery, and every log match."""
    states = {}

    for event in events:
        result = event.details.get("result")
        key = event.identifier if result is None else result["check_id"]
        states.pop(key, None)
        states[key] = event

    return list(states.values())


def describe_problem(event: MonitorEvent) -> tuple[str, int]:
    """Drop what differs between deliveries, so equal problems group."""
    result = event.details.get("result")

    if result is None:
        text = event.summary.removeprefix(f"{event.subject} matched ")
        return f"log: {text}", event.detected_at

    if recovered(event):
        outcome = "arrived late or was corrected"
    else:
        outcome = event.summary.partition(f"{result['occurrence']}: ")[2]

    return f"{result['expectation_id']}: {outcome}", result["scheduled_at"]


def group(events: list[MonitorEvent]) -> list[Group]:
    groups: dict[tuple[str, str], Group] = {}

    for event in latest_states(events):
        label = "FIXED" if recovered(event) else "BAD"
        text, happened_at = describe_problem(event)
        found = groups.setdefault((label, text), Group(label, text))
        found.times += 1
        found.latest = max(found.latest, happened_at)

    return sorted(groups.values(), key=lambda item: (item.label, -item.times))


def compose(events: list[MonitorEvent]) -> tuple[str, str]:
    """Write one short email with a line for each different problem."""
    pipelines = sorted({event.subject for event in events})
    problems = 0
    lines = []

    for pipeline in pipelines:
        groups = group([item for item in events if item.subject == pipeline])
        problems += sum(item.label == "BAD" for item in groups)
        lines.append(pipeline)
        lines.extend(item.describe() for item in groups[:MAX_LINES])

        if len(groups) > MAX_LINES:
            lines.append(f"  and {len(groups) - MAX_LINES} more")

        lines.append("")

    what = (
        f"{problems} problem{'' if problems == 1 else 's'}"
        if problems
        else "recovered"
    )
    where = (
        pipelines[0] if len(pipelines) == 1 else f"{len(pipelines)} pipelines"
    )
    lines.append("You get at most one of these emails an hour.")
    return f"Data Pipeline Monitor: {what} in {where}"[:100], "\n".join(lines)


def send(directory: Path, publish: Publish, now: int) -> dict[str, Any]:
    """Email new bad events and recoveries, at most once an hour.

    The position is saved after sending, so a crash can repeat an email but
    never lose one.
    """
    path = directory / pool.FILENAME
    saved = load(directory / FILENAME)

    if not path.exists():
        return {"status": "ready", "events_sent": 0}
    if now - saved["sent_at"] < INTERVAL_SECONDS:
        return {"status": "waiting", "events_sent": 0}

    with closing(pool.connect(path, readonly=True)) as database:
        identifier = pool.pool_id(database)
        sequence = saved["sequence"] if saved["pool"] == identifier else 0
        stored = pool.read_after(
            database, sequence, now - LOOKBACK_SECONDS, MAX_EVENTS
        )

    if not stored:
        return {"status": "ready", "events_sent": 0}

    events = [
        item.event
        for item in stored
        if item.event.level == "bad" or recovered(item.event)
    ]

    if events:
        publish(*compose(events))

    position = {
        "pool": identifier,
        "sequence": stored[-1].sequence,
        "sent_at": now if events else saved["sent_at"],
    }
    install_bytes(directory / FILENAME, json.dumps(position).encode(), 0o640)
    return {"status": "ready", "events_sent": len(events)}
