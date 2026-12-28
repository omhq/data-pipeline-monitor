import os
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

from monitor import pool, state
from monitor.configurations import CONFIGURATIONS
from observations.configurations.registry import ConfigurationRegistry

STATE = state.DIRECTORY


def install_database(source: Path, filename: str) -> None:
    """Copy a stopped database into place with the monitor's ownership."""
    owner = STATE.stat()
    staged = STATE / f".next-{filename}"
    shutil.copyfile(source, staged)
    os.chown(staged, owner.st_uid, owner.st_gid)
    staged.chmod(0o640)
    staged.replace(STATE / filename)


def snapshot(
    root: Path,
    destination: Path,
    *,
    registry: ConfigurationRegistry = CONFIGURATIONS,
) -> None:
    for filename in registry.yaml_filenames:
        if (root / filename).exists():
            shutil.copy2(root / filename, destination / filename)

    for filename in state.DATABASES:
        live = STATE / filename

        if not live.exists():
            continue

        with (
            closing(
                sqlite3.connect(f"{live.as_uri()}?mode=ro", uri=True)
            ) as source,
            closing(sqlite3.connect(destination / filename)) as target,
        ):
            source.backup(target)

        (destination / filename).chmod(0o600)


def stored_database(source: Path, filename: str) -> Path | None:
    """Find a database in a checkpoint or a mounted backup volume."""
    candidates = (
        source / filename,
        source.parent.parent / STATE.relative_to("/") / filename,
    )
    return next((path for path in candidates if path.is_file()), None)


def validate(source: Path) -> None:
    for filename in state.DATABASES:
        database = stored_database(source, filename)

        if database is None:
            continue

        with closing(sqlite3.connect(database)) as connection:
            if (
                connection.execute("PRAGMA integrity_check").fetchone()[0]
                != "ok"
            ):
                raise ValueError(
                    f"Restored {filename} failed its integrity check"
                )


def restore(
    root: Path,
    source: Path,
    *,
    registry: ConfigurationRegistry = CONFIGURATIONS,
) -> None:
    for filename in registry.yaml_filenames:
        if (source / filename).is_file():
            shutil.copy2(source / filename, root / filename)
            os.chown(root / filename, 0, 0)
            (root / filename).chmod(0o644)

    for filename in state.DATABASES:
        database = stored_database(source, filename)

        if database is None:
            (STATE / filename).unlink(missing_ok=True)
            continue

        install_database(database, filename)

        if filename == pool.FILENAME:
            # Saved cursors may point past the end of an older pool.
            with closing(pool.connect(STATE / filename)) as events, events:
                pool.renew(events)
