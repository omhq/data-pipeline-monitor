import argparse
import json
import os
import time
from contextlib import closing
from pathlib import Path
from typing import Any

from legacy_monitor import pool
from observations import store
from observations.console import configure_logging
from observations.files import exclusive_lock, install_bytes

from .consumer import consume
from .definition import validate


def run(
    definition: dict[str, Any], plan: dict[str, Any], state: Path
) -> dict[str, Any] | None:
    """Apply the rules once, or return None while another run is active."""
    with exclusive_lock(state / ".log-rules.lock") as acquired:
        if not acquired:
            return None

        path = state / store.FILENAME
        now = int(time.time())
        status: dict[str, Any]

        if not path.exists():
            status = {
                "status": "awaiting_collection",
                "records_processed": 0,
                "events_emitted": 0,
            }
        else:
            with (
                closing(store.connect(path)) as observations,
                closing(pool.connect(state / pool.FILENAME)) as events,
            ):
                with events:
                    pool.prune(events, now)

                status = consume(definition, plan, observations, events, now)

        status["completed_at"] = int(time.time())
        install_bytes(
            state / "last-log-rules.json", json.dumps(status).encode(), 0o640
        )
        return status


def main() -> None:
    configure_logging()
    parser = argparse.ArgumentParser()
    parser.add_argument("--definition", type=Path, required=True)
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--validate-only", action="store_true")
    args = parser.parse_args()
    definition = validate(json.loads(args.definition.read_text()))
    plan = json.loads(args.plan.read_text())

    if args.validate_only:
        return

    os.umask(0o027)
    run(definition, plan, args.state)


if __name__ == "__main__":
    main()
