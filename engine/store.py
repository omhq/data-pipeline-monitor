import json
import sqlite3
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path as FilePath
from typing import Any

from .graph import BY_ID, Hop, LinkEnd
from .records import LEVELS, Finding, Level

SCHEMA_VERSION = 2
SCHEMA = """
CREATE TABLE IF NOT EXISTS happenings (
    pipeline TEXT NOT NULL,
    kind TEXT NOT NULL,
    thing TEXT NOT NULL,
    event TEXT NOT NULL,
    node TEXT NOT NULL,
    record TEXT NOT NULL,
    time_ms INTEGER NOT NULL,
    kept TEXT NOT NULL,
    PRIMARY KEY (pipeline, kind, thing, event, node, record)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS happenings_time ON happenings(time_ms);
CREATE TABLE IF NOT EXISTS names (
    pipeline TEXT NOT NULL,
    kind TEXT NOT NULL,
    name TEXT NOT NULL,
    value TEXT NOT NULL,
    thing TEXT NOT NULL,
    time_ms INTEGER NOT NULL,
    PRIMARY KEY (pipeline, kind, name, value, thing)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS names_thing ON names(pipeline, kind, thing);
CREATE TABLE IF NOT EXISTS links (
    pipeline TEXT NOT NULL,
    link TEXT NOT NULL,
    from_by TEXT NOT NULL,
    from_value TEXT NOT NULL,
    to_by TEXT NOT NULL,
    to_value TEXT NOT NULL,
    time_ms INTEGER NOT NULL,
    PRIMARY KEY (pipeline, link, from_by, from_value, to_by, to_value)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS links_to
    ON links(pipeline, link, to_by, to_value);
CREATE TABLE IF NOT EXISTS progress (
    node TEXT PRIMARY KEY,
    complete_through_ms INTEGER NOT NULL
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS pending (
    pipeline TEXT NOT NULL,
    rule TEXT NOT NULL,
    thing TEXT NOT NULL,
    look_at_ms INTEGER NOT NULL,
    PRIMARY KEY (pipeline, rule, thing)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS pending_time
    ON pending(pipeline, rule, look_at_ms, thing);
CREATE TABLE IF NOT EXISTS findings (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    base TEXT NOT NULL,
    pipeline TEXT NOT NULL,
    rule TEXT NOT NULL,
    thing TEXT NOT NULL,
    at_ms INTEGER NOT NULL,
    current INTEGER NOT NULL,
    finding TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS findings_thing
    ON findings(pipeline, rule, thing, current);
CREATE INDEX IF NOT EXISTS findings_base ON findings(base);
CREATE TABLE IF NOT EXISTS state (
    name TEXT PRIMARY KEY,
    value TEXT NOT NULL
) WITHOUT ROWID;
"""


class StoreError(ValueError):
    pass


@dataclass(frozen=True)
class Happening:
    """An event that happened to a thing, with the values it kept."""

    event: str
    node: str
    record: str
    time_ms: int
    kept: Mapping[str, Any]


class Store:
    """Everything the engine remembers. The only part that knows SQL."""

    def __init__(
        self, path: FilePath | str, *, readonly: bool = False
    ) -> None:
        if readonly:
            place = f"{FilePath(path).resolve().as_uri()}?mode=ro"
            self.database = sqlite3.connect(place, timeout=5, uri=True)
        else:
            self.database = sqlite3.connect(path, timeout=5)

        try:
            version = self.database.execute("PRAGMA user_version").fetchone()[
                0
            ]

            if version not in (0, SCHEMA_VERSION):
                raise StoreError("unsupported_engine_database")
            if readonly:
                return

            self.database.executescript(
                f"BEGIN IMMEDIATE;{SCHEMA}"
                f"PRAGMA user_version = {SCHEMA_VERSION};COMMIT;"
            )
        except BaseException:
            self.database.close()
            raise

    def close(self) -> None:
        self.database.close()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        with self.database:
            self.database.execute("BEGIN IMMEDIATE")
            yield

    def changed(self, statement: str, values: tuple[Any, ...]) -> bool:
        return self.database.execute(statement, values).rowcount > 0

    def state(self, name: str) -> str | None:
        row = self.database.execute(
            "SELECT value FROM state WHERE name = ?", (name,)
        ).fetchone()
        return None if row is None else row[0]

    def set_state(self, name: str, value: str) -> None:
        self.database.execute(
            "INSERT OR REPLACE INTO state VALUES (?, ?)", (name, value)
        )

    # What happened

    def add_happening(
        self, pipeline: str, kind: str, thing: str, item: Happening
    ) -> bool:
        return self.changed(
            """
            INSERT OR IGNORE INTO happenings VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                pipeline,
                kind,
                thing,
                item.event,
                item.node,
                item.record,
                item.time_ms,
                json.dumps(dict(item.kept)),
            ),
        )

    def happenings(
        self, pipeline: str, kind: str, thing: str, events: Iterable[str]
    ) -> list[Happening]:
        wanted = sorted(events)
        marks = ", ".join("?" for _ in wanted)
        return [
            Happening(event, node, record, time_ms, json.loads(kept))
            for event, node, record, time_ms, kept in self.database.execute(
                f"""
                SELECT event, node, record, time_ms, kept FROM happenings
                WHERE pipeline = ? AND kind = ? AND thing = ?
                    AND event IN ({marks})
                ORDER BY time_ms, node, record
                """,
                (pipeline, kind, thing, *wanted),
            )
        ]

    def steps_until(
        self, pipeline: str, kind: str, thing: str, time_ms: int, limit: int
    ) -> list[Happening]:
        """Return the last events of a thing up to a time, oldest first."""
        return self.steps(
            "time_ms <= ? ORDER BY time_ms DESC, node DESC, record DESC",
            (pipeline, kind, thing, time_ms, limit),
        )[::-1]

    def steps_after(
        self, pipeline: str, kind: str, thing: str, time_ms: int, limit: int
    ) -> list[Happening]:
        """Return the first events of a thing after a time, oldest first."""
        return self.steps(
            "time_ms > ? ORDER BY time_ms, node, record",
            (pipeline, kind, thing, time_ms, limit),
        )

    def steps(self, which: str, values: tuple[Any, ...]) -> list[Happening]:
        return [
            Happening(event, node, record, time_ms, json.loads(kept))
            for event, node, record, time_ms, kept in self.database.execute(
                f"""
                SELECT event, node, record, time_ms, kept FROM happenings
                WHERE pipeline = ? AND kind = ? AND thing = ?
                    AND {which} LIMIT ?
                """,
                values,
            )
        ]

    def event_counts(self) -> dict[tuple[str, str], int]:
        return {
            (pipeline, event): count
            for pipeline, event, count in self.database.execute(
                """
                SELECT pipeline, event, COUNT(DISTINCT record)
                FROM happenings GROUP BY pipeline, event
                """
            )
        }

    def add_name(
        self,
        pipeline: str,
        kind: str,
        thing: str,
        known_by: tuple[str, str],
        time_ms: int,
    ) -> bool:
        """Remember another name for a thing, from its earliest mention."""
        return self.changed(
            """
            INSERT INTO names VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT DO UPDATE SET time_ms = excluded.time_ms
                WHERE excluded.time_ms < names.time_ms
            """,
            (pipeline, kind, *known_by, thing, time_ms),
        )

    def add_link(
        self,
        pipeline: str,
        link: str,
        start: tuple[str, str],
        end: tuple[str, str],
        time_ms: int,
    ) -> bool:
        return self.changed(
            """
            INSERT INTO links VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT DO UPDATE SET time_ms = excluded.time_ms
                WHERE excluded.time_ms < links.time_ms
            """,
            (pipeline, link, *start, *end, time_ms),
        )

    def links(self, pipeline: str) -> PipelineLinks:
        return PipelineLinks(self.database, pipeline)

    # How far each node has been read

    def move_progress(self, node: str, time_ms: int) -> None:
        self.database.execute(
            """
            INSERT INTO progress VALUES (?, ?)
            ON CONFLICT DO UPDATE SET complete_through_ms =
                MAX(complete_through_ms, excluded.complete_through_ms)
            """,
            (node, time_ms),
        )

    def progress(self) -> dict[str, int]:
        return dict(self.database.execute("SELECT * FROM progress"))

    # What to look at again, and when

    def look_at(
        self, pipeline: str, rule: str, thing: str, time_ms: int = 0
    ) -> None:
        self.database.execute(
            """
            INSERT INTO pending VALUES (?, ?, ?, ?)
            ON CONFLICT DO UPDATE SET look_at_ms = excluded.look_at_ms
            """,
            (pipeline, rule, thing, time_ms),
        )

    def looked_at(self, pipeline: str, rule: str, thing: str) -> None:
        self.database.execute(
            """
            DELETE FROM pending
            WHERE pipeline = ? AND rule = ? AND thing = ?
            """,
            (pipeline, rule, thing),
        )

    def due(
        self, pipeline: str, rule: str, until_ms: int, limit: int
    ) -> list[str]:
        return [
            row[0]
            for row in self.database.execute(
                """
                SELECT thing FROM pending
                WHERE pipeline = ? AND rule = ? AND look_at_ms <= ?
                ORDER BY look_at_ms, thing LIMIT ?
                """,
                (pipeline, rule, until_ms, limit),
            )
        ]

    def waiting(self) -> int:
        return self.database.execute(
            "SELECT COUNT(*) FROM pending"
        ).fetchone()[0]

    def use_definition(
        self, revision: str, rules: Iterable[tuple[str, str]]
    ) -> None:
        """After an edit, look again at whatever was still undecided."""
        if self.state("definition") == revision:
            return

        kept = set(rules)

        for pipeline, rule in self.database.execute(
            "SELECT DISTINCT pipeline, rule FROM pending"
        ).fetchall():
            if (pipeline, rule) not in kept:
                self.database.execute(
                    "DELETE FROM pending WHERE pipeline = ? AND rule = ?",
                    (pipeline, rule),
                )

        self.database.execute("UPDATE pending SET look_at_ms = 0")
        self.set_state("definition", revision)

    # What was concluded

    def current(
        self, pipeline: str, rule: str, thing: str
    ) -> dict[str, tuple[int, Finding]]:
        """Return the standing conclusions, oldest first."""
        return {
            base: (sequence, Finding(**json.loads(finding)))
            for base, sequence, finding in self.database.execute(
                """
                SELECT base, sequence, finding FROM findings
                WHERE pipeline = ? AND rule = ? AND thing = ? AND current = 1
                ORDER BY at_ms, sequence
                """,
                (pipeline, rule, thing),
            )
        }

    def standing(self) -> list[Finding]:
        """Return every conclusion that still holds."""
        return [
            Finding(**json.loads(finding))
            for (finding,) in self.database.execute(
                """
                SELECT finding FROM findings WHERE current = 1
                ORDER BY pipeline, rule, thing, at_ms, sequence
                """
            )
        ]

    def repeats(self, base: str) -> int:
        return self.database.execute(
            "SELECT COUNT(*) FROM findings WHERE base = ?", (base,)
        ).fetchone()[0]

    def add_finding(
        self, base: str, finding: Finding, *, standing: bool
    ) -> None:
        self.database.execute(
            """
            INSERT INTO findings
                (base, pipeline, rule, thing, at_ms, current, finding)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                base,
                finding.pipeline,
                finding.rule,
                finding.thing,
                finding.at_ms,
                int(standing),
                json.dumps(
                    {**vars(finding), "details": dict(finding.details)}
                ),
            ),
        )

    def withdraw(self, sequence: int) -> None:
        self.database.execute(
            "UPDATE findings SET current = 0 WHERE sequence = ?", (sequence,)
        )

    def findings(
        self, after: int = 0, limit: int = 1000
    ) -> list[tuple[int, Finding]]:
        """Read in the order they were added, for readers with a cursor."""
        return [
            (sequence, Finding(**json.loads(finding)))
            for sequence, finding in self.database.execute(
                """
                SELECT sequence, finding FROM findings WHERE sequence > ?
                ORDER BY sequence LIMIT ?
                """,
                (after, limit),
            )
        ]

    def recent(
        self,
        limit: int,
        levels: Iterable[Level] = LEVELS,
        pipeline: str | None = None,
        thing: str | None = None,
        *,
        standing: bool = False,
    ) -> list[Finding]:
        """Return the newest conclusions, newest first.

        A thing is found by its ID or its label. ``standing`` leaves out
        what has been replaced since. A problem that was fixed is replaced by
        its recovery.
        """
        wanted = sorted(levels)
        marks = ", ".join("?" for _ in wanted)
        newest = (
            """
            AND current = 1 AND NOT EXISTS (
                SELECT 1 FROM findings AS later
                WHERE later.pipeline = findings.pipeline
                    AND later.rule = findings.rule
                    AND later.thing = findings.thing AND later.current = 1
                    AND (later.at_ms, later.sequence)
                        > (findings.at_ms, findings.sequence)
            )
            """
            if standing
            else ""
        )
        return [
            Finding(**json.loads(finding))
            for (finding,) in self.database.execute(
                f"""
                SELECT finding FROM findings
                WHERE json_extract(finding, '$.level') IN ({marks})
                    AND (? IS NULL OR pipeline = ?)
                    AND (
                        ? IS NULL OR thing = ?
                        OR json_extract(finding, '$.label') = ?
                    )
                    {newest}
                ORDER BY at_ms DESC, sequence DESC LIMIT ?
                """,
                (*wanted, pipeline, pipeline, thing, thing, thing, limit),
            )
        ]

    def level_counts(self, since_ms: int) -> dict[Level, int]:
        found = dict(
            self.database.execute(
                """
                SELECT json_extract(finding, '$.level'), COUNT(*)
                FROM findings WHERE at_ms >= ? GROUP BY 1
                """,
                (since_ms,),
            ).fetchall()
        )
        return {level: found.get(level, 0) for level in LEVELS}

    def was_bad(self, finding: Finding, before: int) -> bool:
        """Say if this thing broke this rule before that finding."""
        return bool(
            self.database.execute(
                """
                SELECT EXISTS(
                    SELECT 1 FROM findings
                    WHERE pipeline = ? AND rule = ? AND thing = ?
                        AND sequence < ?
                        AND json_extract(finding, '$.level') = 'bad'
                )
                """,
                (finding.pipeline, finding.rule, finding.thing, before),
            ).fetchone()[0]
        )

    # Forgetting

    def forgotten_before(self) -> int:
        return int(self.state("forgotten_before_ms") or 0)

    def forget(self, before_ms: int) -> None:
        """Drop things last heard of before this time, unless undecided."""
        self.set_state("forgotten_before_ms", str(before_ms))
        self.database.execute(
            """
            DELETE FROM happenings WHERE (pipeline, kind, thing) IN (
                SELECT pipeline, kind, thing FROM happenings
                GROUP BY pipeline, kind, thing HAVING MAX(time_ms) < ?
            ) AND (pipeline, thing) NOT IN (
                SELECT pipeline, thing FROM pending
            )
            """,
            (before_ms,),
        )
        self.database.execute(
            """
            DELETE FROM names WHERE time_ms < ? AND (pipeline, kind, thing)
                NOT IN (SELECT pipeline, kind, thing FROM happenings)
            """,
            (before_ms,),
        )
        self.database.execute(
            "DELETE FROM links WHERE time_ms < ?", (before_ms,)
        )
        self.database.execute(
            "DELETE FROM findings WHERE at_ms < ?", (before_ms,)
        )


class PipelineLinks:
    """The links of one pipeline, as the graph needs to read them."""

    def __init__(self, database: sqlite3.Connection, pipeline: str) -> None:
        self.database = database
        self.pipeline = pipeline

    def names_of(self, kind: str, thing: str) -> list[LinkEnd]:
        return [
            LinkEnd(*row)
            for row in self.database.execute(
                """
                SELECT name, value, time_ms FROM names
                WHERE pipeline = ? AND kind = ? AND thing = ?
                """,
                (self.pipeline, kind, thing),
            )
        ]

    def things_named(
        self, kind: str, name: str, value: str
    ) -> list[tuple[str, int]]:
        if name == BY_ID:
            return [(value, 0)]

        return self.database.execute(
            """
            SELECT thing, time_ms FROM names
            WHERE pipeline = ? AND kind = ? AND name = ? AND value = ?
            """,
            (self.pipeline, kind, name, value),
        ).fetchall()

    def far_ends(self, hop: Hop, by: str, value: str) -> list[LinkEnd]:
        near, far = ("from", "to") if hop.forward else ("to", "from")
        return [
            LinkEnd(*row)
            for row in self.database.execute(
                f"""
                SELECT {far}_by, {far}_value, time_ms FROM links
                WHERE pipeline = ? AND link = ?
                    AND {near}_by = ? AND {near}_value = ?
                """,
                (self.pipeline, hop.link, by, value),
            )
        ]
