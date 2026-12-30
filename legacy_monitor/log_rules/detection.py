from collections.abc import Mapping
from typing import Any

from legacy_monitor.pool import MonitorEvent
from observations.configuration import fingerprint

from .definition import SEVERITIES


def detect(
    log: str,
    source: dict[str, Any],
    record: dict[str, Any],
    matched: dict[str, list[list[int]]],
    rules: dict[str, dict[str, Any]],
    now: int,
    investigations: Mapping[str, dict[str, str]],
) -> list[MonitorEvent]:
    """Describe one matched log record for each pipeline it affects."""
    pipelines = sorted(
        {rules[identifier]["pipeline"] for identifier in matched}
    )
    return [
        describe(
            pipeline,
            log,
            source,
            record,
            {
                identifier: spans
                for identifier, spans in matched.items()
                if rules[identifier]["pipeline"] == pipeline
            },
            rules,
            now,
            investigations.get(pipeline),
        )
        for pipeline in pipelines
    ]


def describe(
    pipeline: str,
    log: str,
    source: dict[str, Any],
    record: dict[str, Any],
    matched: dict[str, list[list[int]]],
    rules: dict[str, dict[str, Any]],
    now: int,
    investigation: dict[str, str] | None,
) -> MonitorEvent:
    """Build one event; its matched problems identify it."""
    matches = [
        {
            "rule_id": rules[identifier]["id"],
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
        subject=pipeline,
        account=source["account"],
        detected_at=now,
        summary=(
            f"{pipeline} matched "
            + ", ".join(match["rule_id"] for match in matches)
            + f" ({severity})"
        ),
        details={
            "log": log,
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
