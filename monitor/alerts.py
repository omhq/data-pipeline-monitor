import json
from collections.abc import Callable
from contextlib import closing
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


def compose(events: list[MonitorEvent]) -> tuple[str, str]:
    """Group events by pipeline into one short email."""
    problems = sum(event.level == "bad" for event in events)
    pipelines = sorted({event.subject for event in events})
    what = (
        f"{problems} problem{'' if problems == 1 else 's'}"
        if problems
        else "recovered"
    )
    where = (
        pipelines[0] if len(pipelines) == 1 else f"{len(pipelines)} pipelines"
    )
    lines = []

    for pipeline in pipelines:
        found = [event for event in events if event.subject == pipeline]
        lines.append(pipeline)

        for event in found[:MAX_LINES]:
            label = "RECOVERED" if recovered(event) else "BAD"
            lines.append(f"  {label}  {event.summary}")

        if len(found) > MAX_LINES:
            lines.append(f"  and {len(found) - MAX_LINES} more")

        lines.append("")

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
