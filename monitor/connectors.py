import sqlite3
import time
from collections.abc import Iterator, Mapping
from contextlib import closing
from pathlib import Path

from connectors.approved import make_connector
from connectors.base import Connector
from observations.configuration import InvalidConfiguration, name, within
from observations.yaml import parse_yaml

FILENAME = "access.sqlite3"
SCHEMA_VERSION = 1
SCHEMA = """
CREATE TABLE connectors (
    name TEXT PRIMARY KEY,
    yaml TEXT NOT NULL,
    saved_at INTEGER NOT NULL
) WITHOUT ROWID;
"""


class SavedConnectors(Mapping[str, Connector]):
    """Every connector that a person has saved, always as it is now.

    They have a database of their own. The monitor and the AI tools get its
    folder as read only, so nothing they run can widen the access. Only
    ``make connect`` and ``make disconnect`` can write there.
    """

    def __init__(self, directory: Path) -> None:
        self.path = directory / FILENAME
        # A connector keeps its sign-in, so it is only made again if changed.
        self.made: dict[str, tuple[str, Connector]] = {}

    # Reading

    def saved(self) -> dict[str, str]:
        """Return the YAML of every connector, even one with a mistake."""
        if not self.path.exists():
            return {}

        with closing(
            sqlite3.connect(
                f"{self.path.absolute().as_uri()}?mode=ro",
                uri=True,
                timeout=5,
            )
        ) as database:
            check_version(database)
            return dict(
                database.execute(
                    "SELECT name, yaml FROM connectors ORDER BY name"
                )
            )

    def __getitem__(self, identifier: str) -> Connector:
        yaml = self.saved()[identifier]
        before = self.made.get(identifier)

        if before is not None and before[0] == yaml:
            return before[1]

        with within(f"connectors.{identifier}"):
            connector = make_connector(parse_yaml(yaml))

        self.made[identifier] = yaml, connector
        return connector

    def __iter__(self) -> Iterator[str]:
        """Leave out one that a newer release no longer accepts."""
        for identifier in self.saved():
            try:
                self[identifier]
            except InvalidConfiguration:
                continue

            yield identifier

    def __len__(self) -> int:
        return sum(1 for _ in self)

    # Changing

    def save(self, identifier: str, yaml: str) -> None:
        name(identifier)
        make_connector(parse_yaml(yaml))
        self.write(
            "INSERT OR REPLACE INTO connectors VALUES (?, ?, ?)",
            (identifier, yaml, int(time.time())),
        )

    def remove(self, identifier: str) -> None:
        if identifier not in self.saved():
            raise InvalidConfiguration(f"Nothing is saved as {identifier}")

        self.write("DELETE FROM connectors WHERE name = ?", (identifier,))

    def write(self, statement: str, values: tuple[str | int, ...]) -> None:
        try:
            with closing(sqlite3.connect(self.path, timeout=5)) as database:
                with database:
                    database.execute("BEGIN IMMEDIATE")

                    if check_version(database) == 0:
                        database.execute(SCHEMA)
                        database.execute(
                            f"PRAGMA user_version = {SCHEMA_VERSION}"
                        )

                    database.execute(statement, values)
        except sqlite3.OperationalError as error:
            if "readonly" in str(error) or "unable to open" in str(error):
                raise InvalidConfiguration(
                    "Connectors can't be changed from here. Use make connect "
                    "or make disconnect"
                ) from None

            raise


def check_version(database: sqlite3.Connection) -> int:
    version = database.execute("PRAGMA user_version").fetchone()[0]

    if version not in (0, SCHEMA_VERSION):
        raise InvalidConfiguration("Unsupported saved connectors")

    return version
