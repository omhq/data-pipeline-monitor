import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from nodes.node import connector_names
from nodes.workbench import TRY_SECONDS, Workbench
from observations.configuration import InvalidConfiguration, name
from observations.yaml import parse_yaml

FILENAME = "definitions.sqlite3"
SCHEMA_VERSION = 1
SCHEMA = """
CREATE TABLE IF NOT EXISTS drafts (
    name TEXT PRIMARY KEY,
    yaml TEXT NOT NULL,
    saved_at INTEGER NOT NULL
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS versions (
    name TEXT NOT NULL,
    number INTEGER NOT NULL,
    yaml TEXT NOT NULL,
    published_at INTEGER NOT NULL,
    PRIMARY KEY (name, number)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS live (
    name TEXT PRIMARY KEY,
    number INTEGER NOT NULL
) WITHOUT ROWID;
"""


@dataclass(frozen=True)
class Version:
    """A definition as it was published. It never changes afterwards."""

    name: str
    number: int
    yaml: str


class Definitions:
    """Every definition: its draft, its versions, and which one is live.

    Work on a draft as long as you like. The running monitor only follows
    what is live, and notices a change by itself. This is the only way to
    change what is monitored, for a person and for an AI.
    """

    def __init__(self, directory: Path, workbench: Workbench) -> None:
        self.workbench = workbench
        self.database = sqlite3.connect(directory / FILENAME, timeout=5)

        try:
            version = self.database.execute("PRAGMA user_version").fetchone()[
                0
            ]

            if version not in (0, SCHEMA_VERSION):
                raise InvalidConfiguration("Unsupported saved definitions")
            if version == 0:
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

    def one(self, statement: str, *values: str | int) -> Any:
        row = self.database.execute(statement, values).fetchone()
        return None if row is None else row[0]

    # Reading

    def draft(self, identifier: str) -> str | None:
        return self.one("SELECT yaml FROM drafts WHERE name = ?", identifier)

    def version(self, identifier: str, number: int) -> str | None:
        return self.one(
            "SELECT yaml FROM versions WHERE name = ? AND number = ?",
            identifier,
            number,
        )

    def live(self) -> dict[str, Version]:
        return {
            identifier: Version(identifier, number, yaml)
            for identifier, number, yaml in self.database.execute(
                "SELECT name, number, yaml FROM live JOIN versions "
                "USING (name, number) ORDER BY name"
            )
        }

    def users(self, connector: str) -> list[str]:
        """List the live definitions that read through a connector."""
        return [
            identifier
            for identifier, version in self.live().items()
            if any(
                connector in connector_names(node.get("connector"))
                for node in parse_yaml(version.yaml)["nodes"].values()
            )
        ]

    def refused(self) -> dict[str, str]:
        """Say which live definitions ask for more than is approved."""
        answers = {
            identifier: self.workbench.check(parse_yaml(version.yaml))
            for identifier, version in self.live().items()
        }
        return {
            identifier: answer["problem"]
            for identifier, answer in answers.items()
            if not answer["valid"]
        }

    def show(
        self, identifier: str, number: int | None = None
    ) -> dict[str, Any]:
        """Return one version, or else the draft, or else what is live."""
        if number is not None:
            yaml, what = self.version(identifier, number), f"version {number}"
        else:
            yaml, what = self.draft(identifier), "draft"

            if yaml is None and identifier in self.live():
                found = self.live()[identifier]
                yaml, what = found.yaml, f"version {found.number}, live"

        if yaml is None:
            raise InvalidConfiguration(f"Nothing is saved as {identifier}")

        return {"name": identifier, "showing": what, "yaml": yaml}

    def overview(self) -> list[dict[str, Any]]:
        live = self.live()
        drafts = {
            row[0] for row in self.database.execute("SELECT name FROM drafts")
        }
        numbers: dict[str, list[int]] = {item: [] for item in drafts}

        for identifier, number in self.database.execute(
            "SELECT name, number FROM versions ORDER BY name, number"
        ):
            numbers.setdefault(identifier, []).append(number)

        return [
            {
                "name": identifier,
                "live": live[identifier].number
                if identifier in live
                else None,
                "draft": identifier in drafts,
                "versions": found,
            }
            for identifier, found in sorted(numbers.items())
        ]

    def try_out(
        self,
        identifier: str,
        start_ms: int,
        end_ms: int,
        *,
        number: int | None = None,
        seconds: float = TRY_SECONDS,
    ) -> dict[str, Any]:
        """Run the draft, or a version, over past time. Nothing is saved."""
        found = self.show(identifier, number)
        return {
            "name": identifier,
            "tried": found["showing"],
            **self.workbench.try_out(
                parse_yaml(found["yaml"]), start_ms, end_ms, seconds
            ),
        }

    # Changing

    def save_draft(self, identifier: str, yaml: str) -> dict[str, Any]:
        """Keep a draft, even one with mistakes, and say what they are."""
        name(identifier)
        answer = self.workbench.check(parse_yaml(yaml))

        with self.transaction():
            self.database.execute(
                "INSERT OR REPLACE INTO drafts VALUES (?, ?, ?)",
                (identifier, yaml, int(time.time())),
            )

        return {"name": identifier, "saved": True, **answer}

    def discard(self, identifier: str) -> dict[str, Any]:
        """Throw a draft away. What is live stays as it is."""
        with self.transaction():
            discarded = self.database.execute(
                "DELETE FROM drafts WHERE name = ?", (identifier,)
            ).rowcount

        if not discarded:
            raise InvalidConfiguration(f"{identifier} has no draft")

        return {"name": identifier, "discarded": True}

    def publish(
        self, identifier: str, number: int | None = None
    ) -> dict[str, Any]:
        """Make the draft live, or go back to an earlier version."""
        with self.transaction():
            yaml = (
                self.draft(identifier)
                if number is None
                else self.version(identifier, number)
            )

            if yaml is None:
                what = "draft" if number is None else f"version {number}"
                raise InvalidConfiguration(f"{identifier} has no {what}")

            answer = self.workbench.check(parse_yaml(yaml))

            if not answer["valid"]:
                raise InvalidConfiguration(answer["problem"])

            if number is None:
                number = 1 + (
                    self.one(
                        "SELECT MAX(number) FROM versions WHERE name = ?",
                        identifier,
                    )
                    or 0
                )
                self.database.execute(
                    "INSERT INTO versions VALUES (?, ?, ?, ?)",
                    (identifier, number, yaml, int(time.time())),
                )
                self.database.execute(
                    "DELETE FROM drafts WHERE name = ?", (identifier,)
                )

            self.database.execute(
                "INSERT OR REPLACE INTO live VALUES (?, ?)",
                (identifier, number),
            )

        return {"name": identifier, "live": number}

    def stop(self, identifier: str) -> dict[str, Any]:
        """Stop monitoring. The versions stay, so it can be made live again."""
        with self.transaction():
            stopped = self.database.execute(
                "DELETE FROM live WHERE name = ?", (identifier,)
            ).rowcount

        if not stopped:
            raise InvalidConfiguration(f"{identifier} is not live")

        return {"name": identifier, "live": None}
