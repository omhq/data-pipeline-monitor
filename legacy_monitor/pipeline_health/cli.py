import argparse
import json
import logging
import os
import sqlite3
import time
from collections.abc import Callable, Mapping
from contextlib import closing
from pathlib import Path
from typing import Any

from collector.execution import Deadline
from legacy_monitor import pool, state
from observations import store
from observations.console import configure_logging
from observations.files import exclusive_lock, install_bytes

from .collection import with_collection
from .definition import parse
from .detection import detect
from .evaluator import LOOKBACK_SECONDS, DeliveryChecks
from .evidence import EvidenceReader
from .history import History
from .reader import HostReader

LOGGER = logging.getLogger(__name__)
CHECK_SECONDS = 25
READ_SECONDS = 40


def tick(
    checks: DeliveryChecks,
    history: History,
    events: sqlite3.Connection,
    reader: EvidenceReader,
    clock: Callable[[], float] = time.time,
    *,
    watched_since: Mapping[str, int] | None = None,
) -> dict[str, Any]:
    """Run due checks, then record each result as history and an event."""
    end = time.monotonic() + CHECK_SECONDS
    statistics = {
        "checks_completed": 0,
        "check_errors": 0,
        "events_emitted": 0,
    }

    for pipeline, expectation, occurrence in checks.due(
        history.states(checks.scopes), int(clock()), watched_since
    ):
        if time.monotonic() >= end:
            break

        try:
            result = checks.check(
                pipeline, expectation, occurrence, reader, int(clock())
            )
            failed = history.first_failure(result["check_id"]) is not None
            event = detect(
                result,
                checks.account,
                pipeline.investigation,
                failed_before=failed,
            )

            # Events commit first. A repeated check cannot add them twice.
            if event is not None:
                with events:
                    statistics["events_emitted"] += pool.emit(events, [event])

            history.save(result)
            statistics["checks_completed"] += 1
        except Exception as error:
            statistics["check_errors"] += 1
            LOGGER.warning(
                "Delivery check failed. pipeline=%s error_type=%s",
                pipeline.name,
                type(error).__name__,
            )

    return {
        "status": "ready" if checks.consumer.enabled else "disabled",
        "configured_pipelines": len(checks.pipelines),
        "lookback_seconds": LOOKBACK_SECONDS,
        **statistics,
    }


def run(
    approved: dict[str, Any],
    compiled: dict[str, Any],
    plan: dict[str, Any],
    directory: Path,
) -> dict[str, Any] | None:
    """Run due checks once, or return None while another run is active."""
    definition = parse(compiled)
    config = with_collection(approved, definition, plan)

    with exclusive_lock(directory / ".pipeline-health.lock") as acquired:
        if not acquired:
            return None

        now = int(time.time())
        checks = DeliveryChecks(definition, config)
        history = History(directory / state.CHECKS_FILENAME)

        with closing(pool.connect(directory / pool.FILENAME)) as events:
            with events:
                pool.prune(events, now)

            status = tick(
                checks,
                history,
                events,
                HostReader.load(
                    config, directory / store.FILENAME, Deadline(READ_SECONDS)
                ),
                watched_since=history.watch(tuple(checks.pipelines), now),
            )

        status["completed_at"] = int(time.time())
        install_bytes(
            directory / "last-pipeline-health.json",
            json.dumps(status).encode(),
            0o640,
        )
        return status


def main() -> None:
    configure_logging()
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--definition", type=Path, required=True)
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--state", type=Path, required=True)
    args = parser.parse_args()
    os.umask(0o027)
    status = run(
        json.loads(args.config.read_text()),
        json.loads(args.definition.read_text()),
        json.loads(args.plan.read_text()),
        args.state,
    )

    if status is not None:
        LOGGER.info("Delivery checks completed. %s", json.dumps(status))


if __name__ == "__main__":
    main()
