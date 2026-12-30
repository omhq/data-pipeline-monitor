import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

from .presentation import describe_observation
from .times import utc_text

RETENTION_SECONDS = 7 * 86400
RECHECK_SECONDS = 60
# The file is there, so only a replacement can change the outcome.
CONTENT_RECHECK_SECONDS = 600
MAX_OBSERVATIONS = 200000
MAX_DELIVERIES = 100000


def describe_history(
    observations: list[dict[str, Any]],
    delivery: tuple[int | None, int | None] | None,
) -> dict[str, Any]:
    failed, recovered = delivery or (None, None)

    return {
        "observations": [describe_observation(item) for item in observations],
        "first_failure_at": failed,
        "recovered_at": recovered,
        "first_failure_at_utc": None if failed is None else utc_text(failed),
        "recovered_at_utc": None if recovered is None else utc_text(recovered),
        "history_limit": 20,
        "retention_seconds": RETENTION_SECONDS,
        "coverage": "recorded_observations_only"
        if observations
        else "unknown",
    }


class History:
    """Every scheduled check and the current state of each delivery."""

    def __init__(self, path: Path, *, readonly: bool = False) -> None:
        self.path = path
        self.readonly = readonly

    def connect(self) -> sqlite3.Connection:
        if self.readonly:
            return sqlite3.connect(
                f"{self.path.resolve().as_uri()}?mode=ro", uri=True, timeout=5
            )

        database = sqlite3.connect(self.path, timeout=5)
        database.execute("PRAGMA synchronous = EXTRA")
        database.executescript("""
            CREATE TABLE IF NOT EXISTS observations (
                id TEXT PRIMARY KEY,
                check_id TEXT NOT NULL,
                observed_at INTEGER NOT NULL,
                result TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS observations_check
            ON observations(check_id, observed_at);
            CREATE TABLE IF NOT EXISTS deliveries (
                check_id TEXT PRIMARY KEY,
                scope TEXT NOT NULL,
                pipeline TEXT NOT NULL,
                next_check_at INTEGER NOT NULL,
                status TEXT NOT NULL,
                first_failure_at INTEGER,
                recovered_at INTEGER
            );
            CREATE TABLE IF NOT EXISTS watched (
                pipeline TEXT PRIMARY KEY,
                since INTEGER NOT NULL
            );
        """)
        return database

    def watch(self, pipelines: tuple[str, ...], now: int) -> dict[str, int]:
        """Remember when each pipeline was added, until it is removed."""
        with closing(self.connect()) as database, database:
            placeholders = ",".join("?" for _ in pipelines)
            database.execute(
                f"DELETE FROM watched WHERE pipeline NOT IN ({placeholders})",
                pipelines,
            )
            database.executemany(
                "INSERT OR IGNORE INTO watched VALUES (?, ?)",
                [(pipeline, now) for pipeline in pipelines],
            )
            return dict(
                database.execute("SELECT pipeline, since FROM watched")
            )

    def states(self, scopes: tuple[str, ...]) -> dict[str, tuple[int, str]]:
        if not scopes:
            return {}

        placeholders = ",".join("?" for _ in scopes)

        with closing(self.connect()) as database:
            return {
                row[0]: (row[1], row[2])
                for row in database.execute(
                    "SELECT check_id, next_check_at, status "
                    f"FROM deliveries WHERE scope IN ({placeholders})",
                    scopes,
                )
            }

    def first_failure(self, check_id: str) -> int | None:
        with closing(self.connect()) as database:
            row = database.execute(
                "SELECT first_failure_at FROM deliveries WHERE check_id = ?",
                (check_id,),
            ).fetchone()

        return row[0] if row else None

    def save(self, result: dict[str, Any]) -> None:
        now = result["observed_at"]
        status = result["status"]
        settled = "content" in result or result["reason"] == "object_too_large"
        recheck = CONTENT_RECHECK_SECONDS if settled else RECHECK_SECONDS

        with closing(self.connect()) as database, database:
            database.execute("BEGIN IMMEDIATE")
            database.execute(
                "DELETE FROM observations WHERE observed_at < ?",
                (now - RETENTION_SECONDS,),
            )
            database.execute(
                "DELETE FROM deliveries WHERE next_check_at < ?",
                (now - RETENTION_SECONDS,),
            )

            for table, limit in (
                ("observations", MAX_OBSERVATIONS),
                ("deliveries", MAX_DELIVERIES),
            ):
                count = database.execute(
                    f"SELECT COUNT(*) FROM {table}"
                ).fetchone()[0]

                if count >= limit:
                    raise RuntimeError("Delivery-check history limit reached")

            database.execute(
                "INSERT INTO observations VALUES (?, ?, ?, ?)",
                (
                    result["observation_id"],
                    result["check_id"],
                    now,
                    json.dumps(result),
                ),
            )
            database.execute(
                """
                INSERT INTO deliveries (
                    check_id, scope, pipeline, next_check_at, status,
                    first_failure_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(check_id) DO UPDATE SET
                    next_check_at = excluded.next_check_at,
                    status = excluded.status,
                    first_failure_at = COALESCE(
                        deliveries.first_failure_at,
                        excluded.first_failure_at
                    ),
                    recovered_at = CASE
                        WHEN excluded.status = 'pass'
                             AND deliveries.first_failure_at IS NOT NULL
                        THEN COALESCE(deliveries.recovered_at, ?)
                        ELSE deliveries.recovered_at
                    END
                """,
                (
                    result["check_id"],
                    result["source"],
                    result["pipeline_id"],
                    now + recheck,
                    status,
                    now if status == "fail" else None,
                    now,
                ),
            )

    def read(self, check_id: str) -> dict[str, Any]:
        if self.readonly and not self.path.exists():
            return describe_history([], None)

        with closing(self.connect()) as database:
            rows = database.execute(
                """
                SELECT result FROM observations
                WHERE check_id = ?
                ORDER BY observed_at DESC, rowid DESC LIMIT 20
                """,
                (check_id,),
            ).fetchall()
            delivery = database.execute(
                """
                SELECT first_failure_at, recovered_at FROM deliveries
                WHERE check_id = ?
                """,
                (check_id,),
            ).fetchone()

        return describe_history([json.loads(row[0]) for row in rows], delivery)
