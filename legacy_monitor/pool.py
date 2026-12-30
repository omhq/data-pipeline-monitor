import json
import sqlite3
import uuid
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

type Level = Literal["good", "warning", "bad"]
type Kind = Literal["log_match", "delivery_check"]

LEVELS: tuple[Level, ...] = ("good", "warning", "bad")
FILENAME = "events.sqlite3"
RETENTION_SECONDS = 7 * 86400
MAX_EVENTS = 300000
SCHEMA_VERSION = 1


class PoolError(ValueError):
    pass


@dataclass(frozen=True)
class MonitorEvent:
    """One observation about pipeline health, independent of its readers."""

    identifier: str
    level: Level
    kind: Kind
    subject: str
    account: str
    detected_at: int
    summary: str
    details: dict[str, Any]
    investigation: dict[str, str] | None = None


@dataclass(frozen=True)
class StoredEvent:
    sequence: int
    event: MonitorEvent


def validate_schema(database: sqlite3.Connection) -> None:
    version = database.execute("PRAGMA user_version").fetchone()[0]
    populated = database.execute(
        "SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type = 'table')"
    ).fetchone()[0]

    if version not in (0, SCHEMA_VERSION) or version == 0 and populated:
        raise PoolError("unsupported_event_pool")


def connect(path: Path, *, readonly: bool = False) -> sqlite3.Connection:
    if readonly:
        database = sqlite3.connect(
            f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=5
        )
    else:
        database = sqlite3.connect(path, timeout=5)

    database.row_factory = sqlite3.Row

    try:
        validate_schema(database)

        if readonly:
            database.execute("PRAGMA query_only = ON")
            return database

        database.execute("PRAGMA synchronous = EXTRA")
        database.executescript(f"""
            BEGIN IMMEDIATE;
            CREATE TABLE IF NOT EXISTS pool (
                singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                id TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS events (
                sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                id TEXT NOT NULL UNIQUE,
                level TEXT NOT NULL
                    CHECK (level IN ('good', 'warning', 'bad')),
                kind TEXT NOT NULL,
                subject TEXT NOT NULL,
                account TEXT NOT NULL,
                detected_at INTEGER NOT NULL,
                summary TEXT NOT NULL,
                details TEXT NOT NULL,
                investigation TEXT
            );
            CREATE INDEX IF NOT EXISTS events_detected
                ON events(detected_at);
            PRAGMA user_version = {SCHEMA_VERSION};
            COMMIT;
        """)

        with database:
            database.execute(
                "INSERT OR IGNORE INTO pool VALUES (1, ?)", (uuid.uuid4().hex,)
            )
    except BaseException:
        database.close()
        raise

    return database


def pool_id(database: sqlite3.Connection) -> str:
    """Identify this pool so readers notice when it has been replaced."""
    row = database.execute("SELECT id FROM pool").fetchone()

    if row is None:
        raise PoolError("event_pool_not_initialized")

    return row[0]


def renew(database: sqlite3.Connection) -> None:
    """Make readers start over instead of trusting an unrelated cursor."""
    database.execute("UPDATE pool SET id = ?", (uuid.uuid4().hex,))


def prune(database: sqlite3.Connection, now: int) -> None:
    database.execute(
        "DELETE FROM events WHERE detected_at < ?", (now - RETENTION_SECONDS,)
    )


def emit(
    database: sqlite3.Connection, events: Collection[MonitorEvent]
) -> int:
    """Add events once each. Refuse new events instead of dropping old ones."""
    before = database.total_changes
    count = database.execute("SELECT COUNT(*) FROM events").fetchone()[0]

    if events and count + len(events) > MAX_EVENTS:
        raise PoolError("event_pool_capacity_exhausted")

    database.executemany(
        """
        INSERT OR IGNORE INTO events
            (id, level, kind, subject, account, detected_at, summary,
             details, investigation)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                event.identifier,
                event.level,
                event.kind,
                event.subject,
                event.account,
                event.detected_at,
                event.summary,
                json.dumps(event.details, allow_nan=False),
                json.dumps(event.investigation)
                if event.investigation
                else None,
            )
            for event in events
        ],
    )
    return database.total_changes - before


def stored(row: sqlite3.Row) -> StoredEvent:
    return StoredEvent(
        row["sequence"],
        MonitorEvent(
            row["id"],
            row["level"],
            row["kind"],
            row["subject"],
            row["account"],
            row["detected_at"],
            row["summary"],
            json.loads(row["details"]),
            json.loads(row["investigation"]) if row["investigation"] else None,
        ),
    )


def read_after(
    database: sqlite3.Connection, sequence: int, since: int, limit: int
) -> list[StoredEvent]:
    """Read in the order events were added, for readers that keep a cursor."""
    return [
        stored(row)
        for row in database.execute(
            """
            SELECT * FROM events WHERE sequence > ? AND detected_at >= ?
            ORDER BY sequence LIMIT ?
            """,
            (sequence, since, limit),
        )
    ]


def recent(
    database: sqlite3.Connection,
    limit: int,
    levels: Collection[Level] = LEVELS,
    subject: str | None = None,
) -> list[StoredEvent]:
    placeholders = ", ".join("?" for _ in levels)
    rows = database.execute(
        f"""
        SELECT * FROM events WHERE level IN ({placeholders})
            AND (? IS NULL OR subject = ?)
        ORDER BY sequence DESC LIMIT ?
        """,
        (*levels, subject, subject, limit),
    )
    return [stored(row) for row in rows]


def counts(database: sqlite3.Connection, since: int) -> dict[str, int]:
    found = dict(
        database.execute(
            """
            SELECT level, COUNT(*) FROM events WHERE detected_at >= ?
            GROUP BY level
            """,
            (since,),
        ).fetchall()
    )
    return {level: found.get(level, 0) for level in LEVELS}
