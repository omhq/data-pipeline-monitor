import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

from incidents.publication import publish
from legacy_monitor import pool

INITIAL_LOOKBACK_SECONDS = 86400
BATCH_EVENTS = 200
MAX_BATCHES = 20


def run_evidence(message: str) -> dict[str, Any] | None:
    """Recognize current lab run identifiers for scoped S3 investigations."""
    try:
        value = json.loads(message)
    except ValueError, RecursionError:
        return None

    if (
        type(value) is not dict
        or type(value.get("run_id")) is not str
        or not re.fullmatch(r"[a-f0-9]{24}", value["run_id"])
        or type(value.get("attempt_id")) is not str
        or not re.fullmatch(r"[A-Za-z0-9-]{1,80}", value["attempt_id"])
    ):
        return None

    return value


def publish_log_match(
    incidents: sqlite3.Connection, event: pool.MonitorEvent
) -> None:
    details = event.details
    record = details["record"]
    run = run_evidence(record["message"])

    if run is not None:
        existing = incidents.execute(
            "SELECT account_id FROM incidents WHERE id = ?", (run["run_id"],)
        ).fetchone()

        if existing is not None and existing[0] != event.account:
            run = None

    incident_id = run["run_id"] if run else event.identifier
    publish(
        incidents,
        identifier=incident_id,
        evidence={
            **(run or {}),
            "observation": {
                "source_id": details["log"],
                "source_key": details["source_key"],
                "account_id": event.account,
                "region": details["region"],
                "log_group": details["log_group"],
                "event": record,
                "matched_rules": [
                    match["rule_id"] for match in details["matches"]
                ],
            },
        },
        detected_at=event.detected_at,
        kind="run" if run else "log",
        source=event.subject,
        severity=details["severity"],
        definition={"investigation": event.investigation or {}},
        account=event.account,
    )
    incidents.executemany(
        "INSERT OR IGNORE INTO log_matches VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            (
                details["source_key"],
                record["eventId"],
                match["rule_id"],
                match["revision"],
                incident_id,
                match["severity"],
                json.dumps(match["spans"]),
            )
            for match in details["matches"]
        ],
    )


def publish_delivery_check(
    incidents: sqlite3.Connection, event: pool.MonitorEvent
) -> None:
    result = event.details["result"]
    publish(
        incidents,
        identifier=result["check_id"],
        evidence={"account_id": event.account, "result": result},
        detected_at=event.detected_at,
        kind="health",
        source=event.subject,
        severity="error" if event.level == "bad" else "warning",
        definition={"investigation": event.investigation or {}},
        account=event.account,
    )


def publish_event(
    incidents: sqlite3.Connection, event: pool.MonitorEvent
) -> None:
    if event.kind == "log_match":
        publish_log_match(incidents, event)
    elif event.kind == "delivery_check":
        publish_delivery_check(incidents, event)
    else:
        raise ValueError("Unsupported monitoring event kind")


def receive(
    incidents: sqlite3.Connection, path: Path, account: str, now: int
) -> int:
    """Queue new warning and bad events, saving progress with the incidents."""
    if not path.exists():
        return 0

    received = 0

    with closing(pool.connect(path, readonly=True)) as events:
        identity = pool.pool_id(events)

        for _ in range(MAX_BATCHES):
            with incidents:
                incidents.execute("BEGIN IMMEDIATE")
                incidents.execute(
                    "INSERT OR IGNORE INTO intake_progress VALUES (?, 0, ?)",
                    (identity, now - INITIAL_LOOKBACK_SECONDS),
                )
                sequence, since = incidents.execute(
                    """
                    SELECT sequence, start_at FROM intake_progress
                    WHERE pool_id = ?
                    """,
                    (identity,),
                ).fetchone()
                batch = pool.read_after(events, sequence, since, BATCH_EVENTS)

                for stored in batch:
                    event = stored.event

                    # A replaced account leaves events nobody may investigate.
                    if event.level == "good" or event.account != account:
                        continue

                    publish_event(incidents, event)
                    received += 1

                if batch:
                    incidents.execute(
                        """
                        UPDATE intake_progress SET sequence = ?
                        WHERE pool_id = ?
                        """,
                        (batch[-1].sequence, identity),
                    )

            if len(batch) < BATCH_EVENTS:
                break

    return received
