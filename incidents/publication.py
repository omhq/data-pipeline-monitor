import hashlib
import json
import sqlite3
from typing import Any, Literal

SEVERITIES = {"warning": 1, "error": 2, "critical": 3}


def publish(
    database: sqlite3.Connection,
    *,
    identifier: str,
    evidence: dict[str, Any],
    detected_at: int,
    kind: Literal["run", "log", "health"],
    source: str,
    severity: str,
    definition: dict[str, Any],
    account: str,
) -> None:
    """Queue an incident once; a repeat can only raise its severity."""
    if severity not in SEVERITIES:
        raise ValueError("Unsupported incident severity")

    serialized = json.dumps(definition, sort_keys=True)
    revision = hashlib.sha256(serialized.encode()).hexdigest()
    database.execute(
        "INSERT OR IGNORE INTO observation_definitions VALUES (?, ?)",
        (revision, serialized),
    )
    database.execute(
        """
        INSERT OR IGNORE INTO incidents
            (id, evidence, detected_at, kind, source_id, severity,
             definition_revision, account_id)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            identifier,
            json.dumps(evidence),
            detected_at,
            kind,
            source,
            severity,
            revision,
            account,
        ),
    )
    previous = database.execute(
        "SELECT severity FROM incidents WHERE id = ?", (identifier,)
    ).fetchone()[0]

    if SEVERITIES.get(previous, 0) < SEVERITIES[severity]:
        database.execute(
            "UPDATE incidents SET severity = ? WHERE id = ?",
            (severity, identifier),
        )
