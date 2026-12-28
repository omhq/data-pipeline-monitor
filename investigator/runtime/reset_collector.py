import argparse
import json
import logging
import os
import shutil
import sqlite3
import subprocess
import tempfile
import time
from collections.abc import Generator
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path
from typing import Any

from collector.definition import feeds
from incidents.database import connect, validate_schema
from investigator.runtime.reports import export
from monitor import pool, state
from monitor.configurations import CONFIGURATIONS
from monitor.configure import TEMPLATES, configure
from monitor.log_rules.matching import MatchError
from observations import store
from observations.configuration import duration
from observations.configurations.registry import ConfigurationRegistry
from observations.console import configure_logging
from observations.files import exclusive_lock, install_bytes

from . import control, monitor_state
from .notification_store import LOCK_NAME, PRESERVED_FILES
from .services import CONFIGURATION, RUNTIME_CONFIG
from .sessions import SessionUnavailable

ROOT = Path("/srv/hermes-lab")
FINDING_LOCKS = {".investigation.lock", LOCK_NAME}
RESET_DATABASES = (store.FILENAME, pool.FILENAME)
LOGGER = logging.getLogger(__name__)


def start_time(since: str, now_ms: int) -> int:
    """Resolve a bounded lookback once for every configured source."""
    seconds = 0 if since == "now" else duration(since, 1, 86400)
    return max(0, now_ms - seconds * 1000)


def attempt_history(database: Path) -> list[tuple[str, int]]:
    """Read attempt history and reject inconsistent accounting."""
    if not database.exists():
        return []

    with closing(
        sqlite3.connect(f"file:{database}?mode=ro", uri=True)
    ) as ledger:
        validate_schema(ledger)

        if ledger.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ValueError("Collector ledger integrity check failed")

        uncovered = ledger.execute("""
            SELECT COUNT(*) FROM incidents
            WHERE attempts > (
                SELECT COUNT(*) FROM attempts
                WHERE incident_id = incidents.id
            )
            """).fetchone()[0]

        if uncovered:
            raise ValueError("Incident counters exceed saved attempt history")

        return ledger.execute(
            "SELECT incident_id, started_at FROM attempts ORDER BY rowid"
        ).fetchall()


def prepare_findings(
    destination: Path, attempts: list[tuple[str, int]]
) -> None:
    """Seed an empty investigation queue while retaining spent attempts."""
    destination.mkdir(mode=0o700)

    with closing(connect(destination / "incidents.sqlite3")) as ledger:
        with ledger:
            ledger.executemany("INSERT INTO attempts VALUES (?, ?)", attempts)

        export(ledger, destination)

    for path in (destination, *destination.rglob("*")):
        os.chown(path, 1000, 1000)
        path.chmod(0o700 if path.is_dir() else 0o600)


def prepare_databases(
    stage: Path, definition: dict[str, Any], account_id: str, since_ms: int
) -> None:
    """Seed fresh source positions and an empty event pool."""
    with closing(store.connect(stage / store.FILENAME)) as evidence, evidence:
        for feed in feeds(definition):
            if feed.source.account != account_id:
                raise ValueError("Collection account changed")

            store.register(evidence, feed.source, since_ms)

        evidence.execute(
            "UPDATE sources SET retained_since_ms = ?", (since_ms,)
        )

    pool.connect(stage / pool.FILENAME).close()


@contextmanager
def hold(paths: list[Path], busy: str) -> Generator[None]:
    """Keep existing lock files so another process cannot bypass them."""
    with ExitStack() as locks:
        for path in paths:
            if not locks.enter_context(exclusive_lock(path)):
                raise SessionUnavailable(busy)

        yield


def save_originals(
    root: Path,
    archive: Path,
    reset: dict[str, object],
    registry: ConfigurationRegistry,
) -> None:
    archive.mkdir(parents=True, mode=0o700)
    (archive / "findings").mkdir(mode=0o700)
    (archive / "compiled").mkdir()
    (archive / "reset.json").write_text(json.dumps(reset))

    for filename in registry.yaml_filenames:
        shutil.copy2(root / filename, archive / filename)

    for filename in registry.compiled_filenames:
        shutil.copy2(CONFIGURATION / filename, archive / "compiled" / filename)

    for filename in RESET_DATABASES:
        if (monitor_state.STATE / filename).exists():
            shutil.copy2(monitor_state.STATE / filename, archive / filename)


def install_state(
    root: Path, source: Path, registry: ConfigurationRegistry
) -> None:
    """Install each file atomically; volumes may differ from the source."""
    for filename in registry.yaml_filenames:
        install_bytes(root / filename, (source / filename).read_bytes())

    for filename in RESET_DATABASES:
        if (source / filename).exists():
            monitor_state.install_database(source / filename, filename)
        else:
            (monitor_state.STATE / filename).unlink(missing_ok=True)

    for filename in registry.compiled_filenames:
        install_bytes(
            CONFIGURATION / filename,
            (source / "compiled" / filename).read_bytes(),
        )


def replace_state(
    root: Path,
    stage: Path,
    since_ms: int,
    was_running: bool,
    *,
    registry: ConfigurationRegistry = CONFIGURATIONS,
) -> Path:
    """Archive collected state and roll back a failed replacement."""
    findings = root / "findings"
    archive = root / "checkpoints" / ("collector-reset-" + str(time.time_ns()))
    save_originals(
        root,
        archive,
        {
            "start_ms": since_ms,
            "previous_mode": "running" if was_running else "paused",
        },
        registry,
    )
    saved = archive / "findings"
    moved = []
    installed = []

    try:
        if (stage / "findings").exists():
            for path in list(findings.iterdir()):
                if path.name not in FINDING_LOCKS | PRESERVED_FILES:
                    path.rename(saved / path.name)
                    moved.append(path.name)

            for path in list((stage / "findings").iterdir()):
                path.rename(findings / path.name)
                installed.append(path.name)

        install_state(root, stage, registry)
    except BaseException:
        install_state(root, archive, registry)

        for name in installed:
            (findings / name).rename(stage / "findings" / name)

        for name in moved:
            (saved / name).rename(findings / name)

        raise

    return archive


def reset_collector(
    since: str = "now",
    observations: Path | None = None,
    *,
    registry: ConfigurationRegistry = CONFIGURATIONS,
) -> Path:
    """Validate before pausing and retain authentication and running intent."""
    since_ms = start_time(since, int(time.time() * 1000))
    approved = json.loads(RUNTIME_CONFIG.read_text())
    findings = ROOT / "findings"
    has_findings = findings.exists()

    with tempfile.TemporaryDirectory(
        prefix=".collector-reset-", dir=ROOT
    ) as temporary:
        stage = Path(temporary)

        for filename in registry.yaml_filenames:
            shutil.copy2(ROOT / filename, stage / filename)

        definition = configure(
            stage,
            TEMPLATES,
            approved,
            stage / "compiled",
            catalog_source=observations,
            registry=registry,
        )

        with hold(
            [findings / ".investigation.lock"] if has_findings else [],
            "An investigation is active; finish it or pause the lab "
            "before resetting the collector",
        ):
            prepare_databases(
                stage, definition, approved["account_id"], since_ms
            )

            if has_findings:
                prepare_findings(
                    stage / "findings",
                    attempt_history(findings / "incidents.sqlite3"),
                )

            was_running = (ROOT / "ops/enabled").exists()
            jobs = [monitor_state.STATE / name for name in state.LOCK_FILES]

            if has_findings:
                jobs.append(findings / LOCK_NAME)

            try:
                control.pause()

                with hold(jobs, "A monitoring or delivery job is active"):
                    archive = replace_state(
                        ROOT,
                        stage,
                        since_ms,
                        was_running,
                        registry=registry,
                    )
            finally:
                if was_running:
                    control.start_services()

    LOGGER.info(
        "Collector reset; previous events and findings archived at %s. "
        "Attempt budgets retained; %s",
        archive,
        "runtime resumed." if was_running else "runtime remains paused.",
    )

    return archive


def main() -> None:
    configure_logging()

    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--since", default="now", help="now or a lookback up to 24h"
    )
    parser.add_argument("--observations", type=Path)

    args = parser.parse_args()

    if os.geteuid() != 0:
        raise SystemExit("Use sudo labctl reset-collector")

    try:
        reset_collector(args.since, args.observations)
    except (
        ValueError,
        MatchError,
        SessionUnavailable,
        OSError,
        sqlite3.Error,
        subprocess.CalledProcessError,
    ) as error:
        raise SystemExit(str(error)) from None


if __name__ == "__main__":
    main()
