import argparse
import json
import logging
import os
import sqlite3
import time
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import Any

from collector.execution import Deadline
from monitor import pool, state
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
) -> dict[str, Any]:
    """Run due checks, then record each result as history and an event."""
    end = time.monotonic() + CHECK_SECONDS
    statistics = {
        "checks_completed": 0,
        "check_errors": 0,
        "events_emitted": 0,
    }

    for pipeline, expectation, occurrence in checks.due(
        history.states(checks.scopes), int(clock())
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


def main() -> None:
    configure_logging()
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--definition", type=Path, required=True)
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--state", type=Path, required=True)
    args = parser.parse_args()
    definition = parse(json.loads(args.definition.read_text()))
    config = with_collection(
        json.loads(args.config.read_text()),
        definition,
        json.loads(args.plan.read_text()),
    )
    os.umask(0o027)

    with exclusive_lock(args.state / ".pipeline-health.lock") as acquired:
        if not acquired:
            return

        with closing(pool.connect(args.state / pool.FILENAME)) as events:
            with events:
                pool.prune(events, int(time.time()))

            status = tick(
                DeliveryChecks(definition, config),
                History(args.state / state.CHECKS_FILENAME),
                events,
                HostReader.load(
                    config, args.state / store.FILENAME, Deadline(READ_SECONDS)
                ),
            )

        status["completed_at"] = int(time.time())
        install_bytes(
            args.state / "last-pipeline-health.json",
            json.dumps(status).encode(),
            0o640,
        )
        LOGGER.info("Delivery checks completed. %s", json.dumps(status))


if __name__ == "__main__":
    main()
