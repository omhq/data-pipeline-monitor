from typing import Any

from monitor.pool import MonitorEvent
from observations.configuration import fingerprint

from .definition import SEVERITIES


def detect(
    alias: str,
    source: dict[str, Any],
    record: dict[str, Any],
    matched: dict[str, list[list[int]]],
    rules: dict[str, dict[str, Any]],
    now: int,
    investigation: dict[str, str] | None,
) -> MonitorEvent:
    """Describe one matched log record; its rules identify the event."""
    matches = [
        {
            "rule_id": identifier,
            "severity": rules[identifier]["severity"],
            "revision": fingerprint(rules[identifier]),
            "spans": matched[identifier],
        }
        for identifier in sorted(matched)
    ]
    severity = max(
        (match["severity"] for match in matches), key=SEVERITIES.__getitem__
    )
    identity = fingerprint(
        [
            source["key"],
            record["eventId"],
            [[match["rule_id"], match["revision"]] for match in matches],
        ]
    )

    return MonitorEvent(
        identifier="log-" + identity[:32],
        level="warning" if severity == "warning" else "bad",
        kind="log_match",
        subject=alias,
        account=source["account"],
        detected_at=now,
        summary=(
            f"{alias} matched "
            + ", ".join(match["rule_id"] for match in matches)
            + f" ({severity})"
        ),
        details={
            "connector": source["connector"],
            "source_key": source["key"],
            "region": source["region"],
            "log_group": source["location"],
            "severity": severity,
            "matches": matches,
            "record": record,
        },
        investigation=investigation,
    )
